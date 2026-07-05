from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.dto_catalog import build_dto_catalog, referenced_schema_types, resolve_index


def _write_ir(directory: Path, records: list[dict]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "java-semantic.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )


def _type(qualified: str, kind: str = "class") -> dict:
    return {
        "record_type": "symbol",
        "kind": kind,
        "symbol_id": f"java:{qualified}",
        "qualified_name": qualified,
        "simple_name": qualified.split(".")[-1],
        "source_file": "src/main/java/example/Dto.java",
    }


def _field(owner: str, name: str, declared_type: str) -> dict:
    return {
        "record_type": "symbol",
        "kind": "field",
        "symbol_id": f"java:{owner}#{name}",
        "qualified_name": f"{owner}#{name}",
        "simple_name": name,
        "declared_type": declared_type,
    }


def _annotation(owner: str, name: str, expression: str) -> dict:
    return {
        "record_type": "annotation",
        "owner_symbol_id": f"java:{owner}",
        "annotation_name": name,
        "expression": expression,
        "source_file": "src/main/java/example/Dto.java",
        "start_line": 10,
    }


def test_build_dto_catalog_extracts_schema_metadata_and_nested_types(tmp_path: Path) -> None:
    root = "com.example.dto.response.PaymentResponse"
    nested = "com.example.dto.response.PaymentResponse.AmountDetails"
    _write_ir(
        tmp_path,
        [
            _type(root),
            _type(nested),
            _field(root, "status", "String"),
            _field(root, "amount", "PaymentResponse.AmountDetails"),
            _field(nested, "currency", "String"),
            _annotation(
                f"{root}#status",
                "io.swagger.v3.oas.annotations.media.Schema",
                '@Schema(description = "Estado de la operación", example = "PAID", '
                'allowableValues = {"PAID", "PENDING"})',
            ),
            _annotation(f"{root}#amount", "jakarta.validation.constraints.NotNull", "@NotNull"),
            _annotation(
                f"{nested}#currency",
                "io.swagger.v3.oas.annotations.media.Schema",
                '@Schema(description = "Moneda ISO 4217 con acento: configuración", example = "ARS")',
            ),
        ],
    )

    catalog = build_dto_catalog(tmp_path)

    assert root in catalog
    assert nested in catalog  # nested inner class defined, not just referenced

    fields = {field.name: field for field in catalog[root].fields}
    assert fields["status"].description == "Estado de la operación"
    assert fields["status"].example == "PAID"
    assert fields["status"].allowed_values == ("PAID", "PENDING")
    assert fields["amount"].required is True  # @NotNull

    # UTF-8 accented text survives unescaping.
    assert catalog[nested].fields[0].description == "Moneda ISO 4217 con acento: configuración"


def test_resolve_index_and_referenced_types(tmp_path: Path) -> None:
    root = "com.example.dto.response.PaymentResponse"
    nested = "com.example.dto.response.PaymentResponse.AmountDetails"
    _write_ir(
        tmp_path,
        [
            _type(root),
            _type(nested),
            _field(root, "amount", "List<PaymentResponse.AmountDetails>"),
            _field(nested, "currency", "String"),
        ],
    )
    catalog = build_dto_catalog(tmp_path)
    index = resolve_index(catalog)

    assert index.get("AmountDetails") == nested
    assert index.get("PaymentResponse.AmountDetails") == nested
    referenced = referenced_schema_types("List<PaymentResponse.AmountDetails>")
    assert "PaymentResponse.AmountDetails" in referenced
    # The full token resolves to the nested schema via the suffix index.
    assert index.get(referenced[-1].split(".")[-1]) == nested
    assert referenced_schema_types("String") == []


def test_non_dto_classes_without_schema_are_skipped(tmp_path: Path) -> None:
    service = "com.example.service.PaymentService"
    _write_ir(
        tmp_path,
        [
            _type(service),
            _field(service, "repository", "PaymentRepository"),
        ],
    )
    assert build_dto_catalog(tmp_path) == {}
