from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

from mars_docagent.models import Endpoint, EndpointContract, SchemaDefinition, TestEvidence


def build_contract_matrix(
    endpoints: list[Endpoint],
    output_dir: Path,
    test_evidence: dict[tuple[str, str], TestEvidence] | None = None,
    schemas: dict[str, SchemaDefinition] | None = None,
    repo_root: Path | None = None,
) -> list[EndpointContract]:
    test_evidence = test_evidence or {}
    schemas = schemas or {}
    contracts = [
        _contract_for(endpoint, test_evidence.get((endpoint.method, endpoint.path)), schemas, repo_root)
        for endpoint in endpoints
    ]
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "endpoint_contract_matrix.json").write_text(
        json.dumps({"endpoints": [item.to_dict() for item in contracts]}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    if repo_root:
        (output_dir / "security_contract.json").write_text(
            json.dumps(
                {"schema_version": "2.3", **_repository_security_contract(repo_root.resolve())},
                indent=2,
                ensure_ascii=True,
            ),
            encoding="utf-8",
        )
    write_publication_artifacts(contracts, output_dir)
    return contracts


def write_publication_artifacts(
    contracts: list[EndpointContract], output_dir: Path
) -> None:
    """Re-derive the publication report, backlog, and partial-evidence map.

    These are pure projections of the contract list. Any stage that rewrites
    endpoint_contract_matrix.json from an updated contract list (e.g. the
    semantic overlay, which enriches schemas/auth) must call this so the report
    and backlog never drift from the matrix — otherwise the two disagree about
    how many endpoints are publishable.
    """
    _write_publication_report(contracts, output_dir)
    _write_partial_evidence_map(contracts, output_dir)


def _contract_for(
    endpoint: Endpoint,
    test_evidence: TestEvidence | None,
    schemas: dict[str, SchemaDefinition],
    repo_root: Path | None,
) -> EndpointContract:
    missing: list[str] = []
    visibility = _visibility(endpoint)
    path_errors = _path_errors(endpoint.path)
    source_audit = _source_audit(endpoint, repo_root)
    path_errors.extend(source_audit["path_errors"])
    path_errors = sorted(set(path_errors))
    absolute = _has_public_absolute_path(endpoint.path) and not path_errors
    if not absolute:
        missing.append("absolute_public_path")
    missing.extend(path_errors)
    auth_evidence = source_audit["auth_evidence"] if endpoint.source == "java" else _openapi_auth_evidence(endpoint.auth)
    if auth_evidence == "unknown" and repo_root and endpoint.source == "java":
        security = _repository_security_contract(repo_root.resolve())
        if security["authenticated_by_default"] and not _matches_public_exception(
            endpoint.method,
            endpoint.path,
            security["public_exceptions"],
        ):
            auth_evidence = "global_authenticated"
    auth = _public_auth_value(auth_evidence)
    if auth_evidence == "unknown":
        missing.append("auth_or_explicit_no_auth")
    request_body_evidence = str(source_audit.get("request_body_evidence") or "unknown")
    if (
        not endpoint.request_schema
        and endpoint.method in {"POST", "PUT", "PATCH"}
        and request_body_evidence != "explicit_none"
    ):
        missing.append("request_schema")
    elif endpoint.request_schema and not _schema_known(endpoint.request_schema, schemas):
        missing.append("request_schema")
    if not endpoint.response_schema:
        missing.append("response_schema")
    elif not _schema_known(endpoint.response_schema, schemas):
        missing.append("response_schema")
    source_status_codes = [str(code) for code in source_audit.get("status_codes", [])]
    effective_status_codes = list(dict.fromkeys([*endpoint.status_codes, *source_status_codes]))
    status_evidence = source_audit["status_evidence"] if endpoint.source == "java" else ("openapi" if endpoint.status_codes else "unknown")
    if not effective_status_codes or status_evidence == "inferred":
        missing.append("status_codes")
    request_schema_evidence = (
        "explicit_none"
        if not endpoint.request_schema and request_body_evidence == "explicit_none"
        else _schema_evidence(endpoint.request_schema, schemas)
    )
    response_schema_evidence = _schema_evidence(endpoint.response_schema, schemas)

    openapi_verified = endpoint.source == "openapi"
    contract_complete = not missing and visibility in {"public", "partner"}
    if visibility in {"internal", "test", "admin"}:
        publish_status = "internal_only"
    elif not absolute:
        publish_status = "blocked"
    elif contract_complete:
        publish_status = "ready"
    else:
        publish_status = "partial"

    error_status_codes = list(endpoint.error_status_codes)
    if auth_evidence == "global_authenticated" and "401" not in error_status_codes:
        error_status_codes.append("401")
    if auth_evidence in {"permission_check", "role_annotation"} and "403" not in error_status_codes:
        error_status_codes.append("403")
    status_codes = list(dict.fromkeys([*effective_status_codes, *error_status_codes]))

    return EndpointContract(
        endpoint_id=_endpoint_id(endpoint),
        method=endpoint.method,
        path=endpoint.path,
        absolute_path=endpoint.path,
        visibility=visibility,
        publish_status=publish_status,
        code_detected=endpoint.source == "java",
        runtime_exposed=absolute and visibility not in {"test", "internal"},
        openapi_verified=openapi_verified,
        partner_supported=visibility in {"public", "partner"},
        contract_complete=contract_complete,
        missing=missing,
        source_file=endpoint.source_file,
        line=endpoint.line,
        request_schema=endpoint.request_schema,
        response_schema=endpoint.response_schema,
        auth=auth,
        parameters=endpoint.parameters,
        status_codes=status_codes,
        error_status_codes=error_status_codes,
        evidence=endpoint.evidence,
        test_evidence=test_evidence.level if test_evidence else "none",
        test_files=test_evidence.files if test_evidence else [],
        confidence="high" if endpoint.source == "openapi" else ("medium" if publish_status == "ready" else "low"),
        auth_evidence=auth_evidence,
        status_evidence=status_evidence,
        request_schema_evidence=request_schema_evidence,
        response_schema_evidence=response_schema_evidence,
        example_eligible=bool(
            publish_status == "ready"
            and openapi_verified
            and auth_evidence in {"openapi_none", "openapi_security"}
            and request_schema_evidence in {"none", "openapi"}
            and response_schema_evidence in {"builtin", "openapi"}
        ),
    )


def revalidate_contracts(
    contracts: list[EndpointContract],
    schemas: dict[str, SchemaDefinition],
    repo_root: Path,
    output_dir: Path,
) -> list[EndpointContract]:
    endpoints = [
        Endpoint(
            method=item.method,
            path=item.absolute_path,
            source="openapi" if item.openapi_verified else "java",
            source_file=item.source_file,
            line=item.line,
            request_schema=item.request_schema,
            response_schema=item.response_schema,
            auth=item.auth,
            parameters=item.parameters,
            status_codes=item.status_codes,
            error_status_codes=item.error_status_codes,
            evidence=item.evidence,
        )
        for item in contracts
    ]
    evidence = {
        (item.method, item.absolute_path): TestEvidence(
            method=item.method,
            path=item.absolute_path,
            level=item.test_evidence,
            files=item.test_files,
        )
        for item in contracts
    }
    return build_contract_matrix(endpoints, output_dir, evidence, schemas, repo_root=repo_root)


def _visibility(endpoint: Endpoint) -> str:
    haystack = f"{endpoint.path} {endpoint.source_file} {endpoint.operation_id or ''}".lower()
    if "/internal" in endpoint.path.lower():
        return "internal"
    if "/test" in haystack or "src/test" in haystack:
        return "test"
    if any(token in haystack for token in ("admin", "audit", "cache", "configuration", "lock", "permission", "role")):
        return "admin"
    if endpoint.path.startswith(("/v1/", "/api/")):
        return "public"
    return "unknown"


def _has_public_absolute_path(path: str) -> bool:
    if path in {"", "/", "/template"}:
        return False
    return path.startswith(("/v1/", "/api/"))


def _path_errors(path: str) -> list[str]:
    errors: list[str] = []
    if path.count("{") != path.count("}"):
        errors.append("malformed_path")
    if re.search(r"\{[^{}]*$", path):
        errors.append("malformed_path")
    if any(not name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name) for name in re.findall(r"\{([^}]*)\}", path)):
        errors.append("malformed_placeholder")
    return errors


def _source_audit(endpoint: Endpoint, repo_root: Path | None) -> dict[str, object]:
    result: dict[str, object] = {
        "auth_evidence": "unknown",
        "status_evidence": "inferred",
        "request_body_evidence": "unknown",
        "status_codes": [],
        "path_errors": [],
    }
    if not repo_root or not endpoint.source_file:
        return result
    source = (repo_root / endpoint.source_file).resolve()
    if repo_root.resolve() not in source.parents or not source.is_file():
        return result
    try:
        lines = source.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return result
    start = max(0, (endpoint.line or 1) - 1)
    end = len(lines)
    endpoint_annotation = re.compile(r"^\s*@(GET|POST|PUT|PATCH|DELETE|RequestMapping|GetMapping|PostMapping|PutMapping|PatchMapping|DeleteMapping)\b")
    method_started = False
    brace_depth = 0
    for index in range(start, len(lines)):
        line = lines[index]
        if index > start and endpoint_annotation.search(line) and method_started and brace_depth <= 0:
            end = index
            break
        if not method_started and re.search(r"\b(public|protected)\b.*\(", line):
            method_started = True
        if method_started:
            brace_depth += line.count("{") - line.count("}")
            if brace_depth <= 0 and (";" in line or "}" in line):
                end = index + 1
                break
    segment = "\n".join(lines[start:end])
    if endpoint.method in {"POST", "PUT", "PATCH"}:
        if not _segment_has_body_parameter(segment):
            result["request_body_evidence"] = "explicit_none"
    if "permitAll" in segment:
        result["auth_evidence"] = "explicit_none"
    elif any(token in segment for token in ("@PreAuthorize", "@Secured", "@RolesAllowed")):
        result["auth_evidence"] = "role_annotation"
    elif any(token in segment for token in ("authenticatedUser()", "validateHasReadPermission", "validateHasPermissionTo")):
        result["auth_evidence"] = "permission_check"
    if re.search(r'responseCode\s*=\s*"[1-5][0-9][0-9]"', segment) or "@ResponseStatus" in segment:
        result["status_evidence"] = "java_annotation"
    elif any(str(item).startswith("java_status_return_contract:") for item in endpoint.evidence):
        result["status_evidence"] = "java_return_contract"
    response_codes = _response_builder_status_codes(segment)
    if response_codes:
        result["status_evidence"] = "java_response_builder"
        result["status_codes"] = response_codes
    result["path_errors"] = _source_path_errors(lines, start, endpoint.path)
    return result


def _source_path_errors(lines: list[str], start: int, extracted_path: str) -> list[str]:
    class_path = ""
    class_index = next((index for index, line in enumerate(lines[: start + 1]) if re.search(r"\b(class|interface)\s+[A-Za-z_]", line)), None)
    if class_index is not None:
        for line in reversed(lines[max(0, class_index - 80) : class_index]):
            match = re.search(r'@Path\(\s*"([^"]*)"\s*\)', line)
            if match:
                class_path = match.group(1)
                break
    annotations: list[str] = []
    for line in lines[start : min(len(lines), start + 30)]:
        stripped = line.strip()
        if stripped.startswith("@"):
            annotations.append(stripped)
        if re.search(r"\b(public|protected)\b.*\(", stripped):
            break
    path_annotations = [line for line in annotations if line.startswith("@Path")]
    if path_annotations:
        literal = re.search(r'@Path\(\s*"([^"]*)"\s*\)', path_annotations[-1])
        if not literal:
            return ["unresolved_path_expression"]
        expected = _join_public_paths(class_path, literal.group(1))
    elif class_path:
        expected = _join_public_paths(class_path, "")
    else:
        return []
    return [] if expected == extracted_path else ["source_path_mismatch"]


def _response_builder_status_codes(segment: str) -> list[str]:
    codes: list[str] = []
    if re.search(r"\bResponse\.(?:ok|accepted)\s*\(", segment):
        codes.append("200" if "Response.ok" in segment else "202")
    if re.search(r"\bResponse\.noContent\s*\(", segment):
        codes.append("204")
    for raw in re.findall(r"\bResponse\.status\s*\(\s*(?:Response\.Status\.)?([A-Z_]+|[1-5][0-9][0-9])", segment):
        codes.append(raw if raw.isdigit() else (_http_status_name_to_code(raw) or ""))
    return sorted({code for code in codes if code})


def _http_status_name_to_code(name: str) -> str | None:
    return {
        "OK": "200",
        "CREATED": "201",
        "ACCEPTED": "202",
        "NO_CONTENT": "204",
        "BAD_REQUEST": "400",
        "UNAUTHORIZED": "401",
        "FORBIDDEN": "403",
        "NOT_FOUND": "404",
        "CONFLICT": "409",
        "INTERNAL_SERVER_ERROR": "500",
    }.get(name)


def _join_public_paths(base: str, child: str) -> str:
    parts = [part.strip("/") for part in (base, child) if part.strip("/")]
    return "/" + "/".join(parts)


def _openapi_auth_evidence(auth: str | None) -> str:
    if auth == "none":
        return "openapi_none"
    if auth:
        return "openapi_security"
    return "unknown"


def _public_auth_value(evidence: str) -> str | None:
    return {
        "explicit_none": "none",
        "openapi_none": "none",
        "openapi_security": "openapi_security",
        "role_annotation": "role_protected",
        "permission_check": "permission_protected",
        "global_authenticated": "authenticated",
    }.get(evidence)


@lru_cache(maxsize=8)
def _repository_security_contract(repo_root: Path) -> dict[str, object]:
    authenticated_by_default = False
    evidence_files: list[str] = []
    public_exceptions: list[dict[str, str]] = []
    for path in repo_root.rglob("*.java"):
        if not any(token in path.name.lower() for token in ("security", "authorization")):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "SecurityFilterChain" not in text:
            continue
        if re.search(r"anyRequest\(\)\.authenticated\(\)", text):
            authenticated_by_default = True
            evidence_files.append(path.relative_to(repo_root).as_posix())
        for match in re.finditer(
            r"requestMatchers\([^;]*?(?:HttpMethod\.([A-Z]+)\s*,\s*)?\"([^\"]+)\"\)[^;]*?permitAll\(\)",
            text,
            flags=re.DOTALL,
        ):
            public_exceptions.append(
                {
                    "method": match.group(1) or "*",
                    "path": match.group(2),
                }
            )
    contract = {
        "authenticated_by_default": authenticated_by_default,
        "evidence_files": sorted(set(evidence_files)),
        "public_exceptions": public_exceptions,
    }
    return contract


def _matches_public_exception(
    method: str,
    endpoint_path: str,
    exceptions: object,
) -> bool:
    if not isinstance(exceptions, list):
        return False
    for item in exceptions:
        if not isinstance(item, dict):
            continue
        declared_method = str(item.get("method") or "*")
        if declared_method not in {"*", method}:
            continue
        pattern = str(item.get("path") or "")
        suffix = pattern.split("*", 1)[-1]
        if suffix and endpoint_path.endswith(suffix):
            return True
        regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]+")
        if re.fullmatch(regex, endpoint_path):
            return True
    return False


