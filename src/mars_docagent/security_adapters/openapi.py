from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from ..frameworks.base import join_paths


OPENAPI_NAMES = {"openapi.json", "openapi.yaml", "openapi.yml", "swagger.json", "swagger.yaml", "swagger.yml"}
HTTP_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}


@dataclass(frozen=True)
class OpenApiSecurity:
    authenticated: bool
    mechanism: str | None
    authority_kind: str | None
    authority_values: tuple[str, ...]
    required_headers: tuple[str, ...]
    evidence: tuple[str, ...]


@dataclass
class _Document:
    relative: str
    schemes: dict[str, tuple[str | None, str]]  # name -> (mechanism, evidence)
    global_security: list[str]
    operations: dict[tuple[str, str], OpenApiSecurity] = field(default_factory=dict)


class OpenApiSecurityAdapter:
    """Reads authentication schemes and per-operation security from OpenAPI docs."""

    def __init__(self, repo_path: Path):
        self.repo_path = repo_path.resolve()
        self._by_endpoint: dict[tuple[str, str], OpenApiSecurity] = {}
        self._mechanism: str | None = None
        self._load()

    @property
    def mechanism(self) -> str | None:
        return self._mechanism

    def for_endpoint(self, method: str, absolute_path: str) -> OpenApiSecurity | None:
        return self._by_endpoint.get((method.upper(), absolute_path))

    def _load(self) -> None:
        for path in sorted(self.repo_path.rglob("*")):
            if not path.is_file() or path.name.lower() not in OPENAPI_NAMES:
                continue
            document = _read_document(path)
            if not isinstance(document, dict):
                continue
            relative = path.relative_to(self.repo_path).as_posix()
            schemes = _security_schemes(document, relative)
            for mechanism, _ in schemes.values():
                if mechanism:
                    self._mechanism = self._mechanism or mechanism
            global_security = _requirement_names(document.get("security"))
            base = _server_base_path(document)
            for raw_path, operations in (document.get("paths") or {}).items():
                if not isinstance(operations, dict):
                    continue
                absolute = join_paths(base, str(raw_path))
                shared_headers = _header_parameters(operations.get("parameters"))
                for method, operation in operations.items():
                    if method.upper() not in HTTP_METHODS or not isinstance(operation, dict):
                        continue
                    self._by_endpoint[(method.upper(), absolute)] = _operation_security(
                        operation,
                        schemes,
                        global_security,
                        shared_headers,
                        relative,
                        method.upper(),
                        raw_path,
                    )


def _operation_security(
    operation: dict[str, Any],
    schemes: dict[str, tuple[str | None, str]],
    global_security: list[str],
    shared_headers: list[str],
    relative: str,
    method: str,
    raw_path: str,
) -> OpenApiSecurity:
    requirement = operation.get("security")
    names = _requirement_names(requirement) if requirement is not None else global_security
    authenticated = bool(names)
    mechanism = None
    evidence: list[str] = []
    for name in names:
        scheme_mechanism, scheme_evidence = schemes.get(name, (None, ""))
        mechanism = mechanism or scheme_mechanism
        if scheme_evidence:
            evidence.append(scheme_evidence)
    if authenticated:
        evidence.append(f"openapi:{relative}:{method} {raw_path}:security")
    headers = tuple(dict.fromkeys([*shared_headers, *_header_parameters(operation.get("parameters"))]))
    return OpenApiSecurity(
        authenticated=authenticated,
        mechanism=mechanism,
        authority_kind="authenticated_only" if authenticated else None,
        authority_values=(),
        required_headers=headers,
        evidence=tuple(evidence),
    )


def _security_schemes(document: dict[str, Any], relative: str) -> dict[str, tuple[str | None, str]]:
    schemes: dict[str, tuple[str | None, str]] = {}
    raw = (document.get("components") or {}).get("securitySchemes")
    if not isinstance(raw, dict):
        return schemes
    for name, definition in raw.items():
        if not isinstance(definition, dict):
            continue
        schemes[name] = (_scheme_mechanism(definition), f"openapi:{relative}:securityScheme:{name}")
    return schemes


def _scheme_mechanism(definition: dict[str, Any]) -> str | None:
    scheme_type = str(definition.get("type") or "").lower()
    if scheme_type == "http":
        scheme = str(definition.get("scheme") or "").lower()
        if scheme == "bearer":
            return "bearer"
        if scheme == "basic":
            return "basic"
        return "custom"
    if scheme_type == "oauth2":
        return "oauth2"
    if scheme_type == "openidconnect":
        return "oauth2"
    if scheme_type == "apikey":
        return "custom"
    return None


def _requirement_names(requirement: Any) -> list[str]:
    if not isinstance(requirement, list):
        return []
    names: list[str] = []
    for item in requirement:
        if isinstance(item, dict):
            names.extend(str(key) for key in item)
    return list(dict.fromkeys(names))


def _header_parameters(parameters: Any) -> list[str]:
    if not isinstance(parameters, list):
        return []
    headers: list[str] = []
    for parameter in parameters:
        if (
            isinstance(parameter, dict)
            and str(parameter.get("in")).lower() == "header"
            and parameter.get("required")
            and parameter.get("name")
        ):
            headers.append(str(parameter["name"]))
    return headers


def _server_base_path(document: dict[str, Any]) -> str:
    servers = document.get("servers")
    if not isinstance(servers, list) or not servers or not isinstance(servers[0], dict):
        return ""
    parsed = urlparse(str(servers[0].get("url") or ""))
    return (parsed.path if (parsed.scheme or parsed.netloc) else str(servers[0].get("url") or "")).rstrip("/")


def _read_document(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        return json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError):
        return None
