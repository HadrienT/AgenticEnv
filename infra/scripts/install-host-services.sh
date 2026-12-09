#!/usr/bin/env bash
# One-time host setup for the services agents call (WP12, WP16, WP19):
#   - the C++ tools cppdev and codeintel drive (user-level, no sudo);
#   - the kbase and agentmem MCP servers over HTTP (`agenticenv-mcp@` user units);
#   - the embedding and reranking model servers (`agenticenv-embed@`);
#   - the nightly database backup (`agenticenv-backup.timer`);
#   - /usr/local/sbin/agx-llm-use, the privileged model-profile switch behind
#     `just llm-use <profile>` (issue #16).
#
# The OpenHands bridge, its sudoers rule and its installer moved to
# https://github.com/HadrienT/agenticenv-agent (`just install-stack` there).
#
# Re-runnable. agx-llm-use is the only step that needs root and it asks once.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
USER_UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

echo "==> C++ tools for cppdev and codeintel (user-level, no sudo)"
for tool in clangd clang-format clang-tidy gcovr; do
  uv tool install --quiet "$tool"
done

echo "==> MCP servers for the sandbox"
install -m 0644 "$REPO/infra/systemd/agenticenv-mcp@.service" "$USER_UNIT_DIR/"
systemctl --user daemon-reload
systemctl --user enable --now agenticenv-mcp@kbase agenticenv-mcp@agentmem

echo "==> local embedding and reranking models"
install -m 0644 "$REPO/infra/systemd/agenticenv-embed@.service" "$USER_UNIT_DIR/"
systemctl --user daemon-reload
systemctl --user enable --now agenticenv-embed@embed agenticenv-embed@rerank

echo "==> nightly database backup"
install -m 0644 "$REPO/infra/systemd/agenticenv-backup.service" "$REPO/infra/systemd/agenticenv-backup.timer" "$USER_UNIT_DIR/"
systemctl --user daemon-reload
systemctl --user enable --now agenticenv-backup.timer

echo "==> model-profile switch (agx-llm-use)"
sudo install -m 0755 -o root -g root "$REPO/infra/scripts/agx-llm-use.sh" /usr/local/sbin/agx-llm-use
echo "    installed /usr/local/sbin/agx-llm-use"

echo
echo "Done. Check: just healthcheck"
