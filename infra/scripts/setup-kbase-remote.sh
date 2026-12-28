#!/usr/bin/env bash
# Installs the knowledge base as a Claude connector, on the server (docs/remote-kbase.md):
#   1. ~/.config/agenticenv/kbase-remote.env (mode 0600), with a new database password;
#   2. the read-only database role `kb_remote`;
#   3. the user unit agenticenv-kbase-remote, started.
# It opens nothing to the internet: that is the tunnel's public hostname, in the dashboard.
#
# Usage: setup-kbase-remote.sh <team>.cloudflareaccess.com <application AUD tag> <e-mail>[,<e-mail>]
# Can be run again, e.g. to change the AUD tag: it then also changes the password.
set -euo pipefail

if [ "$#" -ne 3 ]; then
  sed -n 's/^# Usage: /usage: /p' "$0" >&2
  exit 2
fi
team_domain="$1"; audience="$2"; emails="$3"
[[ "$team_domain" =~ ^[a-z0-9-]+\.cloudflareaccess\.com$ ]] || { echo "not a team domain: $team_domain" >&2; exit 2; }
[[ "$audience" =~ ^[0-9a-f]{64}$ ]] || { echo "the AUD tag is 64 hexadecimal characters" >&2; exit 2; }
[[ "$emails" == *@* ]] || { echo "not an e-mail: $emails" >&2; exit 2; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONFIG_DIR="$HOME/.config/agenticenv"
ENV_FILE="$CONFIG_DIR/kbase-remote.env"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

AGX_KB_REMOTE_PASSWORD="$(openssl rand -hex 32)"
export AGX_KB_REMOTE_PASSWORD

echo "==> read-only database role kb_remote"
# The container already holds the admin credentials and the tables' owner.
# shellcheck disable=SC2016
docker exec -i -e AGX_KB_REMOTE_PASSWORD agenticenv-postgres \
  sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < "$REPO/infra/sql/kb-remote-role.sql"

echo "==> $ENV_FILE"
mkdir -p "$CONFIG_DIR" "$UNIT_DIR"
(
  umask 077
  cat > "$ENV_FILE.new" <<EOF
AGX_ACCESS_TEAM_DOMAIN=$team_domain
AGX_ACCESS_AUD=$audience
AGX_ACCESS_EMAILS=$emails
AGX_DB_USER=kb_remote
AGX_DB_PASSWORD=$AGX_KB_REMOTE_PASSWORD
EOF
)
mv "$ENV_FILE.new" "$ENV_FILE"

echo "==> user unit agenticenv-kbase-remote"
(cd "$REPO" && uv sync --all-packages --frozen --quiet)  # installs the kbase-remote-mcp command
install -m 0644 "$REPO/infra/systemd/agenticenv-kbase-remote.service" "$UNIT_DIR/"
systemctl --user daemon-reload
systemctl --user enable agenticenv-kbase-remote
systemctl --user restart agenticenv-kbase-remote

echo "==> check: a request without a token must be refused"
for _ in $(seq 30); do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://172.17.0.1:8206/mcp || true)"
  if [ "$code" = "401" ]; then echo "OK: 401"; exit 0; fi
  sleep 1
done
echo "no 401 after 30 s (last answer: $code): journalctl --user -u agenticenv-kbase-remote -n 50" >&2
exit 1
