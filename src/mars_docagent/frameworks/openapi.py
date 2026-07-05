from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import yaml

from .base import (
    DetectionResult,
    EndpointSurface,
    SemanticFrameworkIndex,
    annotation_simple_name,
    join_paths,
    reconcile_endpoint_surfaces,
)


HTTP_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
OPENAPI_NAMES = {"openapi.json", "openapi.yaml", "openapi.yml", "swagger.json", "swagger.yaml", "swagger.yml"}


class OpenApiFrameworkAdapter:
    framework = "openapi"

    def __init__(self, repo_path: Path):
        self.repo_path = repo_path.resolve()

    def detect(self, semantic_store: Path) -> DetectionResult:
        documents = list(self._documents())
        return DetectionResult(self.framework, bool(documents), 1.0 if documents else 0.0, len(documents))

    def extract_endpoints(self, semantic_store: Path) -> list[EndpointSurface]:
        handlers = self._operation_handlers(semantic_store) if semantic_store.is_file() else {}
        endpoints: list[EndpointSurface] = []
        for document in self._documents():
            relative = document.relative_to(self.repo_path).as_posix()
            if document.suffix == ".json":
                endpoints.extend(self._json_endpoints(document, relative, handlers))
            else:
                endpoints.extend(self._yaml_endpoints(document, relative, handlers))
        return reconcile_endpoint_surfaces(endpoints)

    def extract_security(self, semantic_store: Path) -> list[dict[str, Any]]:
        return []

    def extract_error_mappings(self, semantic_store: Path) -> list[dict[str, Any]]:
        return []

    def _documents(self) -> Iterable[Path]:
        for path in sorted(self.repo_path.rglob("*")):
            if path.is_file() and path.name.lower() in OPENAPI_NAMES:
                yield path

    def _json_endpoints(
        self,
        path: Path,
        relative: str,
        handlers: dict[str, dict[str, Any]],
    ) -> list[EndpointSurface]:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return []
        return self._document_endpoints(document, relative, handlers)

    def _document_endpoints(
        self,
        document: dict[str, Any],
        relative: str,
        handlers: dict[str, dict[str, Any]],
    ) -> list[EndpointSurface]:
        endpoints: list[EndpointSurface] = []
        base_path = _json_server_base_path(document)
        for api_path, operations in document.get("paths", {}).items():
            if not isinstance(operations, dict):
                continue
            for method, operation in operations.items():
                method_upper = method.upper()
                if method_upper not in HTTP_METHODS or not isinstance(operation, dict):
                    continue
                operation_id = operation.get("operationId")
                handler = handlers.get(str(operation_id)) if operation_id else None
                request_schema_name, request_schema, request_required = _request_schema(document, operation)
                response_status, response_schema_name, response_schema = _response_schema(document, operation)
                endpoints.append(
                    EndpointSurface(
                        framework=self.framework,
                        method=method_upper,
                        absolute_path=join_paths(base_path, str(api_path)),
                        runtime_handler_symbol=(
                            handler["symbol_id"]
                            if handler
                            else f"openapi:{operation_id or method_upper + ':' + str(api_path)}"
                        ),
                        source_file=relative,
                        start_line=None,
                        source="openapi",
                        operation_id=operation_id,
                        evidence=tuple(
                            [
                                f"openapi:{relative}:{method_upper} {api_path}",
                                *(
                                    [f"operation_handler:{handler['source_file']}:{handler.get('start_line')}"]
                                    if handler
                                    else []
                                ),
                            ]
                        ),
                        metadata={
                            "summary": operation.get("summary") or operation.get("description"),
                            "responses": sorted(str(code) for code in operation.get("responses", {})),
                            "server_base_path": base_path,
                            "request_schema_name": request_schema_name,
                            "request_schema": request_schema,
                            "request_required": request_required,
                            "response_status": response_status,
                            "response_schema_name": response_schema_name,
                            "response_schema": response_schema,
                        },
                    )
                )
        return endpoints

    def _yaml_endpoints(
        self,
        path: Path,
        relative: str,
        handlers: dict[str, dict[str, Any]],
    ) -> list[EndpointSurface]:
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            return []
        if not isinstance(document, dict):
            return []
        return self._document_endpoints(document, relative, handlers)

    def _operation_handlers(self, semantic_store: Path) -> dict[str, dict[str, Any]]:
        index = SemanticFrameworkIndex(semantic_store)
        candidates: dict[str, list[dict[str, Any]]] = {}
        for symbol in index.symbols.values():
            if symbol.get("kind") != "method" or not symbol.get("simple_name"):
                continue
            owner = index.owner_type(symbol)
            if not owner:
                continue
            owner_annotations = {
                annotation_simple_name(annotation["annotation_name"])
                for annotation in index.annotations(owner["symbol_id"])
            }
            if not owner_annotations.intersection({"RestController", "Controller", "Path"}):
                continue
            candidates.setdefault(symbol["simple_name"], []).append(symbol)
        return {
            operation_id: values[0]
            for operation_id, values in candidates.items()
            if len(values) == 1
        }


