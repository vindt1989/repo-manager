from __future__ import annotations

from itertools import product
from pathlib import Path
from typing import Any

from .base import (
    DetectionResult,
    EndpointSurface,
    SemanticFrameworkIndex,
    annotation_paths,
    annotation_simple_name,
    annotation_string_attribute,
    join_paths,
    path_evidence,
    reconcile_endpoint_surfaces,
)


JAXRS_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}


class JaxRsFrameworkAdapter:
    framework = "jaxrs"

    def __init__(self, *, base_path: str = ""):
        self.base_path = base_path

    def detect(self, semantic_store: Path) -> DetectionResult:
        index = SemanticFrameworkIndex(semantic_store)
        count = sum(
            1
            for annotations in index.annotations_by_owner.values()
            for annotation in annotations
            if annotation_simple_name(annotation["annotation_name"]) in JAXRS_METHODS | {"Path"}
            and _is_jaxrs_annotation(annotation["annotation_name"], index)
        )
        return DetectionResult(self.framework, count > 0, min(1.0, count / 3), count)

    def extract_endpoints(self, semantic_store: Path) -> list[EndpointSurface]:
        index = SemanticFrameworkIndex(semantic_store)
        endpoints: list[EndpointSurface] = []
        for symbol in index.symbols.values():
            if symbol.get("kind") != "method":
                continue
            owner = index.owner_type(symbol)
            if not owner:
                continue
            annotations = index.annotations(symbol["symbol_id"])
            methods = [
                annotation
                for annotation in annotations
                if annotation.get("target_kind") in {None, "method"}
                and annotation_simple_name(annotation["annotation_name"]) in JAXRS_METHODS
                and _is_jaxrs_annotation(annotation["annotation_name"], index)
            ]
            if not methods:
                continue
            method_paths = [
                (path, path_evidence(annotation, path, "method_path"))
                for annotation in annotations
                if annotation.get("target_kind") in {None, "method"}
                and annotation_simple_name(annotation["annotation_name"]) == "Path"
                and _is_jaxrs_annotation(annotation["annotation_name"], index)
                for path in annotation_paths(annotation["expression"], index.constants)
            ] or [("", None)]
            class_annotations = list(index.annotations(owner["symbol_id"]))
            for inherited in index.inherited_types(owner["symbol_id"]):
                class_annotations.extend(index.annotations(inherited["symbol_id"]))
            class_paths = [
                (path, path_evidence(annotation, path, "class_path"))
                for annotation in class_annotations
                if annotation.get("target_kind") in {None, "type"}
                and annotation_simple_name(annotation["annotation_name"]) == "Path"
                and _is_jaxrs_annotation(annotation["annotation_name"], index)
                for path in annotation_paths(annotation["expression"], index.constants)
            ] or [("", None)]
            operation_id = _operation_id(annotations) or symbol.get("simple_name")
            for method_annotation, class_item, method_item in product(methods, class_paths, method_paths):
                class_path, class_evidence = class_item
                method_path, method_evidence = method_item
                evidence = tuple(item for item in (class_evidence, method_evidence) if item)
                endpoints.append(
                    EndpointSurface(
                        framework=self.framework,
                        method=annotation_simple_name(method_annotation["annotation_name"]),
                        absolute_path=join_paths(self.base_path, class_path, method_path),
                        runtime_handler_symbol=symbol["symbol_id"],
                        source_file=symbol["source_file"],
                        start_line=symbol.get("start_line"),
                        operation_id=operation_id,
                        path_evidence=evidence,
                        evidence=tuple(
                            f"{item.source_file}:{item.start_line}:{item.expression}" for item in evidence
                        ),
                    )
                )
        return reconcile_endpoint_surfaces(endpoints)

    def extract_security(self, semantic_store: Path) -> list[dict[str, Any]]:
        return []

    def extract_error_mappings(self, semantic_store: Path) -> list[dict[str, Any]]:
        return []


def _is_jaxrs_annotation(name: str, index: SemanticFrameworkIndex) -> bool:
    if name.startswith(("jakarta.ws.rs.", "javax.ws.rs.")):
        return True
    if "." in name:
        return index.has_exact_annotation_type(name)
    return index.has_annotation_type(name)


def _operation_id(annotations: list[dict[str, Any]]) -> str | None:
    for annotation in annotations:
        if annotation_simple_name(annotation["annotation_name"]) == "Operation":
            value = annotation_string_attribute(annotation["expression"], "operationId")
            if value:
                return value
    return None
