-- The database role of the published knowledge base (docs/remote-kbase.md): it reads `kb`
-- and appends to the two logs a search writes, nothing else. Run as the superuser by
-- infra/scripts/setup-kbase-remote.sh, with AGX_KB_REMOTE_PASSWORD and AGX_DB_USER (the
-- owner of the tables) in the environment. Can be run again.
\set ON_ERROR_STOP on
\getenv remote_password AGX_KB_REMOTE_PASSWORD
\getenv owner AGX_DB_USER

SELECT 'CREATE ROLE kb_remote'
WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'kb_remote') \gexec

ALTER ROLE kb_remote LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 20
    PASSWORD :'remote_password';

GRANT USAGE ON SCHEMA kb, obs TO kb_remote;
GRANT SELECT ON ALL TABLES IN SCHEMA kb TO kb_remote;
-- The tables that later migrations add.
ALTER DEFAULT PRIVILEGES FOR ROLE :"owner" IN SCHEMA kb GRANT SELECT ON TABLES TO kb_remote;
GRANT INSERT ON kb.retrieval_logs, obs.tool_invocations TO kb_remote;
