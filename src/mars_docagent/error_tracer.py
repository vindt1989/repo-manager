from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Iterable

from .command_tracer import _domain_root, trace_indirect_request
from .exception_mapper import ExceptionCatalog, category_for, load_type_relations
from .request_tracer import RequestSemanticIndex


WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
SECURITY_CATEGORIES = {"authentication", "authorization"}
DEFAULT_SUCCESS = {"GET": "200", "POST": "201", "PUT": "200", "PATCH": "200", "DELETE": "204"}


@dataclass(frozen=True)
class ErrorPath:
    category: str
    exception_type: str | None
    http_status: int | None
    application_code: str | None
    response_schema: str | None
    condition: str
    source_chain: tuple[str, ...]
    status: str  # observed | supported

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ErrorContract:
    endpoint_method: str
    endpoint_path: str
    handler_symbol_id: str
    success_status: str | None
    errors: tuple[ErrorPath, ...]
    evidence: tuple[str, ...]
    unresolved_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def functional_errors(self) -> tuple[ErrorPath, ...]:
        return tuple(error for error in self.errors if error.category not in SECURITY_CATEGORIES)

    @property
    def security_errors(self) -> tuple[ErrorPath, ...]:
        return tuple(error for error in self.errors if error.category in SECURITY_CATEGORIES)

    @property
    def has_path_variable(self) -> bool:
        return "{" in self.endpoint_path


def trace_error_contracts(
    endpoints: Iterable[Any],
    semantic_store: Path,
    *,
    security_contracts: dict[tuple[str, str], Any] | None = None,
    response_contracts: dict[tuple[str, str], Any] | None = None,
    request_contracts: dict[tuple[str, str], Any] | None = None,
) -> list[ErrorContract]:
    index = RequestSemanticIndex(semantic_store)
    type_relations = load_type_relations(semantic_store)
    catalog = ExceptionCatalog(index, type_relations)
    dispatch = _build_dispatch(index, type_relations)
    category_payload = _category_payload(catalog)
    not_found_domains = _not_found_domains(index)
    return [
        _contract(
            endpoint,
            index,
            catalog,
            dispatch,
            category_payload,
            not_found_domains,
            _lookup(security_contracts, endpoint),
            _lookup(response_contracts, endpoint),
            _lookup(request_contracts, endpoint),
        )
        for endpoint in endpoints
    ]


def _category_payload(catalog: ExceptionCatalog) -> dict[str, str]:
    """Map each error category to a representative error-response schema."""
    payloads: dict[str, str] = {}
    for info in catalog.known_types().values():
        if info.response_schema and info.category not in payloads:
            payloads[info.category] = info.response_schema
    return payloads


def _not_found_domains(index: RequestSemanticIndex) -> set[str]:
    """Domains whose code constructs a not-found exception (evidence-backed)."""
    domains: set[str] = set()
    for calls in index.calls_by_caller.values():
        for call in calls:
            if call.get("evidence_kind") != "object_creation":
                continue
            thrown = str(call.get("thrown_type") or "")
            simple = thrown.rsplit(".", 1)[-1]
            if simple and category_for(None, simple) == "not_found":
                domains.add(_domain_root(str(call.get("source_file") or "")))
    domains.discard("")
    return domains


def _build_dispatch(
    index: RequestSemanticIndex,
    type_relations: list[dict[str, Any]],
) -> dict[str, dict]:
    """Build interface/superclass -> overriding-method dispatch for reachability.

    Throws often live in an implementation behind an interface boundary; the
    resolved callee points at the interface method whose body is empty. This map
    lets the reachability walk also descend into implementors and subclasses.
    """
    implementors: dict[str, set[str]] = {}
    for relation in type_relations:
        if relation.get("relation") in {"implements", "inherits", "extends"}:
            implementors.setdefault(str(relation.get("target_symbol_id") or ""), set()).add(
                str(relation.get("source_symbol_id") or "")
            )
    methods_by_owner_simple: dict[tuple[str, str], list[str]] = {}
    methods_by_simple: dict[str, list[str]] = {}
    methods_by_file: dict[str, list[tuple[int, str]]] = {}
    for symbol_id, symbol in index.symbols.items():
        if symbol.get("kind") != "method":
            continue
        simple = str(symbol.get("simple_name") or "")
        methods_by_owner_simple.setdefault((_method_owner_id(symbol), simple), []).append(symbol_id)
        methods_by_simple.setdefault(simple, []).append(symbol_id)
        methods_by_file.setdefault(str(symbol.get("source_file") or ""), []).append(
            (symbol.get("start_line") or -1, symbol_id)
        )
    return {
        "implementors": implementors,
        "methods": methods_by_owner_simple,
        "by_simple": methods_by_simple,
        "by_file": methods_by_file,
    }


