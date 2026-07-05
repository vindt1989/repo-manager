"""Regression: a Spring @RestController that implements an interface must not
produce a phantom duplicate endpoint from the interface declaration.

The payments-api repo has `interface GetStatusPaymentQRApi { @GetMapping("/{id}") }`
(no class-level @RequestMapping) implemented by
`@RequestMapping("/v1/payments") class GetStatusPaymentQRController`. The interface,
processed as its own owner, resolved to the truncated path "/{id}" — a phantom
endpoint that the LLM then rationalized in prose as an "alternative path". Only the
concrete controller serves HTTP, and it owns the base prefix.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mars_docagent.frameworks import SpringFrameworkAdapter
from mars_docagent.semantic_frontend import SemanticFrontendConfig, run_java_semantic_frontend

PROJECT_ROOT = Path(__file__).parents[2]
JAVA_EXECUTABLE = (
    PROJECT_ROOT
    / "semantic-frontends"
    / "java"
    / "build"
    / "install"
    / "repo-manager-java-semantic"
    / "bin"
    / "repo-manager-java-semantic"
)

SOURCE = """
package example;

@interface RequestMapping { String[] value() default {}; String[] path() default {}; }
@interface GetMapping { String[] value() default {}; String[] path() default {}; }

interface StatusApi {
    @GetMapping("/{id}")
    String status(long id);
}

@RequestMapping("/v1/payments")
class StatusController implements StatusApi {
    @Override
    public String status(long id) {
        return "ok";
    }
}
"""


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    src_dir = tmp_path_factory.mktemp("iface-src")
    pkg = src_dir / "src" / "main" / "java" / "example"
    pkg.mkdir(parents=True)
    (pkg / "Endpoints.java").write_text(SOURCE, encoding="utf-8")
    output = tmp_path_factory.mktemp("iface-semantic")
    result = run_java_semantic_frontend(
        src_dir,
        output,
        config=SemanticFrontendConfig(executable=JAVA_EXECUTABLE, timeout_seconds=60),
    )
    return result.database_path


def test_interface_does_not_emit_phantom_truncated_endpoint(store: Path) -> None:
    endpoints = SpringFrameworkAdapter().extract_endpoints(store)
    routes = {(e.method, e.absolute_path) for e in endpoints}

    # The real endpoint, with the controller's base prefix, is present exactly once.
    assert ("GET", "/v1/payments/{id}") in routes
    # The truncated interface-only path must not leak.
    assert ("GET", "/{id}") not in routes
    status_routes = [r for r in routes if r[0] == "GET" and r[1].endswith("/{id}")]
    assert status_routes == [("GET", "/v1/payments/{id}")]
