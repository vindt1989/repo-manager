# Repo Manager Architecture

Repo Manager has three main layers:

- Python orchestration and deterministic extractors under `src/mars_docagent`.
- A Java 21 semantic frontend under `semantic-frontends/java`.
- A local Flask UI served by `repo-manager-ui`.

The Python package name remains `mars_docagent` in 1.0 to avoid a broad internal
import migration. The public product, command names, docs, environment variables,
and generated UI identify the application as Repo Manager.

The semantic path is:

1. Index the target repository as files.
2. Run the Java semantic frontend to emit JSONL semantic IR.
3. Ingest that IR into SQLite.
4. Build endpoint, request, response, security, and error contracts.
5. Build context packs from deterministic evidence.
6. Use LLM calls only for prose generation and review.
7. Assemble validated public documentation and internal evidence.

The target repository is not modified and its code is not executed.