def _json_server_base_path(document: dict[str, Any]) -> str:
    servers = document.get("servers")
    if not isinstance(servers, list) or not servers or not isinstance(servers[0], dict):
        return ""
    return _url_path(str(servers[0].get("url") or ""))


def _yaml_server_base_path(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    before_paths = text.split("\npaths:", 1)[0]
    match = re.search(r"(?m)^\s*-\s*url:\s*['\"]?([^'\"\s]+)", before_paths)
    return _url_path(match.group(1)) if match else ""


def _url_path(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return parsed.path.rstrip("/")
    return value.rstrip("/")


def _request_schema(
    document: dict[str, Any],
    operation: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None, bool]:
    request_body = operation.get("requestBody")
    if not isinstance(request_body, dict):
        return None, None, False
    content = request_body.get("content")
    if not isinstance(content, dict):
        return None, None, bool(request_body.get("required"))
    media = content.get("application/json") or next(
        (value for value in content.values() if isinstance(value, dict)),
        None,
    )
    schema = media.get("schema") if isinstance(media, dict) else None
    if not isinstance(schema, dict):
        return None, None, bool(request_body.get("required"))
    name = None
    if isinstance(schema.get("$ref"), str):
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        resolved = document.get("components", {}).get("schemas", {}).get(name)
        if isinstance(resolved, dict):
            schema = resolved
    return name or schema.get("title"), _resolve_schema(document, schema), bool(request_body.get("required"))


def _response_schema(
    document: dict[str, Any],
    operation: dict[str, Any],
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    responses = operation.get("responses")
    if not isinstance(responses, dict):
        return None, None, None
    successful = sorted(
        (
            (str(code), response)
            for code, response in responses.items()
            if str(code).startswith("2") and isinstance(response, dict)
        ),
        key=lambda item: item[0],
    )
    for status, response in successful:
        content = response.get("content")
        if not isinstance(content, dict):
            continue
        media = content.get("application/json") or next(
            (value for value in content.values() if isinstance(value, dict)),
            None,
        )
        schema = media.get("schema") if isinstance(media, dict) else None
        if not isinstance(schema, dict):
            continue
        name = None
        if isinstance(schema.get("$ref"), str):
            name = str(schema["$ref"]).rsplit("/", 1)[-1]
        elif schema.get("type") == "array" and isinstance(schema.get("items"), dict):
            name = _schema_reference_name(schema["items"])
        return status, name or schema.get("title"), _resolve_schema(document, schema)
    return (successful[0][0], None, None) if successful else (None, None, None)


def _resolve_schema(
    document: dict[str, Any],
    schema: dict[str, Any],
    seen: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    if isinstance(schema.get("$ref"), str):
        reference = str(schema["$ref"])
        if reference in seen:
            return {"$ref": reference}
        name = reference.rsplit("/", 1)[-1]
        target = document.get("components", {}).get("schemas", {}).get(name)
        if isinstance(target, dict):
            return _resolve_schema(document, target, seen | {reference})
    merged = {key: value for key, value in schema.items() if key != "allOf"}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for component in schema.get("allOf", []):
        if not isinstance(component, dict):
            continue
        resolved = _resolve_schema(document, component, seen)
        if isinstance(resolved.get("properties"), dict):
            properties.update(resolved["properties"])
        required.extend(str(value) for value in resolved.get("required", []))
        for key, value in resolved.items():
            if key not in {"properties", "required", "$ref"}:
                merged.setdefault(key, value)
    if isinstance(schema.get("properties"), dict):
        properties.update(schema["properties"])
    if isinstance(schema.get("items"), dict):
        merged["items"] = _resolve_schema(document, schema["items"], seen)
    required.extend(str(value) for value in schema.get("required", []))
    if properties:
        merged["properties"] = properties
        merged.setdefault("type", "object")
    if required:
        merged["required"] = list(dict.fromkeys(required))
    return merged


def _schema_reference_name(schema: dict[str, Any]) -> str | None:
    reference = schema.get("$ref")
    return str(reference).rsplit("/", 1)[-1] if isinstance(reference, str) else None
