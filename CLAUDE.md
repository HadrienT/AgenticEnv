# AgenticEnv — notes for Claude Code

**Local** knowledge base and MCP tool platform: the RAG pipeline (`kbase`, harvest / ingest), the
MCP servers (`*-mcp`), `agentmem`, `qmharness`, `corelib`, plus `llama-server` and PostgreSQL.

**The autonomous agent moved out** on 2026-12-07:
[`agenticenv-agent`](https://github.com/HadrienT/agenticenv-agent) holds `openhands_adapter`,
`openhands-bridge`, the sandbox image and the agent benchmarks, and depends on this repository's
`corelib` and `agentmem` (git dependencies pinned to a commit), MCP servers, database schema and
`llama-server`. Its twin, [`agenticenv-chat`](https://github.com/HadrienT/agenticenv-chat), is the
VS Code extension that talks to its bridge. Changing `corelib`'s or `agentmem`'s public API, the
MCP configs (`configs/mcp/`), `configs/models.yaml` or `configs/agentmem.yaml` can affect it: it
carries copies of those three configs (its `configs/README.md`).

## Tracking work: GitHub Issues, no handoff markdown

The project's "JIRA" is the **GitHub Issues of the three repositories**. `gh` is authenticated (account
`HadrienT`).

- **At the start of a session**: `gh issue list --state open` on **this repository**; on
  `HadrienT/agenticenv-agent` and `HadrienT/agenticenv-chat` when the work touches the agent.
  AgenticEnv#9 and agenticenv-chat#3 are the pinned **`📋 Board`** issues.
- **A task or bug concerning another repository** →
  `gh issue create --repo HadrienT/<repo> …`. **Never** a markdown handoff file.
- **Issue handled** → `gh issue close <n> --repo … --comment "done in <sha>"`, and tick the matching
  box in the Board.
- **Labels**: `cross-repo` (coordination), `blocked` (waiting on the other repository),
  `needs-verification` (code done, a manual test remains), `from-bridge` / `from-client`.
- Large pieces of **design** stay in `blueprint/wp/*.md`; the issue points to them, it does not
  replace them.

## Commands

| | |
|---|---|
| `just lint` | ruff + `mypy --strict` per package + import-linter: **green before any commit** |
| `just test` | pytest (excluding `integration` / `e2e`) |
| `just test-integration` | with Postgres, on an `agenticenv_test` database rebuilt at each run (`conftest.py`) |
| `uv run kbase eval --label <x>` | retrieval measurement on `benchmarks/retrieval/queries.yaml` |
| `uv run kbase harvest --profile configs/harvest/<p>.yaml` | arXiv papers → Markdown + `documents/manifest-arxiv.yaml`, then `kbase ingest` on it (WP18) |
| `uv run kbase delete --doc-key <k>` | removes a document and everything derived from it; re-ingesting a document replaces its previous version (WP19) |
| `uv run kbase usage --project ~/quant-modeling` | what agents searched in the kbase, whether they found it (best rerank score), web searches after it, arXiv papers cited but missing; without `--project`: the server's log (`obs.tool_invocations`) |
| `uv run qm run --root ~/quant-modeling` | numerical harness on quant-modeling's current module: literature references (`benchmarks/golden/`, `source` per case), invariants; `--mode full` adds convergence and statistics. `qm hook-stop` is the Stop hook quant-modeling's `.claude/settings.local.json` calls (WP09 §4) |

## Miscellaneous

- **Language: English by default.** Everything you produce is in English: code, identifiers, comments, commit messages, PRs, issues, documentation and interface text. The only exception is the conversation: reply in the language the maintainer writes in, so in French when they write in French. `blueprint/` is historically in French: new content there is in English too.
- **Fragile Docker networking on the dev host**: a veth teardown on the default `docker0` bridge has
  already frozen the host and cut the whole LAN. Never a bulk `docker rm -f`; act one container at a
  time, explaining the blast radius. See issue #8.
- **The services in use run from this checkout** (`agenticenv-mcp@`, `agenticenv-embed@`,
  `agenticenv-backup`): leave `~/AgenticEnv` on `main`, otherwise a restart loads unshipped code.
- Commits: go through a branch, not directly on `main`. End commit messages with
  `Co-Authored-By: Claude <noreply@anthropic.com>`.
