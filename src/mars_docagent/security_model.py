from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from .frameworks.base import annotation_simple_name
from .request_tracer import RequestSemanticIndex
from .security_adapters.openapi import OpenApiSecurity, OpenApiSecurityAdapter
from .security_adapters.spring import (
    CONDITIONAL_ANNOTATIONS,
    SecurityRule,
    SpringSecurityAdapter,
    pick_primary_mechanism,
)


AUTHORIZATION_ANNOTATIONS = {
    "PreAuthorize",
    "PostAuthorize",
    "Secured",
    "RolesAllowed",
    "PermitAll",
    "DenyAll",
}
HEADER_ANNOTATIONS = {"RequestHeader", "HeaderParam"}
_AUTHORITY_TOKEN = re.compile(r"has(Any)?(Authority|Role)\(([^)]*)\)")
_LITERAL_TOKEN = re.compile(r"'([^']*)'|\"((?:\\.|[^\"\\])*)\"")


@dataclass(frozen=True)
class Authorization:
    kind: str  # permission | role | authenticated_only | none | deny
    values: tuple[str, ...] = ()


@dataclass(frozen=True)
class SecurityContract:
    endpoint_method: str
    endpoint_path: str
    handler_symbol_id: str
    authentication_mechanism: str  # basic|bearer|oauth2|session|saml2|x509|custom|none|unknown
    supported_mechanisms: tuple[str, ...]
    authenticated: bool
    public: bool
    authorization: Authorization
    required_headers: tuple[str, ...]
    status: str  # observed | supported | unknown
    evidence: tuple[str, ...]
    unresolved_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def trace_security_contracts(
    endpoints: Iterable[Any],
    semantic_store: Path,
    *,
    repo_path: Path | None = None,
) -> list[SecurityContract]:
    index = RequestSemanticIndex(semantic_store)
    spring = SpringSecurityAdapter()
    all_calls = [call for calls in index.calls_by_caller.values() for call in calls]
    rules = spring.extract_rules(all_calls)
    occurrences = [
        (mechanism, call, _is_conditional_config(call, index))
        for mechanism, call in spring.mechanism_occurrences(all_calls)
    ]
    app_mechanism, supported, mechanism_evidence = pick_primary_mechanism(occurrences)
    openapi = OpenApiSecurityAdapter(repo_path) if repo_path else None
    if openapi and not app_mechanism:
        app_mechanism = openapi.mechanism
        if app_mechanism:
            supported = (app_mechanism,)
            mechanism_evidence = f"openapi:securityScheme:{app_mechanism}"
    return [
        _contract(endpoint, index, rules, app_mechanism, supported, mechanism_evidence, openapi)
        for endpoint in endpoints
    ]


def _is_conditional_config(call: dict[str, Any], index: RequestSemanticIndex) -> bool:
    method_symbol = index.symbols.get(str(call.get("caller_symbol_id") or ""))
    if not method_symbol:
        return False
    owner = _owner_type(index, method_symbol)
    if not owner:
        return False
    return any(
        annotation_simple_name(annotation["annotation_name"]) in CONDITIONAL_ANNOTATIONS
        for annotation in index.annotations_by_owner.get(owner["symbol_id"], [])
    )


def _contract(
    endpoint: Any,
    index: RequestSemanticIndex,
    rules: list[SecurityRule],
    app_mechanism: str | None,
    supported: tuple[str, ...],
    mechanism_evidence: str | None,
    openapi: OpenApiSecurityAdapter | None,
) -> SecurityContract:
    method_symbol = index.symbols.get(endpoint.runtime_handler_symbol)
    annotations = index.annotations_by_owner.get(endpoint.runtime_handler_symbol, [])
    owner = _owner_type(index, method_symbol) if method_symbol else None
    owner_annotations = index.annotations_by_owner.get(owner["symbol_id"], []) if owner else []
    headers = _required_headers(annotations)

    sources: list[str] = []
    evidence: list[str] = []
    authenticated: bool | None = None
    public = False
    authorization = Authorization("authenticated_only")

    annotation_result = _from_annotations(annotations, owner_annotations)
    if annotation_result is not None:
        authenticated, public, authorization, annotation_evidence = annotation_result
        evidence.extend(annotation_evidence)
        sources.append("annotation")

    openapi_result: OpenApiSecurity | None = None
    if openapi is not None:
        openapi_result = openapi.for_endpoint(endpoint.method, endpoint.absolute_path)
    if openapi_result is not None:
        headers = tuple(dict.fromkeys([*headers, *openapi_result.required_headers]))
        evidence.extend(openapi_result.evidence)
        sources.append("openapi")
        if authenticated is None:
            authenticated = openapi_result.authenticated
            public = not openapi_result.authenticated
            authorization = Authorization(openapi_result.authority_kind or "none")

    if authenticated is None:
        rule = _matching_rule(rules, endpoint.absolute_path)
        if rule is not None:
            authenticated, public, authorization = _from_rule(rule)
            evidence.append(rule.evidence())
            sources.append("config")

    if authenticated is None:
        return SecurityContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "unknown",
            (),
            False,
            False,
            Authorization("none"),
            headers,
            "unknown",
            tuple(dict.fromkeys(evidence)),
            ("no authentication requirement could be resolved",),
        )

    if public:
        mechanism = "none"
        endpoint_supported: tuple[str, ...] = ()
    elif app_mechanism:
        mechanism = app_mechanism
        endpoint_supported = supported
        if mechanism_evidence:
            evidence.append(mechanism_evidence)
    else:
        mechanism = "unknown"
        endpoint_supported = ()

    status = "supported" if len({source for source in sources}) >= 2 else "observed"
    reasons = () if (public or mechanism != "unknown") else ("authentication required but mechanism not observed",)
    return SecurityContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        mechanism,
        endpoint_supported,
        authenticated,
        public,
        authorization,
        headers,
        status,
        tuple(dict.fromkeys(evidence)),
        reasons,
    )


