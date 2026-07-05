from __future__ import annotations

from pathlib import Path

from mars_docagent.prepublish import scan_for_publication, write_prepublication_report


def test_prepublish_scan_accepts_clean_project(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Clean\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text('OPENROUTER_API_KEY="replace-me"\n', encoding="utf-8")

    report = scan_for_publication(tmp_path)

    assert report["ok"] is True
    assert report["errors"] == 0


def test_prepublish_scan_blocks_sensitive_artifacts(tmp_path: Path) -> None:
    fake_key = "sk-" + "or-v1-1234567890abcdef1234567890abcdef"
    (tmp_path / ".env").write_text(f"OPENROUTER_API_KEY={fake_key}\n", encoding="utf-8")
    (tmp_path / "vault").mkdir()
    (tmp_path / "README.md").write_text("local path /" "Users/example/workspace/demo\n", encoding="utf-8")

    report = scan_for_publication(tmp_path)

    assert report["ok"] is False
    rules = {finding["rule"] for finding in report["findings"]}
    assert "blocked_file" in rules
    assert "blocked_directory" in rules
    assert "secret_pattern" in rules
    assert "local_path_pattern" in rules


def test_prepublish_scan_warns_for_generated_python_cache(tmp_path: Path) -> None:
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "README.md").write_text("# Clean\n", encoding="utf-8")

    report = scan_for_publication(tmp_path)

    assert report["ok"] is True
    assert report["warnings"] == 1
    assert report["findings"][0]["rule"] == "generated_directory"


def test_prepublish_report_can_be_written(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Clean\n", encoding="utf-8")
    output = tmp_path / "report.json"

    report = write_prepublication_report(tmp_path, output)

    assert report["ok"] is True
    assert output.exists()
