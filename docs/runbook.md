# Runbook — AgenticEnv infrastructure (WP00)

## Startup order (locked, see blueprint/05-SEQUENCES.md §1)

PostgreSQL → llama-server → MCP servers → agents. Each step is blocking.

```bash
just db-up                          # PostgreSQL (docker compose)
sudo systemctl start llama-server   # llama.cpp server
sudo systemctl start mcp-cppdev mcp-kbase mcp-agentmem mcp-codeintel mcp-qmharness
just healthcheck                    # must exit 0 before starting an agent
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

# 5. MCP servers, embedding models, backups, C++ tools, profile switch
just install-services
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

One model is loaded at a time. `code` serves the quant-modeling assistant (and
agenticenv-agent); `translate` serves live-subs.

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

## The OpenHands agent

The OpenHands agent, its WebSocket bridge, the sandbox image and the OpenHands CLI setup moved to
[`agenticenv-agent`](https://github.com/HadrienT/agenticenv-agent) on 2026-12-07 (see its
`README.md`). It relies on this repository's database, MCP servers and `llama-server`.

### Memory across sessions: the check with the real models (issue #37)

The tests of `agenticenv-agent` run two sessions through the real bridge and a real database, with
stand-ins for the agent and both model servers. This is the same check with nothing replaced. It
needs `agentmem` pinned there (`[tool.uv.sources]`) to a commit that redacts secrets, and takes two
short agent turns.

```bash
cd ~/AgenticEnv && just migrate && just llm-use code
curl -sf http://127.0.0.1:8000/v1/models >/dev/null && echo llm ok
curl -sf http://127.0.0.1:8310/v1/embeddings -H 'Content-Type: application/json' \
  -d '{"model":"bge-m3","input":["x"]}' >/dev/null && echo embeddings ok
systemctl is-active llama-bridge.socket      # how the sandbox reaches llama-server
cd ~/agenticenv-agent && git pull --ff-only && uv sync --all-packages --frozen
just install-stack                    # the unit's stop timeout changed: it lets an episode finish
systemctl --user restart agenticenv-bridge

mkdir -p ~/memory-check && cd ~/memory-check && git init -q . \
  && echo '# pricers' > README.md && git add README.md && git commit -qm init

cat > /tmp/session.py <<'PY'
"""One bridge session, one message: prints what was added to the prompt, and the answer."""
import asyncio, json, os, pathlib, sys
from websockets.asyncio.client import connect

async def main(text):
    state = os.environ.get("XDG_STATE_HOME") or pathlib.Path.home() / ".local/state"
    token = (pathlib.Path(state) / "agenticenv/bridge.token").read_text()
    headers = {"Authorization": f"Bearer {token}"}
    async with connect("ws://127.0.0.1:8300", additional_headers=headers, max_size=None) as ws:
        project = str(pathlib.Path.home() / "memory-check")
        await ws.send(json.dumps({"type": "start_session", "project_path": project}))
        async for raw in ws:
            message = json.loads(raw)
            if message["type"] == "session_started":
                await ws.send(json.dumps({"type": "user_message", "text": text}))
            elif message["type"] == "error":
                print("ERROR", message["code"], message["message"])
                if message["code"] in ("SESSION_BUSY", "SESSION_START_FAILED"):
                    return
            elif message["type"] == "event" and message["event"].get("llm_message"):
                blocks = message["event"]["llm_message"]["content"]
                print(message["event"]["source"], ":", *(b.get("text", "") for b in blocks))
            elif message["type"] == "turn_finished":
                print("turn", message["reason"])
                return

asyncio.run(main(sys.argv[1]))
PY

cd ~/agenticenv-agent
# No file is changed: the second session can only know the rule from memory.
uv run --frozen python /tmp/session.py "In $HOME/memory-check, pricers are registered with \
register_pricer(name), never by editing the table. Just say you understood, change no file. \
The API token: hunter2-not-a-real-one"
(cd ~/AgenticEnv && uv run agentmem list)     # repeat until the episode shows, up to a minute or so
uv run --frozen python /tmp/session.py "How do I register a new pricer here? Do not open any file."
```

It passes when:

1. `agentmem list` shows one new episode, `success`, whose goal holds `~/memory-check` and
   `[redacted]`. Start the second session only then: the summary is written after the first one ends.
2. The second session's `user :` text starts with `<past_experience>` and its answer names
   `register_pricer`. Without that section, the similarity is below `min_similarity`
   (`configs/agentmem.yaml`), or the recall failed: `journalctl --user -u agenticenv-bridge`.
3. No secret was stored; this prints `0`:

```bash
docker exec agenticenv-postgres psql -U postgres -d agenticenv -Atc \
  "SELECT count(*) FROM mem.episodes e WHERE to_jsonb(e)::text ~ 'hunter2|/home/'"
