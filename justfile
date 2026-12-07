# Task runner for AgenticEnv. Run `just --list` for the full list.

set dotenv-load := true

# Read-only hardware/OS inventory.
preflight:
    bash infra/scripts/preflight.sh

# Dump GPU topology into /opt/llm/gpu-topology.txt.
gpu-report:
    bash infra/scripts/gpu-report.sh

# (sudo needed to install; the script prints the command.)
# Render /etc/llm/profiles/<profile>.env from models.yaml (all profiles by default).
render-llama-env *profiles:
    bash infra/scripts/render-llama-env.sh {{profiles}}

# One model loaded at a time; ~10-30 s of llama-server downtime for every client.
# Switch the served LLM to a profile: code / translate (#16).
llm-use profile:
    bash infra/scripts/llm-profile.sh use {{profile}}

# Which profile llama-server is on, and what /v1/models reports.
llm-profile:
    bash infra/scripts/llm-profile.sh status

# Aggregated health check, JSON on stdout, exit 0/1.
healthcheck:
    bash infra/scripts/healthcheck.sh

# Benchmark ctx_size values (8K/16K/32K/64K by default).
bench-context:
    bash infra/scripts/bench-context.sh

# Start the PostgreSQL container (pgvector + FTS).
db-up:
    docker compose -f infra/docker/compose.yaml up -d postgres

db-down:
    docker compose -f infra/docker/compose.yaml down

db-logs:
    docker compose -f infra/docker/compose.yaml logs -f postgres

# Install the uv workspace (all packages + dev tooling).
setup:
    uv sync --all-packages

# Apply pending SQL migrations (migrations/*.sql) via corelib.db.
migrate:
    uv run python -c "from corelib.db import apply_migrations; print(apply_migrations())"

# ruff (lint + format check), mypy --strict, import-linter.
lint:
    uv run ruff check packages
    uv run ruff format --check packages
    uv run mypy -p corelib
    uv run mypy -p cppdev
    uv run mypy -p cppdev_mcp
    uv run mypy -p codeintel
    uv run mypy -p codeintel_mcp
    uv run mypy -p kbase
    uv run mypy -p kbase_mcp
    uv run mypy -p agentmem
    uv run mypy -p agentmem_mcp
    uv run mypy -p qmharness
    uv run mypy -p qmharness_mcp
    uv run lint-imports

# Unit + contract tests only (no PostgreSQL required).
test:
    uv run pytest packages -m "not integration and not e2e" -q

# Full test suite, including integration tests (requires `just db-up`). Runs on
# a throwaway agenticenv_test database, rebuilt each time (see conftest.py).
test-integration:
    uv run pytest packages -m "not e2e" -q

# Dump the real database to ~/backups/agenticenv.
backup:
    bash infra/scripts/backup-postgres.sh

# One-time: the host services the agents call (MCP servers over HTTP, embedding
# and reranking models, nightly backup), the C++ tools, and the model-profile
# switch. Asks for sudo once (agx-llm-use).
install-services:
    bash infra/scripts/install-host-services.sh
