from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

from mars_docagent.models import Endpoint

JAVA_METHOD_ANNOTATIONS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
}
JAXRS_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}


def extract_api_inventory(repo_path: Path, indexed_paths: Iterable[str], output_dir: Path) -> list[Endpoint]:
    repo = repo_path.resolve()
    endpoints: list[Endpoint] = []
    for relative in indexed_paths:
        path = repo / relative
        if path.suffix == ".java":
            endpoints.extend(_extract_java_endpoints(path, relative))
        elif path.name in {"openapi.json", "swagger.json"}:
            endpoints.extend(_extract_openapi_json(path, relative))
        elif path.name in {"openapi.yaml", "openapi.yml", "swagger.yaml", "swagger.yml"}:
            endpoints.extend(_extract_openapi_yaml(path, relative))

    unique = _deduplicate(endpoints)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "api_inventory.json").write_text(
        json.dumps({"endpoints": [item.to_dict() for item in unique]}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    _write_error_inventory(unique, output_dir)
    _write_config_inventory(repo, indexed_paths, output_dir)
    return unique


def _write_error_inventory(endpoints: list[Endpoint], output_dir: Path) -> None:
    errors: list[dict[str, object]] = []
    for endpoint in endpoints:
        for code in endpoint.error_status_codes:
            errors.append(
                {
                    "endpoint": f"{endpoint.method} {endpoint.path}",
                    "status_code": code,
                    "source_file": endpoint.source_file,
                    "source": endpoint.source,
                    "evidence": endpoint.evidence,
                }
            )
    (output_dir / "error_inventory.json").write_text(json.dumps({"errors": errors}, indent=2, ensure_ascii=True), encoding="utf-8")


def _write_config_inventory(repo: Path, indexed_paths: Iterable[str], output_dir: Path) -> None:
    config_files: list[dict[str, object]] = []
    for relative in indexed_paths:
        path = repo / relative
        lower = path.name.lower()
        if lower.endswith((".properties", ".yaml", ".yml", ".xml", ".json", ".toml")) and any(
            token in lower for token in ("application", "config", "settings", "bootstrap", "openapi", "swagger")
        ):
            config_files.append({"path": relative, "kind": "config", "source": "index"})
    (output_dir / "config_inventory.json").write_text(json.dumps({"configs": config_files}, indent=2, ensure_ascii=True), encoding="utf-8")


def _extract_openapi_json(path: Path, relative: str) -> list[Endpoint]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    endpoints: list[Endpoint] = []
    paths = data.get("paths", {})
    if not isinstance(paths, dict):
        return endpoints
    for api_path, operations in paths.items():
        if not isinstance(operations, dict):
            continue
        for method, operation in operations.items():
            method_upper = method.upper()
            if method_upper not in JAXRS_METHODS:
                continue
            operation = operation if isinstance(operation, dict) else {}
            request_schema = _schema_name(operation.get("requestBody"))
            responses = operation.get("responses")
            response_schema = _first_response_schema(responses)
            status_codes = _status_codes(responses)
            auth = _openapi_auth(data, operation)
            endpoints.append(
                Endpoint(
                    method=method_upper,
                    path=str(api_path),
                    source="openapi",
                    source_file=relative,
                    operation_id=operation.get("operationId"),
                    request_schema=request_schema,
                    response_schema=response_schema,
                    auth=auth,
                    summary=operation.get("summary") or operation.get("description"),
                    parameters=_openapi_parameters(operation.get("parameters")),
                    status_codes=status_codes,
                    error_status_codes=[code for code in status_codes if code[:1] in {"4", "5"}],
                    evidence=[f"openapi:{relative}:{method_upper} {api_path}"],
                )
            )
    return endpoints


def _extract_openapi_yaml(path: Path, relative: str) -> list[Endpoint]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return []
    document_auth = _yaml_has_declared_security(lines)
    endpoints: list[Endpoint] = []
    in_paths = False
    current_path: str | None = None
    current_method: str | None = None
    operation_lines: list[str] = []

    def flush() -> None:
        if current_path and current_method and operation_lines:
            endpoints.append(_endpoint_from_openapi_yaml_operation(current_path, current_method, operation_lines, relative, document_auth))

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0 and stripped == "paths:":
            in_paths = True
            continue
        if indent == 0 and in_paths and stripped.endswith(":") and stripped != "paths:":
            flush()
            break
        if not in_paths:
            continue
        path_match = re.match(r"^ {2}(['\"]?/[^\n:'\"]+['\"]?):\s*$", raw)
        if path_match:
            flush()
            current_path = path_match.group(1).strip("'\"")
            current_method = None
            operation_lines = []
            continue
        method_match = re.match(r"^ {4}(get|post|put|delete|patch):\s*$", raw, flags=re.IGNORECASE)
        if method_match:
            flush()
            current_method = method_match.group(1).upper()
            operation_lines = []
            continue
        if current_path and current_method:
            operation_lines.append(raw)
    flush()
    return endpoints


def _endpoint_from_openapi_yaml_operation(path: str, method: str, lines: list[str], relative: str, document_auth: bool) -> Endpoint:
    operation_id = _yaml_scalar(lines, "operationId")
    summary = _yaml_scalar(lines, "summary") or _yaml_scalar(lines, "description")
    request_block = _yaml_section(lines, "requestBody", stop_keys={"responses"})
    responses_block = _yaml_section(lines, "responses")
    status_codes = _yaml_response_status_codes(responses_block)
    request_schema = _yaml_first_schema_name(request_block)
    response_schema = _yaml_first_schema_name(responses_block)
    auth = "declared" if document_auth or any("security:" in line for line in lines) else None
    return Endpoint(
        method=method,
        path=path,
        source="openapi",
        source_file=relative,
        operation_id=operation_id,
        request_schema=request_schema,
        response_schema=response_schema,
        auth=auth,
        summary=summary,
        parameters=_yaml_parameters(_yaml_section(lines, "parameters", stop_keys={"requestBody", "responses"})),
        status_codes=status_codes,
        error_status_codes=[code for code in status_codes if code[:1] in {"4", "5"}],
        evidence=[f"openapi:{relative}:{method} {path}"],
    )


def _extract_java_endpoints(path: Path, relative: str) -> list[Endpoint]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return []
    class_base = ""
    main_class_seen = False
    endpoints: list[Endpoint] = []
    pending_annotations: list[tuple[int, str]] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        line_no = idx + 1
        stripped = line.strip()
        if stripped.startswith("@"):
            pending_annotations.append((line_no, stripped))
            idx += 1
            continue

        if re.search(r"\b(class|interface)\s+[A-Za-z_][A-Za-z0-9_]*", stripped):
            if not main_class_seen:
                class_base = _class_base_path(pending_annotations) or class_base
                main_class_seen = True
            pending_annotations = []
            idx += 1
            continue

        if " public " not in f" {stripped} " and not stripped.startswith("public "):
            if pending_annotations and stripped:
                annotation_line, annotation = pending_annotations[-1]
                pending_annotations[-1] = (annotation_line, f"{annotation} {stripped}")
            idx += 1
            continue

        method_annotations = pending_annotations
        operation = _operation_from_annotations(method_annotations)
        pending_annotations = []
        if not operation:
            idx += 1
            continue
        signature_lines = [stripped]
        while idx + 1 < len(lines) and "{" not in " ".join(signature_lines) and ";" not in " ".join(signature_lines):
            idx += 1
            signature_lines.append(lines[idx].strip())
        signature = " ".join(signature_lines)
        method, method_path, annotation_line = operation
        absolute = _join_paths(class_base, method_path)
        return_type = _response_type(signature)
        swagger_response = _swagger_response_schema(method_annotations)
        response_schema = return_type or swagger_response
        request_schema = (
            _request_type(signature)
            or _java_body_parameter_type(method, signature, method_annotations)
            or _swagger_request_schema(method_annotations)
        )
        status_codes = _java_status_codes(method_annotations, signature)
        endpoints.append(
            Endpoint(
                method=method,
                path=absolute,
                source="java",
                source_file=relative,
                line=annotation_line,
                operation_id=_method_name(signature),
                request_schema=request_schema,
                response_schema=response_schema,
                auth=_java_auth(lines),
                parameters=_java_parameters(signature),
                status_codes=status_codes,
                error_status_codes=[code for code in status_codes if code[:1] in {"4", "5"}],
                evidence=[
                    f"java:{relative}:{annotation_line}",
                    *([f"java_request_schema:{relative}:{annotation_line}"] if request_schema else []),
                    *([f"java_response_schema:{relative}:{annotation_line}"] if response_schema else []),
                    *([f"java_status_annotation:{relative}:{annotation_line}"] if _has_explicit_status(method_annotations) else []),
                    *(
                        [f"java_status_return_contract:{relative}:{annotation_line}"]
                        if status_codes and not _has_explicit_status(method_annotations)
                        else []
                    ),
                ],
            )
        )
        idx += 1
    return endpoints


def _operation_from_annotations(annotations: list[tuple[int, str]]) -> tuple[str, str, int] | None:
    path_candidate = ""
    method_candidate: tuple[str, int] | None = None
    for line_no, annotation in annotations:
        for name, method in JAVA_METHOD_ANNOTATIONS.items():
            if annotation.startswith(f"@{name}"):
                method_candidate = (method, line_no)
                path_candidate = _annotation_value(annotation) or path_candidate
        if annotation.startswith("@RequestMapping"):
            method = _request_mapping_method(annotation)
            if method:
                method_candidate = (method, line_no)
                path_candidate = _annotation_value(annotation) or path_candidate
        if annotation.startswith("@Path"):
            path_candidate = _annotation_value(annotation) or path_candidate
        for method in JAXRS_METHODS:
            if annotation.startswith(f"@{method}"):
                method_candidate = (method, line_no)
    if not method_candidate:
        return None
    return method_candidate[0], path_candidate, method_candidate[1]


def _annotation_path(annotation: str, name: str) -> str | None:
    if not annotation.startswith(f"@{name}"):
        return None
    return _annotation_value(annotation)


def _class_base_path(annotations: list[tuple[int, str]]) -> str | None:
    for _, annotation in annotations:
        class_path = _annotation_path(annotation, "RequestMapping") or _annotation_path(annotation, "Path")
        if class_path is not None:
            return class_path
    return None


def _annotation_value(annotation: str) -> str | None:
    match = re.search(r'"([^"]*)"', annotation)
    if match:
        return match.group(1)
    return None


def _request_mapping_method(annotation: str) -> str | None:
    match = re.search(r"method\s*=\s*RequestMethod\.([A-Z]+)", annotation)
    if match:
        return match.group(1)
    return None


def _join_paths(base: str, leaf: str) -> str:
    parts = [part.strip("/") for part in (base, leaf) if part and part.strip("/")]
    if not parts:
        return "/"
    return "/" + "/".join(parts)


def _method_name(signature: str) -> str | None:
    match = re.search(r"\s([A-Za-z_][A-Za-z0-9_]*)\s*\(", signature)
    return match.group(1) if match else None


def _request_type(signature: str) -> str | None:
    match = re.search(r"@RequestBody\s+([A-Za-z0-9_.$<>]+)", signature)
    return match.group(1) if match else None


def _response_type(signature: str) -> str | None:
    cleaned = re.sub(r"\bpublic\s+", "", signature).strip()
    match = re.match(r"([A-Za-z0-9_.$<>?]+)\s+[A-Za-z_][A-Za-z0-9_]*\s*\(", cleaned)
    if not match:
        return None
    response = match.group(1)
    return None if response == "void" else response


def _schema_name(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    content = value.get("content")
    if isinstance(content, dict):
        for media in content.values():
            schema = media.get("schema") if isinstance(media, dict) else None
            if isinstance(schema, dict):
                ref = schema.get("$ref")
                if isinstance(ref, str):
                    return ref.rsplit("/", 1)[-1]
                schema_type = schema.get("type")
                if isinstance(schema_type, str):
                    return schema_type
    return None


def _status_codes(value: object) -> list[str]:
    if not isinstance(value, dict):
        return []
    return sorted(str(key) for key in value.keys())


def _openapi_auth(document: dict[str, object], operation: dict[str, object]) -> str | None:
    security = operation.get("security", document.get("security"))
    if security == []:
        return "none"
    schemes = document.get("components", {}).get("securitySchemes") if isinstance(document.get("components"), dict) else None
    if security or schemes:
        return "declared"
    return None


def _openapi_parameters(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    params: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        params.append(
            {
                "name": item.get("name"),
                "in": item.get("in"),
                "required": bool(item.get("required", False)),
                "schema": _parameter_schema_name(item.get("schema")),
            }
        )
    return params


def _parameter_schema_name(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    ref = value.get("$ref")
    if isinstance(ref, str):
        return ref.rsplit("/", 1)[-1]
    schema_type = value.get("type")
    return schema_type if isinstance(schema_type, str) else None


def _java_parameters(signature: str) -> list[dict[str, object]]:
    params: list[dict[str, object]] = []
    for annotation, location in (
        ("PathVariable", "path"),
        ("RequestParam", "query"),
        ("RequestHeader", "header"),
        ("PathParam", "path"),
        ("QueryParam", "query"),
        ("HeaderParam", "header"),
    ):
        for match in re.finditer(rf"@{annotation}(?:\(([^)]*)\))?\s+([A-Za-z0-9_.$<>]+)\s+([A-Za-z_][A-Za-z0-9_]*)", signature):
            raw_name = _annotation_argument_name(match.group(1)) or match.group(3)
            params.append({"name": raw_name, "in": location, "required": True, "schema": match.group(2)})
    return params


def _annotation_argument_name(value: str | None) -> str | None:
    if not value:
        return None
    quoted = re.search(r'"([^"]+)"', value)
    if quoted:
        return quoted.group(1)
    named = re.search(r"(?:name|value)\s*=\s*\"([^\"]+)\"", value)
    if named:
        return named.group(1)
    return None


def _java_status_codes(annotations: list[tuple[int, str]], signature: str) -> list[str]:
    joined = " ".join(annotation for _, annotation in annotations) + " " + signature
    api_response_codes = sorted(dict.fromkeys(re.findall(r"responseCode\s*=\s*\"([1-5][0-9][0-9])\"", joined)))
    if api_response_codes:
        return api_response_codes
    response_status = re.search(r"@ResponseStatus\((?:code\s*=\s*)?HttpStatus\.([A-Z_]+)", joined)
    if response_status:
        mapped = _http_status_name_to_code(response_status.group(1))
        if mapped:
            return [mapped]
    response_type = _response_type(signature)
    if response_type in {"Response", "ResponseEntity", "Object"}:
        return []
    if response_type is None:
        return ["204"]
    return ["200"]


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


def _java_auth(lines: list[str]) -> str | None:
    content = "\n".join(lines)
    if any(token in content for token in ("@PreAuthorize", "@Secured", "@RolesAllowed")):
        return "declared"
    if "permitAll" in content:
        return "none"
    if any(token in content for token in ("authenticatedUser()", "validateHasReadPermission", "validateHasPermissionTo")):
        return "declared"
    return None


def _swagger_request_schema(annotations: list[tuple[int, str]]) -> str | None:
    joined = " ".join(annotation for _, annotation in annotations)
    if "@RequestBody" not in joined:
        return None
    match = re.search(r"implementation\s*=\s*([A-Za-z0-9_.$]+)\.class", joined)
    return match.group(1).rsplit(".", 1)[-1] if match else None


def _swagger_response_schema(annotations: list[tuple[int, str]]) -> str | None:
    joined = " ".join(annotation for _, annotation in annotations)
    if "@ApiResponse" not in joined:
        return None
    match = re.search(
        r"@ApiResponse\b.*?(?:@Schema|@ArraySchema)\s*\([^)]*implementation\s*=\s*([A-Za-z0-9_.$]+)\.class",
        joined,
    )
    return match.group(1).rsplit(".", 1)[-1] if match else None


def _java_body_parameter_type(
    method: str,
    signature: str,
    annotations: list[tuple[int, str]],
) -> str | None:
    if method not in {"POST", "PUT", "PATCH"}:
        return None
    joined = " ".join(annotation for _, annotation in annotations)
    if "@Consumes" not in joined and "@RequestBody" not in joined:
        return None
    params_match = re.search(r"\((.*)\)", signature)
    if not params_match:
        return None
    for raw in _split_java_parameters(params_match.group(1)):
        if any(token in raw for token in ("@PathParam", "@PathVariable", "@QueryParam", "@RequestParam", "@HeaderParam", "@Context")):
            continue
        cleaned = re.sub(r"@\w+(?:\([^)]*\))?\s*", "", raw)
        cleaned = re.sub(r"\bfinal\s+", "", cleaned).strip()
        match = re.match(r"([A-Za-z0-9_.$<>?]+)\s+[A-Za-z_][A-Za-z0-9_]*$", cleaned)
        if match:
            return match.group(1).rsplit(".", 1)[-1]
    return None


def _split_java_parameters(value: str) -> list[str]:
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


def _has_explicit_status(annotations: list[tuple[int, str]]) -> bool:
    joined = " ".join(annotation for _, annotation in annotations)
    return bool(re.search(r'responseCode\s*=\s*"[1-5][0-9][0-9]"', joined) or "@ResponseStatus" in joined)


def _first_response_schema(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    for status in ("200", "201", "202", "204", "default"):
        if status in value:
            if status == "204":
                return "no_content"
            schema = _schema_name(value[status])
            if schema:
                return schema
    return None


def _yaml_has_declared_security(lines: list[str]) -> bool:
    return any(re.match(r"^\s*securitySchemes:\s*$", line) or re.match(r"^security:\s*$", line) for line in lines)


def _yaml_scalar(lines: list[str], key: str) -> str | None:
    pattern = re.compile(rf"^\s*{re.escape(key)}:\s*(.+?)\s*$")
    for line in lines:
        match = pattern.match(line)
        if match:
            return match.group(1).strip("'\"")
    return None


def _yaml_section(lines: list[str], key: str, stop_keys: set[str] | None = None) -> list[str]:
    stop_keys = stop_keys or set()
    start_index: int | None = None
    start_indent = 0
    for idx, line in enumerate(lines):
        match = re.match(rf"^(\s*){re.escape(key)}:\s*$", line)
        if match:
            start_index = idx + 1
            start_indent = len(match.group(1))
            break
    if start_index is None:
        return []
    result: list[str] = []
    for line in lines[start_index:]:
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip(" "))
        top_key = stripped.rstrip(":")
        if indent <= start_indent and stripped.endswith(":"):
            break
        if indent == start_indent + 2 and top_key in stop_keys:
            break
        result.append(line)
    return result


def _yaml_response_status_codes(lines: list[str]) -> list[str]:
    codes: list[str] = []
    for line in lines:
        match = re.match(r"^\s*['\"]?([1-5][0-9][0-9]|default)['\"]?:\s*$", line)
        if match:
            codes.append(match.group(1))
    return sorted(dict.fromkeys(codes))


def _yaml_first_schema_name(lines: list[str]) -> str | None:
    for line in lines:
        ref = re.search(r"\$ref:\s*['\"]?([^'\"]+)['\"]?", line)
        if ref:
            return ref.group(1).rsplit("/", 1)[-1]
        schema_type = re.search(r"type:\s*([A-Za-z0-9_.-]+)", line)
        if schema_type:
            return schema_type.group(1)
    return None


def _yaml_parameters(lines: list[str]) -> list[dict[str, object]]:
    params: list[dict[str, object]] = []
    current: dict[str, object] = {}
    for line in lines:
        name = re.match(r"^\s*-\s+name:\s*(.+?)\s*$", line)
        if name:
            if current:
                params.append(_normalize_yaml_param(current))
            current = {"name": name.group(1).strip("'\"")}
            continue
        field = re.match(r"^\s*(in|required|type):\s*(.+?)\s*$", line)
        if field and current is not None:
            key, value = field.group(1), field.group(2).strip("'\"")
            current[key] = value
    if current:
        params.append(_normalize_yaml_param(current))
    return params


def _normalize_yaml_param(value: dict[str, object]) -> dict[str, object]:
    return {
        "name": value.get("name"),
        "in": value.get("in"),
        "required": str(value.get("required", "false")).lower() == "true",
        "schema": value.get("type"),
    }


def _deduplicate(endpoints: list[Endpoint]) -> list[Endpoint]:
    seen: set[tuple[str, str, str]] = set()
    result: list[Endpoint] = []
    for endpoint in endpoints:
        key = (endpoint.method, endpoint.path, endpoint.source_file)
        if key in seen:
            continue
        seen.add(key)
        result.append(endpoint)
    return result