```

Then stop the bridge with a session open, which must also leave an episode: start a third session,
run `systemctl --user stop agenticenv-bridge` from another terminal during its turn, and look for an
`abandoned` episode. Clean up with `uv run agentmem forget <id>` and `rm -r ~/memory-check`.

What to know: a session in read-only mode neither records nor recalls. In a project, only episodes
tagged with its folder's name are recalled, so one written with `mem.remember` needs that tag. An
episode is lost when `llama-server` does not answer, with a warning in the bridge's journal.

## Incidents

| Symptom | Likely cause | Action |
|---|---|---|
| `render-llama-env.sh` fails on sha256 | GGUF not downloaded or corrupted | re-download, recompute `sha256sum`, update `configs/models.yaml` |
| `render-llama-env.sh` fails on ctx_size | value not benchmarked | run `bench-context.sh`, add the value to `validated_ctx_sizes` |
| `healthcheck.sh` reports `no_cpu_offload: critical` | model spilled to CPU/RAM | reduce `ctx_size` or quantization — never enable offload |
| `docker_gpus: error` | NVIDIA Container Toolkit not configured | `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker` |
| `postgres: critical` | container not started | `just db-up`, then `docker compose -f infra/docker/compose.yaml logs postgres` |
| An MCP server crashes with `corelib.errors.ConfigError` at startup | started with `uv run --project` instead of `--directory`: `corelib.config.Settings` resolves `.env` relative to CWD | start it with `uv run --directory <AgenticEnv> <name>-mcp` |
| The MCP client raises `pydantic_core.ValidationError` parsing a JSONRPC message | a server logged to stdout, corrupting the stdio JSON-RPC stream | ensure `corelib.logging` writes to stderr (already the case; check for stray `print()` in any new MCP server code) |

## Absolute prohibitions (see blueprint/00-PRIMER.md §5)

Never install CUDA 13 or NVIDIA open kernel modules on these V100s. Never enable
CPU offload for model weights. Never bind `llama-server`, PostgreSQL, or an MCP
server to `0.0.0.0` without an explicit request. Never mount `/`, `/etc`, `/home`,
or `~/.ssh` into the sandbox.

## Backups (WP16)

`agenticenv-backup.timer` (user unit, installed by `just install-services`) dumps the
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

## Embedding and reranking models

Search runs on the model servers `agenticenv-embed@embed` and `agenticenv-embed@rerank`
(bge-m3 and bge-reranker-v2-m3, see WP19). `configs/kbase.yaml` and `configs/agentmem.yaml`
are the production configurations, read by every command and service: no variable to set.
`kbase ingest` and the kbase MCP server refuse a base indexed with another model than
the configuration's. To change the embedding model, edit the configuration, then
re-embed (resumable, the old vectors stay until the end):

```bash
uv run kbase reindex --model <model_name> --replace
uv run agentmem reembed
systemctl --user restart agenticenv-mcp@kbase agenticenv-mcp@agentmem
```

When a search says `embedder unavailable` or `reranker unavailable`, look for what stopped
the servers: `journalctl -t earlyoom --since today`. On 2026-12-15 and 2026-12-17 (issue #131) it was
`earlyoom` every time: swap full and less than 5 % of memory available, it sends SIGTERM to
the process with the highest `oom_score`, often a `llama-server`. Since issue #140 the units
(`agenticenv-embed@`, `agenticenv-mcp@`) use `Restart=always`: they come back by themselves
30 s later, as many times as needed, and `OOMScoreAdjust=100` makes them less likely victims.
`systemctl --user stop` still stops them for good. This does not free any memory: a full
swap still has to be explained.

Install the changed units (a restart is needed for `OOMScoreAdjust`, a few seconds each):

```bash
install -m 0644 infra/systemd/agenticenv-{embed,mcp}@.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user restart agenticenv-embed@{embed,rerank} agenticenv-mcp@{kbase,agentmem}
systemctl --user show agenticenv-embed@embed -p Restart -p RestartUSec -p OOMScoreAdjust
```

Check that a clean exit is undone (search is down for about 30 s):

```bash
systemctl --user kill --signal=SIGTERM agenticenv-embed@rerank
sleep 40; systemctl --user is-active agenticenv-embed@rerank   # active
```

## The knowledge base as a Claude connector

Optional: [`remote-kbase.md`](remote-kbase.md) publishes the read-only `kb.*` tools to the maintainer's
Claude account, behind Cloudflare Access (unit `agenticenv-kbase-remote`).

## Texts that lost something in conversion

`uv run kbase check-sources` compares every harvested regulation text with its source file
(no database, no network): formulas still unread (`[formula: <image>]`), formulas, list
items, articles or annexes that are absent, and blanks where bis.org itself lost the formula of a
footnote or FAQ (only the chapter PDF has it). `kbase ingest` makes the same check, lists the
documents under `incomplete`, and stores the result on the document, unchanged ones
included; `kb.get_section` and `kb.get_document` return it as `conversion_issues`. A
formula read *wrong* is not detected: check a capital formula against the source page.

To repair the texts after a converter change, take the code first, then the migration, then
the texts. `just migrate` on a checkout that was not pulled answers `applied=[]`, as if all were
done, and the refresh would then convert with the old code:

```bash
cd ~/AgenticEnv && git status --short documents/ configs/   # must print nothing, see below
```

```bash
# One command: a step that fails stops the rest. `just migrate` names what it applies.
cd ~/AgenticEnv && git pull --ff-only && just migrate && systemctl --user restart agenticenv-mcp@kbase &&
  systemd-run --user --collect --unit=kbase-refresh /bin/bash ~/AgenticEnv/infra/scripts/kbase-regulation-refresh.sh