def _schema_evidence(value: str | None, schemas: dict[str, SchemaDefinition]) -> str:
    if not value:
        return "none"
    if value in {"no_content", "void"}:
        return "builtin"
    if value in schemas:
        return "openapi" if schemas[value].source == "openapi" else "java_fallback"
    if _schema_known(value, schemas):
        return "builtin"
    return "unknown"


def _endpoint_id(endpoint: Endpoint) -> str:
    raw = f"{endpoint.method} {endpoint.path} {endpoint.source_file}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _schema_known(value: str, schemas: dict[str, SchemaDefinition]) -> bool:
    if value in {"no_content", "void"}:
        return True
    if value in schemas:
        return True
    normalized = value.strip()
    if normalized.lower() in {
        "string",
        "long",
        "integer",
        "int",
        "boolean",
        "bool",
        "double",
        "float",
        "decimal",
        "bigdecimal",
        "inputstream",
        "file",
        "byte[]",
        "bytebuffer",
    }:
        return True
    inner_names = [item.rsplit(".", 1)[-1] for item in re.findall(r"[A-Za-z_][A-Za-z0-9_$.]*", normalized)]
    wrappers = {"List", "Set", "Collection", "Page", "Optional", "Map", "Response", "ResponseEntity"}
    meaningful = [name for name in inner_names if name not in wrappers and name.lower() not in {"string", "long", "integer", "int", "boolean", "bool", "double", "float"}]
    return bool(meaningful) and all(name in schemas for name in meaningful)


