"""infra/sql/kb-remote-role.sql: what the published server's database role can do."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator

import psycopg
import pytest
from corelib.config import get_settings, repo_root
from corelib.db import apply_migrations

pytestmark = pytest.mark.integration

_PASSWORD = "remote-test"


def _connect(user: str, password: str) -> psycopg.Connection:
    db = get_settings().database
    return psycopg.connect(
        host=db.host, port=db.port, dbname=db.database, user=user, password=password
    )


@pytest.fixture(scope="module")
def remote() -> Iterator[psycopg.Connection]:
    if shutil.which("psql") is None:
        pytest.skip("psql is not installed")
    apply_migrations()
    db = get_settings().database
    env = {
        **os.environ,
        "PGPASSWORD": os.environ["AGX_DB_ADMIN_PASSWORD"],
        "AGX_KB_REMOTE_PASSWORD": _PASSWORD,
        "AGX_DB_USER": db.user,
    }
    target = ["-h", db.host, "-p", str(db.port), "-U", os.environ["AGX_DB_ADMIN_USER"]]
    script = repo_root() / "infra" / "sql" / "kb-remote-role.sql"
    for _ in range(2):  # it can be run again
        subprocess.run(
            ["psql", "-q", *target, "-d", db.database, "-f", script], env=env, check=True
        )
    with _connect("kb_remote", _PASSWORD) as conn:
        yield conn
        conn.rollback()


def test_it_reads_the_base_and_appends_to_the_logs(remote: psycopg.Connection) -> None:
    remote.execute("SELECT count(*) FROM kb.documents")
    remote.execute(
        "INSERT INTO obs.tool_invocations (id, ts, server, tool, args, args_sha, status, "
        "duration_ms) VALUES ('remote-role-test', now(), 'kbase', 'kb.stats', '{}', '', 'ok', 1)"
    )
    remote.rollback()


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM kb.documents",
        "UPDATE kb.documents SET title = ''",
        "INSERT INTO kb.documents DEFAULT VALUES",
        "TRUNCATE kb.chunks",
        "SELECT * FROM obs.tool_invocations",
        "SELECT * FROM mem.episodes",
        "CREATE TABLE kb.x (i int)",
        "CREATE TABLE public.x (i int)",
    ],
)
def test_it_can_do_nothing_else(remote: psycopg.Connection, statement: str) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        remote.execute(statement)
    remote.rollback()


def test_it_reads_the_tables_of_later_migrations(remote: psycopg.Connection) -> None:
    db = get_settings().database
    with _connect(db.user, db.password.get_secret_value()) as owner:
        owner.execute("CREATE TABLE kb.added_later (i int)")
    try:
        assert remote.execute("SELECT count(*) FROM kb.added_later").fetchone() == (0,)
        remote.rollback()
    finally:
        with _connect(db.user, db.password.get_secret_value()) as owner:
            owner.execute("DROP TABLE kb.added_later")
