# Runbook — AgenticEnv infrastructure (WP00)

## Startup order (locked, see blueprint/05-SEQUENCES.md §1)

PostgreSQL → llama-server → MCP servers → OpenHands. Each step is blocking.

```bash
just db-up                          # PostgreSQL (docker compose)
sudo systemctl start llama-server   # llama.cpp server
sudo systemctl start mcp-cppdev mcp-kbase mcp-agentmem mcp-codeintel mcp-qmharness
just healthcheck                    # must exit 0 before starting OpenHands
```

## One-time host setup (requires sudo, run manually)

```bash
# 1. system directories
sudo mkdir -p /opt/llm/{models,logs,scripts} /opt/agents /srv/sandboxes /srv/repos
sudo chown "$USER":"$USER" /opt/llm /opt/llm/models /opt/llm/logs

# 2. deploy scripts read by systemd units (source of truth stays in infra/scripts/)
sudo mkdir -p /opt/llm/scripts
sudo cp infra/scripts/run-llama-server.sh /opt/llm/scripts/run-llama-server.sh
sudo chmod +x /opt/llm/scripts/run-llama-server.sh

# 3. system user for the llama-server service
sudo useradd --system --no-create-home --shell /usr/sbin/nologin llm || true

# 4. render the model profiles + install systemd units
sudo install -d -m 0755 /etc/llm/profiles
infra/scripts/render-llama-env.sh          # writes /tmp/llama-profiles/*.env if not run as root
sudo install -m 0644 /tmp/llama-profiles/*.env /etc/llm/profiles/
sudo ln -sfn profiles/code.env /etc/llm/llama-server.env
sudo cp infra/systemd/llama-server.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now llama-server

# 5. profile switch + sudoers rule (also installs the bridge user unit)
just install-stack
```

## Changing model or context size

```bash
# edit configs/models.yaml: models.<key>.ctx_size, or which model a profile uses
infra/scripts/render-llama-env.sh [profile ...]
sudo install -m 0644 /tmp/llama-profiles/*.env /etc/llm/profiles/
sudo systemctl restart llama-server        # only if the edited profile is the live one
just healthcheck
```

`ctx_size` must already be present in the model's `validated_ctx_sizes` (or the
global list in `configs/models.yaml`); populate it by running
`infra/scripts/bench-context.sh` first.

## Model profiles (issue #16)

One model is loaded at a time. `code` serves the OpenHands agent and the
quant-modeling assistant; `translate` serves live-subs.

```bash
just llm-profile          # current profile + what /v1/models reports
just llm-use translate    # ~10-30 s during which llama-server answers nobody
just llm-use code
```

The OpenHands adapter refuses to start a session when `/v1/models` does not list
the `code` model (`DEPENDENCY_ERROR`, fix: `just llm-use code`).

## llama-server on CPU (issue #15)

`run-llama-server.sh` refuses to start when `llama-server --list-devices` sees no
CUDA device (`no_cpu_offload: true`), and the unit creates `/dev/nvidia-uvm`
before starting. `just healthcheck` reports `no_cpu_offload: critical` when the
llama-server process holds no VRAM.

## OpenHands (WP08)

One-time install:

```bash
uv tool install openhands --python 3.12   # ~/.local/bin/openhands (+ openhands-acp)
export PATH="$HOME/.local/bin:$PATH"      # add to shell profile
export OPENHANDS_SUPPRESS_BANNER=1        # required for scripted/headless use
```

Render LLM + MCP config (idempotent, safe to re-run after changing
`configs/models.yaml` or `configs/mcp/*.yaml`, or after restarting `llama-server`):

```bash
bash infra/scripts/render-openhands-config.sh
openhands mcp list      # confirm all 4 servers (agentmem, codeintel, cppdev, kbase) enabled
```

Run a task (CLI headless — **no Docker sandbox in this mode**, see
`blueprint/wp/WP08-openhands-integration.md` §5 for why, and what mitigates it):

```bash
cd /srv/repos/<project>            # never run from a directory with secrets/credentials
openhands --headless --json -t "..." > /tmp/run.jsonl 2>/tmp/run.err
```

Apply the reusable hooks/skills template to a new target repo before any
autonomous task (blocks `git push`/merge/force/`reset --hard`/`rm -rf` and secret
paths via a `PreToolUse` hook — required since headless mode always auto-approves):

```bash
cp -r agents/openhands-template/.openhands agents/openhands-template/.agents \
      agents/openhands-template/AGENTS.md.template /srv/repos/<project>/
mv /srv/repos/<project>/AGENTS.md.template /srv/repos/<project>/AGENTS.md
# then edit AGENTS.md with real repo content, per agents/openhands-template/README.md
```

## Incidents