def _from_annotations(
    method_annotations: list[dict[str, Any]],
    owner_annotations: list[dict[str, Any]],
) -> tuple[bool, bool, Authorization, list[str]] | None:
    for annotations in (method_annotations, owner_annotations):
        for annotation in annotations:
            simple = annotation_simple_name(annotation["annotation_name"])
            if simple not in AUTHORIZATION_ANNOTATIONS:
                continue
            evidence = [f"{annotation['source_file']}:{annotation.get('start_line')}:{annotation['expression']}"]
            authorization, public = _interpret_annotation(simple, annotation["expression"])
            return (not public, public, authorization, evidence)
    return None


def _interpret_annotation(simple: str, expression: str) -> tuple[Authorization, bool]:
    if simple == "PermitAll":
        return Authorization("none"), True
    if simple == "DenyAll":
        return Authorization("deny"), False
    if simple in {"RolesAllowed", "Secured"}:
        values = tuple(_strip_role(value) for value in _literals(expression))
        return Authorization("role", values), False
    # PreAuthorize / PostAuthorize Spring EL expressions.
    if "permitAll" in expression:
        return Authorization("none"), True
    if "denyAll" in expression:
        return Authorization("deny"), False
    authorities: list[str] = []
    roles: list[str] = []
    for _, kind, raw in _AUTHORITY_TOKEN.findall(expression):
        values = _authority_arguments(raw)
        if kind == "Role":
            roles.extend(_strip_role(value) for value in values)
        else:
            authorities.extend(_strip_role(value) for value in values)
    if authorities:
        return Authorization("permission", tuple(dict.fromkeys(authorities))), False
    if roles:
        return Authorization("role", tuple(dict.fromkeys(roles))), False
    return Authorization("authenticated_only"), False


def _from_rule(rule: SecurityRule) -> tuple[bool, bool, Authorization]:
    if rule.decision == "permit":
        return False, True, Authorization("none")
    if rule.decision == "deny":
        return True, False, Authorization("deny")
    if rule.decision == "role":
        return True, False, Authorization("role", rule.values)
    if rule.decision == "authority":
        return True, False, Authorization("permission", rule.values)
    return True, False, Authorization("authenticated_only")


def _matching_rule(rules: list[SecurityRule], path: str) -> SecurityRule | None:
    specific = [rule for rule in rules if not rule.is_default]
    default = next((rule for rule in rules if rule.is_default), None)
    for rule in specific:
        if rule.matches(path):
            return rule
    return default


def _required_headers(annotations: list[dict[str, Any]]) -> tuple[str, ...]:
    headers: list[str] = []
    for annotation in annotations:
        if annotation.get("target_kind") != "parameter":
            continue
        if annotation_simple_name(annotation["annotation_name"]) not in HEADER_ANNOTATIONS:
            continue
        expression = annotation["expression"]
        if re.search(r"required\s*=\s*false", expression):
            continue
        literals = _literals(expression)
        if literals:
            headers.append(literals[0])
    return tuple(dict.fromkeys(headers))


def _owner_type(index: RequestSemanticIndex, method_symbol: dict[str, Any]) -> dict[str, Any] | None:
    qualified = str(method_symbol.get("qualified_name") or "")
    owner_name = qualified.split("#", 1)[0] if "#" in qualified else qualified.rsplit(".", 1)[0]
    for candidate in index.types_by_name.get(owner_name, []):
        return candidate
    source_file = method_symbol.get("source_file")
    start = method_symbol.get("start_line") or 0
    best: dict[str, Any] | None = None
    for candidates in index.types_by_name.values():
        for candidate in candidates:
            if candidate.get("source_file") != source_file:
                continue
            candidate_start = candidate.get("start_line") or 0
            candidate_end = candidate.get("end_line") or 10**9
            if candidate_start <= start <= candidate_end:
                if best is None or (candidate_end - candidate_start) < (
                    (best.get("end_line") or 10**9) - (best.get("start_line") or 0)
                ):
                    best = candidate
    return best


def _literals(expression: str) -> list[str]:
    return [single or double for single, double in _LITERAL_TOKEN.findall(expression)]


def _authority_arguments(raw: str) -> list[str]:
    """Extract authority/role values from a ``hasRole(...)`` argument list.

    Handles string literals (``'ADMIN'``) and SpEL bean references such as
    ``@roles.VET_ADMIN`` or constant references ``Roles.ADMIN`` by taking the
    last identifier segment.
    """
    values: list[str] = []
    for part in raw.split(","):
        literals = [single or double for single, double in _LITERAL_TOKEN.findall(part)]
        if literals:
            values.extend(literals)
            continue
        reference = re.search(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", part)
        if reference:
            values.append(reference.group(0).rsplit(".", 1)[-1])
    return [value for value in values if value]


def _strip_role(value: str) -> str:
    return value[5:] if value.startswith("ROLE_") else value
