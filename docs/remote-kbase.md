# The knowledge base as a Claude connector

Claude sessions that run in Anthropic's cloud cannot reach this server. This publishes the
`kb.*` tools, and only them, as a custom connector of one Claude account:

```
Claude (cloud) ─HTTPS→ Cloudflare Access ─existing tunnel→ cloudflared ─http→ 172.17.0.1:8206
                       (sign-in, one e-mail)               (container)        agenticenv-kbase-remote
                                                                              ├→ PostgreSQL, role kb_remote
                                                                              └→ embedding + reranking servers
```

The indexed documents are partly under copyright: the connector is for the maintainer alone.
Never add another e-mail to the policy, or share the connector.

## What protects it

| Layer | What it refuses |
|---|---|
| Cloudflare Access, Managed OAuth | whoever cannot sign in with the allowed e-mail |
| `corelib.access_auth` | a request without a token that Access signed (RS256, issuer, audience, expiry) for an allowed e-mail. It holds if the Access application is deleted or loosened by mistake, and against the other containers of the server |
| Tools | the eight tools of `configs/mcp/kbase-remote.yaml`, all read-only |
| Database role `kb_remote` | any write, except appending to the two logs of searches; any other schema (`infra/sql/kb-remote-role.sql`) |
| Network | bound to the docker0 gateway, no open port on the router; the tunnel hostname leads to this port only |

Queries are logged like the local ones, with the caller `claude-connector` (`obs.tool_invocations`).
The service takes about 125 MB of memory (capped at 1 GB) and no GPU memory of its own: a
search uses the embedding and reranking servers that already run.

## Setting it up

Do steps 1 to 4 in this order: the hostname comes after the protection.
Search must answer first (`docs/runbook.md`, Embedding and reranking models).

**1. The Access application** (<https://one.dash.cloudflare.com>, *Access controls → Applications →
Create new application → Self-hosted and private*):

- public hostname: `kb.tramonihadrien.com`, no path;
- one policy: action *Allow*, include *Emails*, your e-mail and nothing else;
- *Advanced settings*: turn on **Managed OAuth**; *Allowed redirect URIs*:
  `https://claude.ai/api/mcp/auth_callback`; leave *Allow localhost clients* and *Allow loopback
  clients* off; *Grant session duration*: 2 weeks (Claude asks to sign in again after that).

Create it, then note its *Application Audience (AUD) Tag* (*Edit → Additional settings*) and the
team domain, `<team>.cloudflareaccess.com` (*Settings*).

**2. The service**, on the server:

```bash
cd ~/AgenticEnv && git pull --ff-only
infra/scripts/setup-kbase-remote.sh <team>.cloudflareaccess.com <AUD tag> <your e-mail>
```

It creates the database role, writes `~/.config/agenticenv/kbase-remote.env` (mode 0600, never in
git), starts the unit and ends with `OK: 401`: a request without a token is refused.

**3. The hostname** (*Networks → Tunnels →* the `quant-modeling` tunnel *→ Public Hostname → Add*):
subdomain `kb`, domain `tramonihadrien.com`, no path, type HTTP, URL `172.17.0.1:8206`.
The site's hostnames are not touched and nothing restarts. Check from anywhere:

```bash
curl -si https://kb.tramonihadrien.com/mcp | grep -iE '^HTTP|^www-authenticate'
```

A `401` with a `www-authenticate: Bearer ...` line is Access asking for a sign-in: expected.

**4. The connector** (<https://claude.ai/customize/connectors> *→ Add custom connector*): URL
`https://kb.tramonihadrien.com/mcp`, sign-in through OAuth, client registered automatically. Click
*Connect* and sign in. Then ask Claude for `kb_stats`: it must return the counters of the base. A
cloud session that was already open sees the tools with its next message, or in a new session.

## When it fails

| Symptom | Look at |
|---|---|
| "Authorization with the MCP server failed" | the redirect URI of step 1; a WAF rule or Bot Fight Mode that challenges `/mcp` or `/.well-known/*` (*Security → Events*) |
| 502 from Cloudflare | `systemctl --user status agenticenv-kbase-remote`; a host firewall that blocks the Docker bridges |
| 401 `invalid Cloudflare Access token` after signing in | the reason in `journalctl --user -u agenticenv-kbase-remote`: usually an AUD tag that changed because the application was recreated (run step 2 again) |
| 503 | the server cannot fetch `https://<team>.cloudflareaccess.com/cdn-cgi/access/certs` |
| Tools vanish from Claude | the grant expired: reconnect the connector |

## Closing it

```bash
systemctl --user disable --now agenticenv-kbase-remote
```

Search is then unreachable from outside at once. To remove the rest: the tunnel's `kb` hostname first,
the Access application, the connector, `~/.config/agenticenv/kbase-remote.env`, and in psql, as
the superuser, `DROP OWNED BY kb_remote; DROP ROLE kb_remote;` (it owns no table: this removes
its privileges).

## Why this way (checked in December 2026)

- **What Claude asks of a custom connector**: a remote server over Streamable HTTP, called from
  Anthropic's network, with OAuth 2 (client registration, PKCE). The bearer token of the local servers does not
  fit: fixed request headers are a beta that few accounts have
  ([authentication](https://claude.com/docs/connectors/building/authentication.md)).
- **Cloudflare Access with Managed OAuth** (chosen): Cloudflare is the OAuth server, there is no
  sign-in code here, and the tunnel already runs. Early reports said that claude.ai could not
  connect ([June](https://github.com/anthropics/claude-ai-mcp/issues/410)); two later ones say that it does
  ([5 December](https://github.com/johnmathews/sre-agent/issues/92),
  [8 December](https://github.com/jfdg01/examenes/issues/80)).
- **Anthropic's MCP tunnels**: no public hostname at all, but reserved to Enterprise organizations, on
  request ([overview](https://claude.com/docs/connectors/mcp-tunnels/overview.md)).
- **An OAuth server of our own**: works without Access, but puts sign-in code that we would have to
  maintain in front of the internet.
- **A secret URL without sign-in**: refused, a leaked link would publish the documents.
