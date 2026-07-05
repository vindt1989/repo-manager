from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class IndexedFile:
    path: str
    size_bytes: int
    sha256: str
    language: str
    kind: str
    module: str = "root"
    manifest: str | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    source: str
    source_file: str
    line: int | None = None
    operation_id: str | None = None
    request_schema: str | None = None
    response_schema: str | None = None
    auth: str | None = None
    summary: str | None = None
    parameters: list[dict[str, Any]] = field(default_factory=list)
    status_codes: list[str] = field(default_factory=list)
    error_status_codes: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EndpointContract:
    endpoint_id: str
    method: str
    path: str
    absolute_path: str
    visibility: str
    publish_status: str
    code_detected: bool
    runtime_exposed: bool
    openapi_verified: bool
    partner_supported: bool
    contract_complete: bool
    missing: list[str] = field(default_factory=list)
    source_file: str = ""
    line: int | None = None
    request_schema: str | None = None
    response_schema: str | None = None
    auth: str | None = None
    parameters: list[dict[str, Any]] = field(default_factory=list)
    status_codes: list[str] = field(default_factory=list)
    error_status_codes: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    test_evidence: str = "none"
    test_files: list[str] = field(default_factory=list)
    confidence: str = "deterministic"
    auth_evidence: str = "unknown"
    status_evidence: str = "unknown"
    request_schema_evidence: str = "none"
    response_schema_evidence: str = "none"
    example_eligible: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SchemaField:
    name: str
    type: str
    required: bool = False
    source: str = "java"
    constraints: str = ""
    description: str = ""
    example: str = ""
    allowed_values: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SchemaDefinition:
    name: str
    source_file: str
    source: str
    fields: list[SchemaField] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["fields"] = [field.to_dict() for field in self.fields]
        return data


@dataclass(frozen=True)
class TestEvidence:
    method: str
    path: str
    level: str
    files: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def repo_name(repo_path: Path) -> str:
    return repo_path.resolve().name
