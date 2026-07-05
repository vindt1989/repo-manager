from __future__ import annotations

from mars_docagent.publishability import (
    PublishabilityConfig,
    classify_endpoint,
    classify_provenance,
    resolve_publish_status,
)


class TestProvenance:
    def test_maven_test_root_is_test(self) -> None:
        assert classify_provenance("src/test/java/com/x/FooTest.java") == "test"

    def test_test_filename_outside_test_root_is_test(self) -> None:
        # Bad practice: a test fixture controller placed in main still detected.
        assert classify_provenance("src/main/java/com/x/GlobalExceptionHandlerTest.java") == "test"

    def test_python_and_ts_test_conventions(self) -> None:
        assert classify_provenance("app/tests/test_views.py") == "test"
        assert classify_provenance("src/routes/users.spec.ts") == "test"

    def test_generated_is_generated(self) -> None:
        assert classify_provenance("build/generated/api/Client.java") == "generated"

    def test_legit_example_package_is_production(self) -> None:
        # A package literally named `example` must not be mistaken for a sample.
        assert classify_provenance("src/main/java/example/SecurityEndpoints.java") == "production"

    def test_real_controller_is_production(self) -> None:
        assert classify_provenance("src/main/java/com/x/PaymentController.java") == "production"


class TestClassifyEndpoint:
    def test_test_controller_is_excluded(self) -> None:
        d = classify_endpoint(
            method="GET",
            path="/test/depasse-error-apay-code",
            source_file="src/test/java/com/x/GlobalExceptionHandlerTest.java",
            source="annotation",
        )
        assert not d.is_public
        assert d.reason == "test_provenance"
        assert d.evidence

    def test_real_endpoint_is_public(self) -> None:
        d = classify_endpoint(
            method="POST",
            path="/v1/payments/qr-previews",
            source_file="src/main/java/com/x/PreviewQRController.java",
            source="annotation",
        )
        assert d.is_public
        assert d.reason == ""

    def test_infrastructure_doc_routes_excluded(self) -> None:
        for path in ("/docs", "/scalar", "/swagger-ui/index.html", "/v3/api-docs", "/actuator/health"):
            d = classify_endpoint(
                method="GET",
                path=path,
                source_file="src/main/java/com/x/DocsConfig.java",
                source="annotation",
            )
            assert not d.is_public, path
            assert d.reason == "infrastructure_route"

    def test_real_path_not_mistaken_for_infra(self) -> None:
        # A real endpoint that merely contains "docs" as a sub-resource stays public.
        d = classify_endpoint(
            method="GET",
            path="/v1/documents/{id}",
            source_file="src/main/java/com/x/DocumentController.java",
            source="annotation",
        )
        assert d.is_public

    def test_internal_path_marker(self) -> None:
        d = classify_endpoint(
            method="DELETE",
            path="/api/admin/accounts/{id}",
            source_file="src/main/java/com/x/AdminController.java",
            source="annotation",
        )
        assert d.visibility == "internal"
        assert d.reason == "internal_path"

    def test_openapi_presence_is_authoritative_public(self) -> None:
        # Deployment truth (in the published spec) overrides a test-looking path.
        d = classify_endpoint(
            method="GET",
            path="/test/thing",
            source_file="openapi.yaml",
            source="openapi",
        )
        assert d.is_public
        assert "deployment_truth:openapi" in d.evidence


class TestConfigEscapeHatch:
    def test_include_glob_overrides_exclusion(self) -> None:
        cfg = PublishabilityConfig(include_globs=("src/test/**",))
        d = classify_endpoint(
            method="GET",
            path="/test/x",
            source_file="src/test/java/com/x/FooTest.java",
            source="annotation",
            config=cfg,
        )
        assert d.is_public

    def test_exclude_glob_forces_exclusion(self) -> None:
        cfg = PublishabilityConfig(exclude_globs=("*/legacy/*",))
        d = classify_endpoint(
            method="GET",
            path="/v1/legacy/thing",
            source_file="src/main/java/com/x/legacy/LegacyController.java",
            source="annotation",
            config=cfg,
        )
        assert not d.is_public
        assert d.reason == "excluded_by_config"


class TestPublishStatus:
    def test_non_public_is_internal_only(self) -> None:
        assert resolve_publish_status("test", contract_complete=True) == "internal_only"
        assert resolve_publish_status("internal", contract_complete=True) == "internal_only"

    def test_public_follows_completeness(self) -> None:
        assert resolve_publish_status("public", contract_complete=True) == "ready"
        assert resolve_publish_status("public", contract_complete=False) == "partial"