def _method_owner_id(symbol: dict[str, Any]) -> str:
    before_params = str(symbol.get("qualified_name") or "").split("(", 1)[0]
    owner = before_params.split("#", 1)[0] if "#" in before_params else before_params.rsplit(".", 1)[0]
    return f"java:{owner}"


def _contract(
    endpoint: Any,
    index: RequestSemanticIndex,
    catalog: ExceptionCatalog,
    dispatch: dict[str, dict],
    category_payload: dict[str, str],
    not_found_domains: set[str],
    security: Any,
    response: Any,
    request: Any,
) -> ErrorContract:
    evidence: list[str] = []
    errors: list[ErrorPath] = []

    success_status = None
    if response is not None and getattr(response, "status_code", None):
        success_status = str(response.status_code)
    if success_status is None:
        success_status = DEFAULT_SUCCESS.get(endpoint.method, "200")

    errors.extend(_security_errors(security))

    for thrown, chain in _reachable_exceptions(endpoint, index, dispatch).items():
        info = catalog.resolve(thrown)
        simple = thrown.rsplit(".", 1)[-1]
        category = info.category if info else category_for(None, simple)
        if info is not None and info.category in SECURITY_CATEGORIES:
            continue
        errors.append(
            ErrorPath(
                category=category,
                exception_type=thrown,
                http_status=info.http_status if info else None,
                application_code=info.application_code if info else None,
                response_schema=info.response_schema if info else None,
                condition=f"{simple} raised in handler call chain",
                source_chain=chain,
                status="supported" if info and info.http_status else "observed",
            )
        )
        evidence.extend(chain)

    errors.extend(_validation_errors(request, errors))

    # Evidence-backed not-found: a resource path-variable endpoint whose domain
    # constructs a not-found exception can return 404.
    if "{" in endpoint.absolute_path and not any(e.category == "not_found" for e in errors):
        handler_symbol = index.symbols.get(endpoint.runtime_handler_symbol)
        domain = _domain_root(str(handler_symbol.get("source_file") or "")) if handler_symbol else ""
        if domain and domain in not_found_domains:
            errors.append(
                ErrorPath(
                    category="not_found",
                    exception_type=None,
                    http_status=404,
                    application_code=None,
                    response_schema=category_payload.get("not_found"),
                    condition="referenced resource does not exist",
                    source_chain=(f"{domain}:not-found exception",),
                    status="supported",
                )
            )

    # Attach a representative error-response payload schema where known.
    errors = [
        e if e.response_schema else replace(e, response_schema=category_payload.get(e.category))
        for e in errors
    ]

    deduped = _dedupe(errors)
    return ErrorContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        success_status,
        tuple(deduped),
        tuple(dict.fromkeys(evidence)),
    )


def _security_errors(security: Any) -> list[ErrorPath]:
    if security is None or not getattr(security, "authenticated", False):
        return []
    errors = [
        ErrorPath(
            category="authentication",
            exception_type=None,
            http_status=401,
            application_code=None,
            response_schema=None,
            condition="missing or invalid authentication",
            source_chain=tuple(security.evidence[:1]),
            status="supported",
        )
    ]
    if getattr(security, "authorization", None) and security.authorization.kind in {"role", "permission"}:
        errors.append(
            ErrorPath(
                category="authorization",
                exception_type=None,
                http_status=403,
                application_code=None,
                response_schema=None,
                condition="authenticated principal lacks required authority",
                source_chain=tuple(security.evidence[:1]),
                status="supported",
            )
        )
    return errors


