from __future__ import annotations

from pathlib import Path

from mars_docagent.env_config import load_env_file


def test_load_env_file_sets_missing_keys(tmp_path: Path, monkeypatch) -> None:
    env = tmp_path / ".env"
    env.write_text('OPENROUTER_API_KEY="replace-me"\nexport MARS_EXPLORER_MODEL=openrouter/deepseek/deepseek-v4-flash\n# comment\n')
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("MARS_EXPLORER_MODEL", raising=False)
    applied = load_env_file(env)
    assert applied["OPENROUTER_API_KEY"] == "replace-me"
    assert applied["MARS_EXPLORER_MODEL"] == "openrouter/deepseek/deepseek-v4-flash"


def test_existing_env_wins_unless_override(tmp_path: Path, monkeypatch) -> None:
    env = tmp_path / ".env"
    env.write_text("OPENROUTER_API_KEY=from-file\n")
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
    load_env_file(env)
    import os

    assert os.environ["OPENROUTER_API_KEY"] == "from-env"
    load_env_file(env, override=True)
    assert os.environ["OPENROUTER_API_KEY"] == "from-file"


def test_missing_file_is_noop(tmp_path: Path) -> None:
    assert load_env_file(tmp_path / "nope.env") == {}