def _segment_has_body_parameter(segment: str) -> bool:
    declaration = re.search(r"\b(?:public|protected)\b[^{;]*\((.*)\)\s*\{", segment, flags=re.DOTALL)
    if not declaration:
        return False
    for raw in _split_parameters(declaration.group(1)):
        if any(
            token in raw
            for token in (
                "@PathParam",
                "@PathVariable",
                "@QueryParam",
                "@RequestParam",
                "@HeaderParam",
                "@RequestHeader",
                "@Context",
                "@FormDataParam",
            )
        ):
            continue
        cleaned = re.sub(r"@\w+(?:\([^)]*\))?\s*", "", raw)
        if re.search(r"\b(?:UriInfo|HttpServletRequest|HttpServletResponse|SecurityContext)\b", cleaned):
            continue
        if re.search(r"\b[A-Za-z_][A-Za-z0-9_.$<>?\[\]]*\s+[A-Za-z_][A-Za-z0-9_]*\b", cleaned):
            return True
    return False


def _split_parameters(value: str) -> list[str]:
    result: list[str] = []
    start = 0
    depth = 0
    for index, char in enumerate(value):
        if char in "(<[{":
            depth += 1
        elif char in ")>]}":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            result.append(value[start:index].strip())
            start = index + 1
    tail = value[start:].strip()
    if tail:
        result.append(tail)
    return result