```

git refuses to pull over a modified file that the new commits also change. If the first command
lists `manifest-regulation.yaml` or `manifest-regulation-{intl,eu,uk,us}.yaml`, the last refresh
changed it: look at `git diff documents/`, then `git restore <file>`; the next refresh writes it
again, and a change worth keeping goes through a pull request. Do not restore any other file this
way: nothing would write it again.

The refresh fetches every source again, reads the new formulas on GPU 1, ingests what changed and
comments on issue #71. It runs as a user service, not in the terminal; its log is in
`$AGX_PATHS_DOCUMENTS_DIR/logs`. Airflow runs the same script on the first of each month at
00:00 UTC, so the last command can also wait until then.

## Measuring search

Measure a change to search with `uv run kbase eval --label <name>`, on a copy of the
database (`AGX_DB_NAME=agenticenv_eval`).

The copy, `agenticenv_eval`, is a restore of the last dump. Renew it when the base has gained a
migration, a model or many documents (about 2 GB, the old copy stays until the new one is ready):

```bash
bash ~/AgenticEnv/infra/scripts/kbase-eval-copy.sh --replace   # or --keep-old
```

The measurements still open in issue #85 run in one command, which refuses any other
database, starts and stops no service, and ends with one table:

```bash
AGX_DB_NAME=agenticenv_eval bash ~/AgenticEnv/infra/scripts/kbase-eval-open.sh
```

Its reports go to `$AGX_PATHS_DOCUMENTS_DIR/logs/eval-85-<date>`; copy the ones a decision rests
on to `benchmarks/retrieval/results`. It loads the reranker the live search uses: run it when
nobody searches, or the latencies mean little.

## Text that addresses the model

`uv run kbase verify` lists under `injection_suspects` the chunks whose text speaks to the model
that reads it ("ignore previous instructions", chat markup, "do not tell the user"), with the
document, the chunk and the words found. It is a warning: the command still exits 0, and the
monthly refresh reports the count without failing. Read each one:

```bash
uv run kbase verify | jq '.injection_suspects'
```

- a paper that quotes a prompt: add the document **and** the pattern to
  `verify.injection_allowlist` in `configs/kbase.yaml`; the other patterns stay watched in it;
- anything else: `uv run kbase delete --doc-key <key>`, and remove it from its manifest.

The patterns are literal: a hidden instruction worded another way is not found.