def _validation_errors(request: Any, existing: list[ErrorPath]) -> list[ErrorPath]:
    if request is None or any(error.category == "validation" for error in existing):
        return []
    has_rules = any(
        getattr(field, "rules", ()) or getattr(field, "required", None)
        for field in getattr(request, "fields", ())
    )
    command_trace = getattr(request, "command_trace", None)
    has_validators = bool(command_trace and command_trace.validator_symbols)
    if not has_rules and not has_validators:
        return []
    evidence = ()
    if command_trace and command_trace.evidence:
        evidence = tuple(command_trace.evidence[:1])
    return [
        ErrorPath(
            category="validation",
            exception_type=None,
            http_status=400,
            application_code=None,
            response_schema=None,
            condition="request body fails declared field validations",
            source_chain=evidence,
            status="observed",
        )
    ]


def _reachable_exceptions(
    endpoint: Any,
    index: RequestSemanticIndex,
    dispatch: dict[str, dict],
) -> dict[str, tuple[str, ...]]:
    handler = endpoint.runtime_handler_symbol
    handler_symbol = index.symbols.get(handler)
    if handler_symbol is None:
        return {}
    implementors: dict[str, set[str]] = dispatch["implementors"]
    methods: dict[tuple[str, str], list[str]] = dispatch["methods"]
    by_simple: dict[str, list[str]] = dispatch["by_simple"]
    # Restrict the walk to the endpoint's own domain so it cannot fan out through
    # shared infrastructure (command buses, generic services) and attribute
    # unrelated exceptions to the endpoint. For command-based writes the handler's
    # logic lives in a @CommandType handler resolved at runtime; we recover it via
    # the same domain-scoped command association used for request tracing and seed
    # the walk from those handler/validator types (still domain-scoped, not infra).
    allowed: set[str] = {_domain_root(str(handler_symbol.get("source_file") or ""))}
    found: dict[str, tuple[str, ...]] = {}
    visited: set[str] = set()
    queue: list[tuple[str, tuple[str, ...], int]] = [(handler, (), 0)]
    seed_types = _command_seed_types(endpoint, index)
    for type_symbol in seed_types:
        allowed.add(_domain_root(str(type_symbol.get("source_file") or "")))
        for method_id in _type_method_ids(type_symbol, dispatch["by_file"]):
            queue.append((method_id, (f"{type_symbol['source_file']}:{type_symbol.get('start_line')}:command_handler",), 1))
    allowed.discard("")
    nodes = 0

    def in_domain(symbol_id: str) -> bool:
        symbol = index.symbols.get(symbol_id)
        source = str(symbol.get("source_file") or "") if symbol else ""
        return not allowed or any(source.startswith(domain) for domain in allowed)

    while queue and nodes < 1500:
        current, chain, depth = queue.pop(0)
        if current in visited or depth > 8:
            continue
        visited.add(current)
        nodes += 1
        symbol = index.symbols.get(current)
        chain_here = (*chain, f"{symbol['source_file']}:{symbol.get('start_line')}" if symbol else current)
        for call in index.calls_by_caller.get(current, []):
            if call.get("evidence_kind") == "object_creation":
                thrown = str(call.get("thrown_type") or "")
                if thrown and thrown not in found:
                    found[thrown] = (*chain_here, f"{call['source_file']}:{call.get('start_line')}:throw {thrown.rsplit('.', 1)[-1]}")
                continue
            callee = str(call.get("callee_symbol_id") or "")
            callee_symbol = index.symbols.get(callee)
            if not callee_symbol or callee_symbol.get("kind") != "method":
                # Unresolved call: descend into same-named definitions only when the
                # name is specific (few definitions) and in the same domain, to avoid
                # following generic helpers like findById/save into unrelated throws.
                if callee.startswith("java:unresolved:"):
                    name = callee.rsplit(":", 1)[-1]
                    candidates = [c for c in by_simple.get(name, []) if in_domain(c)]
                    if 1 <= len(candidates) <= 4:
                        for candidate in candidates:
                            if candidate not in visited:
                                queue.append((candidate, chain_here, depth + 1))
                continue
            if in_domain(callee):
                queue.append((callee, chain_here, depth + 1))
            # Descend into implementations/overrides behind an interface boundary.
            owner = _method_owner_id(callee_symbol)
            simple = str(callee_symbol.get("simple_name") or "")
            for impl_type in implementors.get(owner, ()):
                for impl_method in methods.get((impl_type, simple), ()):
                    if impl_method not in visited and in_domain(impl_method):
                        queue.append((impl_method, chain_here, depth + 1))
    return found