def _write_publication_report(contracts: list[EndpointContract], output_dir: Path) -> None:
    counts: dict[str, int] = {}
    visibility: dict[str, int] = {}
    missing_reasons: dict[str, int] = {}
    for item in contracts:
        counts[item.publish_status] = counts.get(item.publish_status, 0) + 1
        visibility[item.visibility] = visibility.get(item.visibility, 0) + 1
        for reason in item.missing:
            missing_reasons[reason] = missing_reasons.get(reason, 0) + 1
    report = {
        "total_endpoints": len(contracts),
        "by_publish_status": counts,
        "by_visibility": visibility,
        "missing_reasons": dict(sorted(missing_reasons.items())),
        "public_ready": counts.get("ready", 0),
    }
    (output_dir / "publication_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")
    backlog = {
        "endpoints": [
            {
                "endpoint_id": item.endpoint_id,
                "method": item.method,
                "absolute_path": item.absolute_path,
                "publish_status": item.publish_status,
                "visibility": item.visibility,
                "missing": item.missing,
                "source_files": [item.source_file],
            }
            for item in contracts
            if item.publish_status != "ready"
        ]
    }
    (output_dir / "publication_backlog.json").write_text(json.dumps(backlog, indent=2, ensure_ascii=True), encoding="utf-8")


def _write_partial_evidence_map(contracts: list[EndpointContract], output_dir: Path) -> None:
    artifact_for_reason = {
        "absolute_public_path": "api_inventory.json",
        "auth_or_explicit_no_auth": "config_inventory.json",
        "request_schema": "schema_catalog.json",
        "response_schema": "schema_catalog.json",
        "status_codes": "error_inventory.json",
        "source_path_mismatch": "api_inventory.json",
        "unresolved_path_expression": "api_inventory.json",
        "malformed_path": "api_inventory.json",
        "malformed_placeholder": "api_inventory.json",
    }
    rows = []
    for item in contracts:
        if item.publish_status != "partial":
            continue
        rows.append(
            {
                "endpoint_id": item.endpoint_id,
                "method": item.method,
                "absolute_path": item.absolute_path,
                "missing": [
                    {
                        "field": reason,
                        "expected_artifact": artifact_for_reason.get(reason, "manual_review"),
                    }
                    for reason in item.missing
                ],
            }
        )
    (output_dir / "partial_evidence_map.json").write_text(
        json.dumps({"schema_version": "1.0", "endpoints": rows}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
