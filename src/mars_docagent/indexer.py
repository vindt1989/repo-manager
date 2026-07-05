from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from mars_docagent.models import IndexedFile

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "target",
    "build",
    "dist",
    "__pycache__",
    ".pytest_cache",
    "graphify-out",
}

IGNORED_FILES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    ".env.test",
}

LANGUAGE_BY_SUFFIX = {
    ".java": "java",
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".kt": "kotlin",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".xml": "xml",
    ".md": "markdown",
    ".toml": "toml",
    ".properties": "properties",
}

MANIFEST_NAMES = {
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "go.mod",
    "openapi.json",
    "swagger.json",
    "openapi.yaml",
    "openapi.yml",
    "swagger.yaml",
    "swagger.yml",
}


def index_repository(repo_path: Path, output_dir: Path) -> list[IndexedFile]:
    repo = repo_path.resolve()
    if not repo.exists() or not repo.is_dir():
        raise ValueError(f"Repository path does not exist or is not a directory: {repo}")

    manifest_by_module = _discover_manifests(repo)
    files: list[IndexedFile] = []
    for path in sorted(repo.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(repo)
        if _is_ignored(relative):
            continue
        size = path.stat().st_size
        language = LANGUAGE_BY_SUFFIX.get(path.suffix.lower(), "unknown")
        kind = "manifest" if path.name in MANIFEST_NAMES else "source" if language in {"java", "python", "javascript", "typescript", "go", "kotlin"} else "asset"
        module = _module_for(relative)
        files.append(
            IndexedFile(
                path=relative.as_posix(),
                size_bytes=size,
                sha256=_sha256(path),
                language=language,
                kind=kind,
                module=module,
                manifest=_manifest_for(relative, manifest_by_module),
                warnings=[],
            )
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "repo_index.json").write_text(
        json.dumps({"files": [item.to_dict() for item in files], "summary": _summary(files)}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    (output_dir / "module_summary.json").write_text(json.dumps(_module_summary(files), indent=2, ensure_ascii=True), encoding="utf-8")
    (output_dir / "file_manifest.json").write_text(json.dumps({"files": [item.to_dict() for item in files]}, indent=2, ensure_ascii=True), encoding="utf-8")
    _write_sqlite(output_dir / "repo_index.sqlite", files)
    return files


def _is_ignored(relative: Path) -> bool:
    if relative.name in IGNORED_FILES:
        return True
    return any(part in IGNORED_DIRS for part in relative.parts)


def _sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _module_for(relative: Path) -> str:
    parts = relative.parts
    if len(parts) <= 1:
        return "root"
    if parts[0] in {"src", "app", "lib", "tests", "test"}:
        return "root"
    return parts[0]


def _discover_manifests(repo: Path) -> dict[str, str]:
    manifests: dict[str, str] = {}
    for path in sorted(repo.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(repo)
        if _is_ignored(relative) or path.name not in MANIFEST_NAMES:
            continue
        manifests[_module_for(relative)] = relative.as_posix()
    return manifests


def _manifest_for(relative: Path, manifest_by_module: dict[str, str]) -> str | None:
    return manifest_by_module.get(_module_for(relative)) or manifest_by_module.get("root")


def _summary(files: list[IndexedFile]) -> dict[str, object]:
    languages: dict[str, int] = {}
    kinds: dict[str, int] = {}
    modules: dict[str, int] = {}
    manifests: list[str] = []
    total_bytes = 0
    for item in files:
        languages[item.language] = languages.get(item.language, 0) + 1
        kinds[item.kind] = kinds.get(item.kind, 0) + 1
        modules[item.module] = modules.get(item.module, 0) + 1
        total_bytes += item.size_bytes
        if item.kind == "manifest":
            manifests.append(item.path)
    return {
        "total_files": len(files),
        "total_bytes": total_bytes,
        "languages": dict(sorted(languages.items())),
        "kinds": dict(sorted(kinds.items())),
        "modules": dict(sorted(modules.items())),
        "manifests": sorted(manifests),
    }


def _module_summary(files: list[IndexedFile]) -> dict[str, object]:
    modules: dict[str, dict[str, object]] = {}
    for item in files:
        entry = modules.setdefault(item.module, {"files": 0, "bytes": 0, "languages": {}, "manifests": []})
        entry["files"] = int(entry["files"]) + 1
        entry["bytes"] = int(entry["bytes"]) + item.size_bytes
        languages = entry["languages"]
        assert isinstance(languages, dict)
        languages[item.language] = int(languages.get(item.language, 0)) + 1
        manifests = entry["manifests"]
        assert isinstance(manifests, list)
        if item.kind == "manifest" and item.path not in manifests:
            manifests.append(item.path)
    for entry in modules.values():
        entry["languages"] = dict(sorted(dict(entry["languages"]).items()))
        entry["manifests"] = sorted(entry["manifests"])
    return {"modules": dict(sorted(modules.items()))}


def _write_sqlite(path: Path, files: list[IndexedFile]) -> None:
    if path.exists():
        path.unlink()
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            create table files (
                path text primary key,
                size_bytes integer not null,
                sha256 text not null,
                language text not null,
                kind text not null
                ,
                module text not null,
                manifest text
            )
            """
        )
        conn.executemany(
            "insert into files(path, size_bytes, sha256, language, kind, module, manifest) values (?, ?, ?, ?, ?, ?, ?)",
            [(item.path, item.size_bytes, item.sha256, item.language, item.kind, item.module, item.manifest) for item in files],
        )
        conn.commit()