def _command_seed_types(endpoint: Any, index: RequestSemanticIndex) -> list[dict[str, Any]]:
    if endpoint.method not in WRITE_METHODS:
        return []
    trace = trace_indirect_request(
        endpoint.runtime_handler_symbol,
        index.calls_by_caller,
        symbols=index.symbols,
        constants=index.constants,
    )
    types: dict[str, dict[str, Any]] = {}
    for symbol_id in trace.validator_symbols:
        symbol = index.symbols.get(symbol_id)
        if symbol is None:
            continue
        if symbol.get("kind") == "class":
            types[symbol_id] = symbol
        elif symbol.get("kind") == "method":
            owner_id = _method_owner_id(symbol)
            owner = index.symbols.get(owner_id)
            if owner is not None and owner.get("kind") == "class":
                types[owner_id] = owner
    return list(types.values())


def _type_method_ids(type_symbol: dict[str, Any], by_file: dict[str, list[tuple[int, str]]]) -> list[str]:
    start = type_symbol.get("start_line") or 0
    end = type_symbol.get("end_line") or 10**9
    return [
        symbol_id
        for line, symbol_id in by_file.get(str(type_symbol.get("source_file") or ""), [])
        if start <= line <= end
    ]


def compute_error_coverage(
    contracts: Iterable[ErrorContract],
    security_contracts: dict[tuple[str, str], Any] | None = None,
) -> dict[str, Any]:
    contracts = list(contracts)
    total = len(contracts) or 1
    success = sum(1 for c in contracts if c.success_status)
    auth_required = [
        c
        for c in contracts
        if security_contracts and getattr(_lookup(security_contracts, c), "authenticated", False)
    ]
    security_covered = sum(1 for c in auth_required if c.security_errors)
    applicable = [c for c in contracts if c.endpoint_method in WRITE_METHODS or c.has_path_variable]
    functional_covered = sum(1 for c in applicable if c.functional_errors)
    with_errors = [c for c in contracts if c.errors]
    payload_covered = sum(
        1
        for c in with_errors
        if any(e.response_schema for e in c.errors) or all(e.category in SECURITY_CATEGORIES for e in c.errors)
    )
    return {
        "success_status_coverage": success / total,
        "security_error_coverage": (security_covered / len(auth_required)) if auth_required else 1.0,
        "functional_error_coverage": (functional_covered / len(applicable)) if applicable else 1.0,
        "error_payload_coverage": (payload_covered / len(with_errors)) if with_errors else 1.0,
        "counts": {
            "endpoints": len(contracts),
            "auth_required": len(auth_required),
            "functional_applicable": len(applicable),
            "with_errors": len(with_errors),
        },
    }


def _dedupe(errors: list[ErrorPath]) -> list[ErrorPath]:
    seen: dict[tuple[str, int | None, str | None], ErrorPath] = {}
    for error in errors:
        key = (error.category, error.http_status, error.exception_type)
        if key not in seen:
            seen[key] = error
    return list(seen.values())


def _lookup(mapping: dict[tuple[str, str], Any] | None, endpoint: Any) -> Any:
    if not mapping:
        return None
    method = getattr(endpoint, "method", None) or getattr(endpoint, "endpoint_method", None)
    path = getattr(endpoint, "absolute_path", None) or getattr(endpoint, "endpoint_path", None)
    return mapping.get((method, path))