| Symptom | Likely cause | Action |
|---|---|---|
| `render-llama-env.sh` fails on sha256 | GGUF not downloaded or corrupted | re-download, recompute `sha256sum`, update `configs/models.yaml` |
| `render-llama-env.sh` fails on ctx_size | value not benchmarked | run `bench-context.sh`, add the value to `validated_ctx_sizes` |
| `healthcheck.sh` reports `no_cpu_offload: critical` | model spilled to CPU/RAM | reduce `ctx_size` or quantization — never enable offload |
| `docker_gpus: error` | NVIDIA Container Toolkit not configured | `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker` |
| `postgres: critical` | container not started | `just db-up`, then `docker compose -f infra/docker/compose.yaml logs postgres` |
| OpenHands MCP server crashes with `corelib.errors.ConfigError` at startup | registered with `uv run --project` instead of `--directory` — `corelib.config.Settings` resolves `.env` relative to CWD | re-run `render-openhands-config.sh` (uses `--directory`) |
| OpenHands MCP client raises `pydantic_core.ValidationError` parsing a JSONRPC message | a server logged to stdout, corrupting the stdio JSON-RPC stream | ensure `corelib.logging` writes to stderr (already the case; check for stray `print()` in any new MCP server code) |

## Absolute prohibitions (see blueprint/00-PRIMER.md §5)

Never install CUDA 13 or NVIDIA open kernel modules on these V100s. Never enable
CPU offload for model weights. Never bind `llama-server`, PostgreSQL, or an MCP
server to `0.0.0.0` without an explicit request. Never mount `/`, `/etc`, `/home`,
or `~/.ssh` into the sandbox.

## Backups (WP16)

`agenticenv-backup.timer` (user unit, installed by `just install-stack`) dumps the
database nightly to `~/backups/agenticenv`, keeps only the latest dump
(`AGX_BACKUP_KEEP`, default 1, to keep more), and prunes `obs` and
`kb.retrieval_logs` older than 90 days. On demand: `just backup`.

Restore into a scratch database, check it, and only then swap:

```bash
docker exec -i -e PGPASSWORD="$AGX_DB_ADMIN_PASSWORD" agenticenv-postgres \
  createdb -U postgres agenticenv_restore
docker exec -i -e PGPASSWORD="$AGX_DB_ADMIN_PASSWORD" agenticenv-postgres \
  pg_restore -U postgres -d agenticenv_restore < ~/backups/agenticenv/<file>.dump
```

One table only: add `-t <table>` to `pg_restore`.

## Tests and the real database

`conftest.py` at the repo root points every test at `agenticenv_test`, dropped and
rebuilt for each run. `AGX_TEST_DB_NAME` must end in `_test`.

## Activation of the WP10-17 work

Nothing below runs by itself. Both repos carry the work on `feat/roadmap-impl`; the
bridge and the extension must move together, since the bridge now requires a token.

```bash
# 1. Merge feat/roadmap-impl on both repos, then in AgenticEnv:
git switch main && git pull && just setup
just backup                         # safety first
just migrate                        # 0006: vector(1024); 0007: each episode names its model
just install-stack                  # sudo once: MCP, models, backups, C++ tools
systemctl --user restart agenticenv-bridge

# 2. The extension, in agenticenv-chat:
npm run package && code --install-extension agenticenv-chat-*.vsix --force
# then Developer: Reload Window

# 3. Code tools in the sandbox (5.9 GB image, configs/openhands.yaml uses it):
just build-agent-image

# 4. Remove what the tests left in the real database:
bash infra/scripts/purge-test-residue.sh           # shows what would go
bash infra/scripts/purge-test-residue.sh --apply
```

Search runs on the model servers `agenticenv-embed@embed` and `agenticenv-embed@rerank`
(bge-m3 and bge-reranker-v2-m3, see WP19). `configs/kbase.yaml` and `configs/agentmem.yaml`
are the production configurations, read by every command and service: no variable to set.
`kbase ingest` and the kbase MCP server refuse a base indexed with another model than
the configuration's. To change the embedding model, edit the configuration, then
re-embed (resumable, the old vectors stay until the end):

```bash
uv run kbase reindex --model <model_name> --replace
uv run agentmem reembed
systemctl --user restart agenticenv-mcp@kbase agenticenv-mcp@agentmem agenticenv-bridge
```

Reattaching to conversations (WP08e, #10) is off. The code is tested against a fake sandbox
only, and it changes how long containers live on `docker0`, so check it on a real one first,
with no other session open:

1. Set `sandbox.persistent_conversations: true` in `configs/openhands.yaml`, restart the bridge.
2. Start a conversation, edit a file, start a second one, then `resume` the first: the agent
   must remember the first exchange.
3. Reload VS Code: the session must come back on the same container (`docker ps`).
4. Restart the bridge, then `resume`: the agent-server must rehydrate the conversation from
   `~/.local/share/agenticenv/sandbox/conversations`. If it does not, WP08e §3 plans a replay of
   the client's transcript instead.
5. Leave it idle for 15 minutes: the container must be gone.

Measure a change to search with `uv run kbase eval --label <name>`, on a copy of the
database (`AGX_DB_NAME=agenticenv_eval`), and the agent with `just bench-agent <label>`.
