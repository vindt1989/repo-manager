#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3.11}"

"$PYTHON_BIN" -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -e ".[dev]"

(
  cd semantic-frontends/java
  ./gradlew installDist
)

JAVA_BIN="$ROOT/semantic-frontends/java/build/install/repo-manager-java-semantic/bin/repo-manager-java-semantic"

printf '\\nRepo Manager bootstrap complete.\\n'
printf 'Run this in your shell before semantic scans:\\n'
printf 'export REPO_MANAGER_JAVA_SEMANTIC=%q\\n' "$JAVA_BIN"

