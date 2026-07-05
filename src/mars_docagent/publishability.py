"""Framework-agnostic publishability classification.

Deciding *whether an endpoint is real, public, partner-facing API worth
documenting* is independent of *how* it was extracted (Spring, JAX-RS, Express,
FastAPI...). This module models the underlying intent — "is this exposed in
production and meant for integrators?" — from converging, explainable evidence
signals, and degrades fail-closed when evidence is weak.

Signals, strongest first:
  1. Deployment truth   — present in an OpenAPI spec ⇒ authoritative "public".
  2. Provenance         — defined under a test / generated / sample source root.
  3. Path markers       — ``/internal`` and friends.

Every non-public decision carries a machine-readable ``reason`` and the evidence
that produced it, so exclusions are auditable rather than opaque.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field


# Test fixtures: source roots and per-file naming conventions across ecosystems.
_TEST_DIR_MARKERS = (
    "src/test/",
    "src/integration-test/",
    "src/androidTest/",
    "/tests/",
    "/test/",
    "/__tests__/",
    "/spec/",
)
_TEST_FILE_GLOBS = (
    "*Test.java", "*Tests.java", "*IT.java", "*ITCase.java", "*TestCase.java",
    "test_*.py", "*_test.py",
    "*.test.ts", "*.test.js", "*.spec.ts", "*.spec.js",
    "*_test.go",
    "*_spec.rb", "*_test.rb",
)
_GENERATED_MARKERS = ("/generated/", ".gen.", "build/generated", "target/generated")
# Sample/demo markers are bounded by slashes and use plural/specific forms so a
# legitimate package named ``example`` or ``mock`` is not mistaken for a sample.
_SAMPLE_MARKERS = ("/samples/", "/examples/", "/demo/", "/demos/", "/fixtures/", "/mocks/", "/sample-app/")
_INTERNAL_PATH_MARKERS = ("/internal", "/admin", "/_internal", "/private")
# Infrastructure / tooling routes: API-doc viewers, spec endpoints, health and
# monitoring. They are reachable but are not the partner-facing API contract
# (e.g. /docs and /scalar serve HTML UIs, not JSON), so they are not documented.
_INFRA_PATHS = (
    "/docs", "/scalar", "/redoc",
    "/swagger-ui", "/swagger-ui.html", "/swagger-resources",
    "/api-docs", "/v2/api-docs", "/v3/api-docs", "/openapi", "/openapi.json",
    "/actuator", "/webjars", "/favicon.ico", "/error",
)


def _is_infra_path(path: str) -> bool:
    lowered = (path or "").lower().rstrip("/")
    return any(lowered == marker or lowered.startswith(marker + "/") for marker in _INFRA_PATHS)


@dataclass(frozen=True)
class PublishabilityConfig:
    """Per-run escape hatch for repos that do not follow conventions.

    Defaults are production-safe; a run may declare overrides for an anomalous
    repository without weakening the global policy.
    """

    # Force-exclude any endpoint whose source_file or path matches these globs.
    exclude_globs: tuple[str, ...] = ()
    # Force-include (re-publish) endpoints that classification would exclude.
    # Applied last, so it is the explicit human override of last resort.
    include_globs: tuple[str, ...] = ()
    # Treat presence in an OpenAPI spec as authoritative proof of "public".
    trust_openapi: bool = True
    # Exclude endpoints defined in generated / sample / demo code by default.
    exclude_generated: bool = True
    exclude_samples: bool = True

    @classmethod
    def from_run_config(cls, config: dict | None) -> "PublishabilityConfig":
        config = config or {}
        pub = config.get("publishability") or {}
        return cls(
            exclude_globs=tuple(pub.get("exclude_globs") or config.get("exclude_globs") or ()),
            include_globs=tuple(pub.get("include_globs") or config.get("include_globs") or ()),
            trust_openapi=bool(pub.get("trust_openapi", True)),
            exclude_generated=bool(pub.get("exclude_generated", True)),
            exclude_samples=bool(pub.get("exclude_samples", True)),
        )


@dataclass
class PublishabilityDecision:
    visibility: str  # "public" | "internal" | "test"
    reason: str  # short machine-readable code, "" when public
    evidence: list[str] = field(default_factory=list)

    @property
    def is_public(self) -> bool:
        return self.visibility == "public"


def _matches_any(needle: str, globs: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(needle, pattern) for pattern in globs)


def classify_provenance(source_file: str) -> str:
    """Return "test" | "generated" | "sample" | "production" for a source path."""
    lowered = (source_file or "").replace("\\", "/").lower()
    name = lowered.rsplit("/", 1)[-1]
    if any(marker in lowered for marker in _TEST_DIR_MARKERS) or _matches_any(
        name, tuple(g.lower() for g in _TEST_FILE_GLOBS)
    ):
        return "test"
    if any(marker in lowered for marker in _GENERATED_MARKERS):
        return "generated"
    if any(marker in lowered for marker in _SAMPLE_MARKERS):
        return "sample"
    return "production"


def classify_endpoint(
    *,
    method: str,
    path: str,
    source_file: str,
    source: str,
    config: PublishabilityConfig | None = None,
) -> PublishabilityDecision:
    """Decide publishability visibility from converging evidence, fail-closed.

    ``source`` is the extraction origin (e.g. "openapi", "annotation").
    """
    config = config or PublishabilityConfig()
    src = (source_file or "").replace("\\", "/")
    lowered_path = (path or "").lower()

    # Explicit human override wins over everything (declared per run).
    if _matches_any(src, config.include_globs) or _matches_any(path, config.include_globs):
        return PublishabilityDecision("public", "", [f"include_glob:{src or path}"])

    # Declared exclusions.
    if _matches_any(src, config.exclude_globs) or _matches_any(path, config.exclude_globs):
        return PublishabilityDecision("test", "excluded_by_config", [f"exclude_glob:{src or path}"])

    # Deployment truth: presence in an OpenAPI spec is authoritative "public" and
    # overrides source-code provenance heuristics.
    if config.trust_openapi and source == "openapi":
        return PublishabilityDecision("public", "", ["deployment_truth:openapi"])

    provenance = classify_provenance(src)
    if provenance == "test":
        return PublishabilityDecision("test", "test_provenance", [f"source:{src}"])
    if provenance == "generated" and config.exclude_generated:
        return PublishabilityDecision("test", "generated_provenance", [f"source:{src}"])
    if provenance == "sample" and config.exclude_samples:
        return PublishabilityDecision("test", "sample_provenance", [f"source:{src}"])

    # Infrastructure / tooling routes (doc viewers, spec, health) are not API.
    if _is_infra_path(path):
        return PublishabilityDecision("internal", "infrastructure_route", [f"path:{path}"])

    # Path markers for internal/admin surfaces.
    if any(marker in lowered_path for marker in _INTERNAL_PATH_MARKERS):
        return PublishabilityDecision("internal", "internal_path", [f"path:{path}"])

    return PublishabilityDecision("public", "", [])


def resolve_publish_status(visibility: str, contract_complete: bool) -> str:
    """Fail-closed publish status: non-public never publishes."""
    if visibility != "public":
        return "internal_only"
    return "ready" if contract_complete else "partial"
