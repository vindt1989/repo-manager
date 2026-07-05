# Security

Repo Manager is intended to analyze local repositories as files.

- Do not commit `.env` files, vault output, raw prompts, raw provider responses, or API keys.
- Keep `REPO_MANAGER_VAULT_DIR` outside the project checkout.
- The UI binds to `127.0.0.1`; do not expose it with `0.0.0.0`.
- The analyzed repository is not executed by Repo Manager.
- OpenRouter is the intended production LLM egress.

Before publishing a copy or release, run:

```bash
repo-manager prepublish-check .
```

