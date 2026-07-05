from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

BLOCKED_DIRS = {
    ".venv",
    "vault",
    "graphify-out",
    "dist",
    "build",
}

GENERATED_DIRS = {
    "__pycache__",
    ".pytest_cache",
}

BLOCKED_FILE_NAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    ".env.test",
}

SECRET_PATTERNS = [
    re.compile(r"sk-or-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)\b(api[_-]?key|client_secret|refresh_token|password|secret|token)\s*=\s*['\"][^'\"\s]{16,}['\"]"),
]

LOCAL_PATH_PATTERNS = [
    re.compile(r"/" r"Users/[A-Za-z0-9_.-]+/"),
    re.compile(r"/" r"home/[A-Za-z0-9_.-]+/"),
    re.compile("Temporary" "Items"),
    re.compile("Down" "loads"),
    re.compile("test" "-repos"),
]

TEXT_SUFFIXES = {
    ".cfg",
    ".css",
    ".env",
    ".example",
    ".html",
    ".java",
    ".js",
    ".json",
    ".md",
    ".py",
    ".toml",
    ".txt",
    ".yaml",
    ".yml",
}


@dataclass(frozen=True)
class PrepublishFinding:
    severity: str
    rule: str
    path: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def scan_for_publication(root: Path) -> dict[str, Any]:
    repo = root.resolve()
    findings: list[PrepublishFinding] = []
    scanned_files = 0
    for path in sorted(repo.rglob("*")):
        relative = path.relative_to(repo).as_posix()
        if _is_inside_git(relative):
            continue
        if path.is_dir():
            if path.name in BLOCKED_DIRS:
                findings.append(PrepublishFinding("error", "blocked_directory", relative, f"Directory must not be published: {path.name}"))
            elif path.name in GENERATED_DIRS or path.name.endswith(".egg-info"):
                findings.append(PrepublishFinding("warning", "generated_directory", relative, f"Generated directory should not be committed: {path.name}"))
            continue
        if path.name in BLOCKED_FILE_NAMES:
            findings.append(PrepublishFinding("error", "blocked_file", relative, f"File must not be published: {path.name}"))
        if not _should_scan_text(path):
            continue
        scanned_files += 1
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        findings.extend(_scan_content(relative, content))
    errors = [finding for finding in findings if finding.severity == "error"]
    warnings = [finding for finding in findings if finding.severity == "warning"]
    return {
        "ok": not errors,
        "root": str(repo),
        "scanned_files": scanned_files,
        "errors": len(errors),
        "warnings": len(warnings),
        "findings": [finding.to_dict() for finding in findings],
    }


def write_prepublication_report(root: Path, output_path: Path) -> dict[str, Any]:
    report = scan_for_publication(root)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")
    return report


def _scan_content(relative: str, content: str) -> list[PrepublishFinding]:
    findings: list[PrepublishFinding] = []
    for pattern in SECRET_PATTERNS:
        if pattern.search(content):
            findings.append(PrepublishFinding("error", "secret_pattern", relative, "Potential credential or token pattern found"))
            break
    for pattern in LOCAL_PATH_PATTERNS:
        if pattern.search(content):
            findings.append(PrepublishFinding("warning", "local_path_pattern", relative, "Local machine path or temporary artifact reference found"))
            break
    return findings


def _should_scan_text(path: Path) -> bool:
    if path.name in BLOCKED_FILE_NAMES:
        return True
    if path.suffix in TEXT_SUFFIXES:
        return True
    return path.name in {".env.example", ".gitignore", "LICENSE", "README"}


def _is_inside_git(relative: str) -> bool:
    return relative == ".git" or relative.startswith(".git/")
