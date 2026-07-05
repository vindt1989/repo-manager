from __future__ import annotations

from itertools import product
from pathlib import Path
import re
from typing import Any

from .base import (
    DetectionResult,
    EndpointSurface,
    SemanticFrameworkIndex,
    annotation_http_methods,
    annotation_paths,
    annotation_simple_name,
    annotation_string_attribute,
    join_paths,
    path_evidence,
    reconcile_endpoint_surfaces,
)


SPRING_METHODS = {
    "GetMapping": ("GET",),
    "PostMapping": ("POST",),
    "PutMapping": ("PUT",),
    "DeleteMapping": ("DELETE",),
    "PatchMapping": ("PATCH",),
}
SPRING_MAPPING_ANNOTATIONS = {*SPRING_METHODS, "RequestMapping"}
SPRING_COMPONENTS = {"RestController", "Controller", "RequestMapping"}


class SpringFrameworkAdapter:
    framework = "spring"

    def __init__(self, *, base_path: str = "", repo_path: Path | None = None):
        self.base_path = base_path or (_discover_servlet_base_path(repo_path) if repo_path else "")

    def detect(self, semantic_store: Path) -> DetectionResult:
        index = SemanticFrameworkIndex(semantic_store)
        count = sum(
            1
            for annotations in index.annotations_by_owner.values()
            for annotation in annotations
            if annotation_simple_name(annotation["annotation_name"]) in SPRING_COMPONENTS | SPRING_MAPPING_ANNOTATIONS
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
            # An interface never serves HTTP on its own — only a concrete
            # @Controller / @RestController that implements it does. The mapping
            # annotations declared on the interface are still picked up when the
            # implementing class is processed (interface_method_annotations for the
            # method mapping, inherited_types for the class-level @RequestMapping).
            # Emitting the interface method as its own endpoint yields a phantom
            # duplicate whose path loses the implementer's base prefix (e.g.
            # "/{client_trx_id}" instead of "/v1/payments/{client_trx_id}").
            if owner.get("kind") == "interface":
                continue
            method_annotations = index.annotations(symbol["symbol_id"])
            if not _mapping_annotations(method_annotations, index):
                method_annotations = index.interface_method_annotations(owner, symbol)
            mappings = _method_mappings(method_annotations, index)
            if not mappings:
                continue
            class_annotations = list(index.annotations(owner["symbol_id"]))
            for inherited in index.inherited_types(owner["symbol_id"]):
                class_annotations.extend(index.annotations(inherited["symbol_id"]))
            class_paths = _class_paths(class_annotations, index)
            operation_id = _operation_id(method_annotations) or symbol.get("simple_name")
            for class_item, method_item in product(class_paths, mappings):
                class_path, class_evidence = class_item
                methods, method_path, method_evidence = method_item
                for method in methods:
                    absolute = join_paths(self.base_path, class_path, method_path)
                    endpoints.append(
                        EndpointSurface(
                            framework=self.framework,
                            method=method,
                            absolute_path=absolute,
                            runtime_handler_symbol=symbol["symbol_id"],
                            source_file=symbol["source_file"],
                            start_line=symbol.get("start_line"),
                            operation_id=operation_id,
                            path_evidence=tuple((*class_evidence, *method_evidence)),
                            evidence=tuple(
                                f"{item.source_file}:{item.start_line}:{item.expression}"
                                for item in (*class_evidence, *method_evidence)
                            ),
                        )
                    )
        return reconcile_endpoint_surfaces(endpoints)

    def extract_security(self, semantic_store: Path) -> list[dict[str, Any]]:
        return []

    def extract_error_mappings(self, semantic_store: Path) -> list[dict[str, Any]]:
        return []


def _mapping_annotations(
    annotations: list[dict[str, Any]],
    index: SemanticFrameworkIndex,
) -> list[dict[str, Any]]:
    return [
        annotation
        for annotation in annotations
        if annotation.get("target_kind") in {None, "method"}
        and (
            annotation_simple_name(annotation["annotation_name"]) in SPRING_MAPPING_ANNOTATIONS
            or any(
                annotation_simple_name(meta["annotation_name"]) in SPRING_MAPPING_ANNOTATIONS
                for meta in index.annotation_type_annotations(annotation["annotation_name"])
            )
        )
    ]


def _method_mappings(
    annotations: list[dict[str, Any]],
    index: SemanticFrameworkIndex,
) -> list[tuple[tuple[str, ...], str, tuple]]:
    mappings: list[tuple[tuple[str, ...], str, tuple]] = []
    for annotation in annotations:
        if annotation.get("target_kind") not in {None, "method"}:
            continue
        simple = annotation_simple_name(annotation["annotation_name"])
        mapping_annotation = annotation
        usage_paths = annotation_paths(annotation["expression"], index.constants)
        if simple not in SPRING_MAPPING_ANNOTATIONS:
            metas = [
                meta
                for meta in index.annotation_type_annotations(annotation["annotation_name"])
                if annotation_simple_name(meta["annotation_name"]) in SPRING_MAPPING_ANNOTATIONS
            ]
            if not metas:
                continue
            mapping_annotation = metas[0]
            simple = annotation_simple_name(mapping_annotation["annotation_name"])
        methods = SPRING_METHODS.get(simple) or tuple(annotation_http_methods(mapping_annotation["expression"]))
        if not methods:
            continue
        if mapping_annotation is annotation:
            for path in usage_paths:
                mappings.append(
                    (
                        tuple(methods),
                        path,
                        (path_evidence(annotation, path, "method_mapping"),),
                    )
                )
            continue
        meta_paths = annotation_paths(mapping_annotation["expression"], index.constants)
        for meta_path, usage_path in product(meta_paths, usage_paths):
            path = join_paths(meta_path, usage_path) if meta_path and usage_path else meta_path or usage_path
            evidence = (
                path_evidence(mapping_annotation, meta_path, "composed_method_mapping")
                if mapping_annotation is not annotation
                else path_evidence(annotation, path, "method_mapping"),
            )
            if mapping_annotation is not annotation:
                evidence = (*evidence, path_evidence(annotation, usage_path, "composed_annotation_usage"))
            mappings.append((tuple(methods), path, evidence))
    return mappings


def _class_paths(
    annotations: list[dict[str, Any]],
    index: SemanticFrameworkIndex,
) -> list[tuple[str, tuple]]:
    values: list[tuple[str, tuple]] = []
    for annotation in annotations:
        if annotation.get("target_kind") not in {None, "type"}:
            continue
        simple = annotation_simple_name(annotation["annotation_name"])
        if simple != "RequestMapping":
            continue
        if annotation_http_methods(annotation["expression"]):
            continue
        for value in annotation_paths(annotation["expression"], index.constants):
            values.append((value, (path_evidence(annotation, value, "class_mapping"),)))
    return values or [("", ())]


def _operation_id(annotations: list[dict[str, Any]]) -> str | None:
    for annotation in annotations:
        if annotation_simple_name(annotation["annotation_name"]) == "Operation":
            value = annotation_string_attribute(annotation["expression"], "operationId")
            if value:
                return value
    return None


def _discover_servlet_base_path(repo_path: Path) -> str:
    root = repo_path.resolve()
    context = ""
    servlet = ""
    for path in sorted(root.rglob("application*.properties")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        context = context or _property_value(text, "server.servlet.context-path")
        servlet = servlet or _property_value(text, "spring.mvc.servlet.path")
    for path in sorted([*root.rglob("application*.yaml"), *root.rglob("application*.yml")]):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        context = context or _yaml_nested_value(text, ("server", "servlet", "context-path"))
        servlet = servlet or _yaml_nested_value(text, ("spring", "mvc", "servlet", "path"))
    return join_paths(context, servlet) if context or servlet else ""


def _property_value(text: str, key: str) -> str:
    match = re.search(rf"(?m)^\s*{re.escape(key)}\s*[=:]\s*(\S+)\s*$", text)
    return match.group(1).strip("'\"") if match else ""


def _yaml_nested_value(text: str, keys: tuple[str, ...]) -> str:
    lines = text.splitlines()
    stack: list[tuple[int, str]] = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        key, value = stripped.split(":", 1)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = tuple(item[1] for item in stack) + (key.strip(),)
        if path == keys and value.strip():
            return value.strip().strip("'\"")
        if not value.strip():
            stack.append((indent, key.strip()))
    return ""
