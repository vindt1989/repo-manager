# Repo Manager

Repo Manager tackles one of the most expensive pain points in software teams:
keeping technical documentation accurate for both external integrators and
internal engineers. It analyzes local repositories without executing the target
code, builds evidence-first contract artifacts, and uses an LLM only after
traceable evidence is available.

Author: @vindt1989  
Version: 1.0.0

## Quick Start

With Docker Compose:

```bash
git clone <repo-url>
cd repo-manager
cp .env.example .env
docker compose up --build
```

Open [http://127.0.0.1:8010](http://127.0.0.1:8010).

For local development:

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e ".[dev]"

cd semantic-frontends/java
./gradlew installDist
cd ../..

export REPO_MANAGER_JAVA_SEMANTIC="$PWD/semantic-frontends/java/build/install/repo-manager-java-semantic/bin/repo-manager-java-semantic"
cp .env.example .env
```

Run a deterministic semantic pass without LLM calls:

```bash
repo-manager run tests/fixtures/java-api \
  --vault-dir /tmp/repo-manager-vault \
  --graph-provider internal \
  --semantic \
  --no-llm
```

Run the local UI:

```bash
repo-manager-ui
```

Open [http://127.0.0.1:8010](http://127.0.0.1:8010).

## Docker Compose

`docker-compose.yml` builds an image with Python, Java 21, Repo Manager, and the
Java semantic frontend. The service publishes the UI only on `127.0.0.1:8010`.

To analyze a repository from inside the container, point `REPO_MANAGER_TARGET_ROOT`
at the host path before starting Compose:

```bash
REPO_MANAGER_TARGET_ROOT=/path/to/repository docker compose up --build
```

That path is mounted read-only at `/workspace/target` in the container.

## Commands

```bash
repo-manager analyze <repo> --vault-dir <dir>
repo-manager run <repo> --vault-dir <dir> --graph-provider internal --semantic
repo-manager write-slices <run-dir> --slice-id <slice-id>
repo-manager prepublish-check .
repo-manager-ui
```

## Configuration

Repo Manager reads `.env` files from the current directory or an ancestor.
New deployments should use the `REPO_MANAGER_*` variables in `.env.example`.
Legacy `MARS_*` variables remain supported as a temporary compatibility fallback.

Required for LLM writing:

- `OPENROUTER_API_KEY` or `REPO_MANAGER_OPENROUTER_API_KEY`
- `REPO_MANAGER_WRITER_MODEL`
- `REPO_MANAGER_REVIEWER_MODEL`
- `REPO_MANAGER_ESCALATION_MODEL`

Required for semantic Java extraction:

- Java 21
- `REPO_MANAGER_JAVA_SEMANTIC`, unless `repo-manager-java-semantic` is already on `PATH`

## Install

See [INSTALL.md](INSTALL.md) for clean-machine setup, packaging smoke tests, and
Java frontend build instructions.

## Documentation

See [docs/SELF_ANALYSIS.md](docs/SELF_ANALYSIS.md) for a self-analysis generated
by running Repo Manager against this repository.

## Safety

- The analyzed repository is read as files and is not modified.
- Code from the analyzed repository is not executed.
- `.env` files and vault outputs must stay out of git.
- The UI binds to `127.0.0.1` and must not be exposed to a LAN.
- OpenRouter is the intended LLM provider for production use.
