# Installing Repo Manager

## Requirements

- Python 3.11 or newer
- Java 21
- Git
- OpenRouter API key for LLM-backed writing

## Development Install

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e ".[dev]"
```

Build the Java semantic frontend:

```bash
cd semantic-frontends/java
./gradlew installDist
cd ../..
export REPO_MANAGER_JAVA_SEMANTIC="$PWD/semantic-frontends/java/build/install/repo-manager-java-semantic/bin/repo-manager-java-semantic"
```

Configure local environment:

```bash
cp .env.example .env
```

Set `OPENROUTER_API_KEY` or `REPO_MANAGER_OPENROUTER_API_KEY` before running LLM-backed commands.

## User Install From Checkout

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
python -m pip install .
```

The Python package installs `repo-manager` and `repo-manager-ui`. The Java frontend
still needs to be built from the checkout unless `repo-manager-java-semantic` is
already available on `PATH`.

## Smoke Tests

```bash
repo-manager --help
repo-manager run tests/fixtures/java-api \
  --vault-dir /tmp/repo-manager-vault \
  --graph-provider internal \
  --semantic \
  --no-llm
```

Start the UI:

```bash
repo-manager-ui
```

Open `http://127.0.0.1:8010`.

## Docker Compose Install

Docker Compose is the simplest path for users who do not want to manage Python
and Java locally:

```bash
git clone <repo-url>
cd repo-manager
cp .env.example .env
docker compose up --build
```

The UI is published on `127.0.0.1:8010`. To make a target repository visible to
the container:

```bash
REPO_MANAGER_TARGET_ROOT=/path/to/repository docker compose up --build
```

Inside the UI, use `/workspace/target` as the repository path.
