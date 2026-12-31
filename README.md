# AgenticEnv

A self-hosted research knowledge base and tool platform for C++ quantitative development, served to
coding agents over [MCP](https://modelcontextprotocol.io). It ingests papers (arXiv harvests,
regulation corpora) into PostgreSQL with hybrid search (pgvector + full-text) and local embedding
and reranking models, and exposes them alongside C++ build, code-navigation and numerical
verification tools. No code or prompt leaves the machine for inference.

**[How it works: interactive map](https://hadrient.github.io/atlas-pages/AgenticEnv/)**

AgenticEnv is the workshop, not the product: its target is
[`quant-modeling`](https://github.com/HadrienT/quant-modeling), a C++ derivatives pricing library.

> The autonomous agent this repository started with (OpenHands in a Docker sandbox, and the
> WebSocket bridge for the [`agenticenv-chat`](https://github.com/HadrienT/agenticenv-chat) VS Code
> extension) moved to [`agenticenv-agent`](https://github.com/HadrienT/agenticenv-agent) on
> 2026-12-07, with its history.

## Design principles

- **The LLM is not a source of numerical truth.** Financial calculations are performed by
  deterministic C++ code. The model writes code and calls tools; it does not compute results.
- **Knowledge is retrieved, not memorized.** The agent finds, tests and verifies, with cited sources.
- **The agent loop is not reimplemented.** Any MCP client is the harness; this repository provides
  the knowledge, the tools and the infrastructure around it.

## Architecture

```mermaid
flowchart LR
    agent["MCP client<br/>(Claude Code, ...)"] -->|"MCP: stdio or HTTP"| mcp["MCP servers<br/>kb.* mem.* cpp.* code.* qm.*"]
    mcp --> pg[("PostgreSQL<br/>pgvector + FTS")]
    mcp --> embed["embedding + reranking<br/>model servers"]
    harvest["kbase harvest / ingest"] --> pg
    harvest --> embed
```

**Model serving.** `llama-server` serves a single GGUF model at a time through an OpenAI-compatible
API, fully in VRAM, and refuses to start without a CUDA device. Models are declared in a registry
([`configs/models.yaml`](configs/models.yaml)) and selected by profile:

| Profile | Model | Used by |
|---|---|---|
| `code` | Qwen3-Coder 30B-A3B (Q4_K_M) | quant-modeling assistant, agenticenv-agent |
| `translate` | PLaMo 2 Translate (Q8_0) | live-subs |

**Network exposure.** `llama-server`, PostgreSQL and the MCP servers bind to `127.0.0.1` only.

## Repository layout

| Path | Contents |
|---|---|
| `packages/corelib` | Shared kernel: configuration, logging, errors, database access, units |
| `packages/cppdev` | C++ build, test, sanitizer and coverage tooling with condensed diagnostics (`cpp.*`) |
| `packages/codeintel` | clangd-backed code navigation for large repositories (`code.*`) |
| `packages/kbase` | Document ingestion and hybrid retrieval with provenance (`kb.*`) |
| `packages/agentmem` | Episodic and procedural agent memory (`mem.*`) |
| `packages/qmharness` | Numerical non-regression through `quant-modeling`'s pybind11 bindings (`qm.*`) |
| `packages/*-mcp` | Thin MCP servers exposing the five packages above |
| `agents/procedures/` | Reusable procedures served by agentmem (`mem.list_procedures`) |
| `benchmarks/golden/` | Reference cases for numerical non-regression |
| `configs/`, `migrations/`, `infra/` | Configuration, SQL schema, Docker, systemd and host scripts |
| `blueprint/` | Architecture and work package specifications (in French) |

Dependencies between packages are enforced by import-linter contracts in
[`pyproject.toml`](pyproject.toml).

## Getting started

The environment was built for a specific host: Debian 13 with two 16 GiB Tesla V100 GPUs,
the proprietary NVIDIA driver and CUDA 12.x. Paths and model sizing assume this setup.

**Requirements:** Python 3.12+, [uv](https://github.com/astral-sh/uv),
[just](https://github.com/casey/just), Docker, and a CUDA build of llama.cpp.

```bash
cp .env.example .env    # then set real credentials
just setup              # install the uv workspace
just db-up              # start PostgreSQL
just migrate            # apply SQL migrations
```

GGUF models, systemd units and host directories require a one-time setup described in the
[runbook](docs/runbook.md). Once it is complete:

```bash
just llm-use code       # select the model profile
just install-services   # MCP servers, embedding models, backups (user units)
just healthcheck        # verify the stack
```

## Development

| Command | Purpose |
|---|---|
| `just lint` | ruff, `mypy --strict` for each package, import-linter |
| `just test` | Unit and contract tests |
| `just test-integration` | Adds the tests that require PostgreSQL |

Run `just --list` for all recipes. CI runs the lint and the tests that do not need the end-to-end
stack on every change.

## Current limitations

- **Model servers required:** `configs/kbase.yaml` and `configs/agentmem.yaml` embed with bge-m3 and
  rerank with bge-reranker-v2-m3 on local `llama-server`s (`agenticenv-embed@embed`,
  `agenticenv-embed@rerank`). There is no offline mode; only the test suite uses a hashing
  embedder, which no configuration can select.

## Documentation

- [Runbook](docs/runbook.md): host setup, operations, troubleshooting
- [Blueprint](blueprint/README.md): architecture, interfaces and specifications (in French)

## License

The author's own code is under the [MIT licence](LICENSE). The licence covers that code only, and the author
claims no right over anything else found here:

- **Models** served by this platform keep their own licences.
- **Market data**, and the figures computed from them, are not under the MIT licence. The data belong to their
  providers or owners, whose terms apply.
- **Papers, books and regulatory texts** cited, quoted or indexed belong to their authors and publishers.
- **Names and trademarks** belong to their owners.
- **Third-party software** keeps its own licence.
