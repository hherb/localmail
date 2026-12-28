# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The scratch database the session-lock tests take their locks in.

It is kept between runs, because dropping it is what made one test shard
take 90 s longer than the rest: see ``tests/_lock_probe_db.py``.
"""
from __future__ import annotations

import ast
import contextlib
import pathlib
import threading
import time
from collections.abc import Iterator

import psycopg
import pytest

from tests import _lock_probe_db
from tests._db_session_lock import acquire_exclusive, database_name
from tests._lock_probe_db import (
    MAX_DATABASE_NAME_BYTES,
    PROBE_SUFFIX,
    ensure_probe_database,
    probe_database_name,
    repointed,
)

_TESTS = pathlib.Path(__file__).parent


def test_repointing_a_dsn_changes_only_the_database() -> None:
    assert repointed("postgresql://u:p%40x@h:5532/localmail_test?sslmode=disable",
                     "other") == "postgresql://u:p%40x@h:5532/other?sslmode=disable"


def test_the_probe_is_named_after_the_test_database() -> None:
    assert probe_database_name("localmail_test") == "localmail_test" + PROBE_SUFFIX
    assert PROBE_SUFFIX == "_lockprobe"


def test_two_test_databases_get_two_probes() -> None:
    """Postgres scopes advisory locks per database, so two suites on two
    test databases must not share a probe (they would contend on its key)."""
    assert probe_database_name("localmail_shard_1") != probe_database_name(
        "localmail_shard_2")


def test_a_name_postgres_would_truncate_is_refused() -> None:
    """Postgres cuts an identifier at 63 bytes with only a NOTICE, and the
    cut name is then not the one the tests connect to."""
    longest = "x" * (MAX_DATABASE_NAME_BYTES - len(PROBE_SUFFIX))
    assert len(probe_database_name(longest)) == MAX_DATABASE_NAME_BYTES == 63
    with pytest.raises(ValueError, match="63"):
        probe_database_name(longest + "x")
    with pytest.raises(ValueError):
        probe_database_name("ü" * 30)


def _admin(dsn: str) -> psycopg.Connection:
    return psycopg.connect(repointed(dsn, "postgres"), autocommit=True,
                           connect_timeout=5)


def _oid(conn: psycopg.Connection, name: str) -> int | None:
    row = conn.execute("SELECT oid FROM pg_database WHERE datname = %s",
                       (name,)).fetchone()
    return None if row is None else row[0]


def test_the_session_s_probe_is_the_one_named_after_its_test_database(
    db_dsn, lock_probe_dsn,
) -> None:
    assert database_name(lock_probe_dsn) == probe_database_name(database_name(db_dsn))


def test_ensuring_it_again_keeps_the_database_it_found(
    lock_probe_dsn,
) -> None:
    """Not dropped and re-created: it is the *drop* that costs."""
    name = database_name(lock_probe_dsn)
    with _admin(lock_probe_dsn) as conn:
        before = _oid(conn, name)
        assert before is not None
        ensure_probe_database(conn, name)
        assert _oid(conn, name) == before


def test_a_connection_left_by_an_earlier_run_is_disconnected(
    lock_probe_dsn,
) -> None:
    """The database outlives the run, so a process an earlier run left behind
    may still hold the lock in it. Dropping the database ``WITH (FORCE)`` used
    to see to that."""
    straggler = acquire_exclusive(lock_probe_dsn, timeout_s=5.0)
    try:
        with _admin(lock_probe_dsn) as conn:
            ensure_probe_database(conn, database_name(lock_probe_dsn))
            others = conn.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = %s AND pid <> pg_backend_pid()"
                " AND backend_type = 'client backend'",
                (database_name(lock_probe_dsn),)).fetchone()
        assert others == (0,), "it must wait until they are gone"
        fresh = acquire_exclusive(lock_probe_dsn, timeout_s=0.5, poll_interval_s=0.05)
        fresh.close()
        with pytest.raises(psycopg.OperationalError):
            straggler.execute("SELECT 1")
    finally:
        straggler.close()


@contextlib.contextmanager
def _parallel_worker_in(dsn: str) -> Iterator[None]:
    """A backend in ``dsn``'s database that is not a client's connection.

    Autovacuum cannot be summoned, so a parallel worker stands in for its
    worker: with ``debug_parallel_query`` on, the sleep runs in one. The
    setting is new in Postgres 16; without it no worker starts and the
    caller skips."""
    leader = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
    with contextlib.suppress(psycopg.Error):
        leader.execute("SET debug_parallel_query = on")

    def sleep() -> None:
        with contextlib.suppress(psycopg.Error):
            leader.execute("SELECT pg_sleep(30)")

    thread = threading.Thread(target=sleep)
    thread.start()
    try:
        yield
    finally:
        while thread.is_alive():
            leader.cancel()
            thread.join(0.05)
        leader.close()


def test_only_a_client_s_connection_counts_as_left_behind(lock_probe_dsn) -> None:
    """An autovacuum worker visits every database, this one included. It
    holds no advisory lock, and an ordinary role (no superuser, no
    ``pg_signal_autovacuum_worker``) may not terminate one (Postgres:
    "permission denied to terminate process"), so counting it among the
    connections to disconnect would fail the fixture every lock test
    depends on."""
    name = database_name(lock_probe_dsn)
    with _parallel_worker_in(lock_probe_dsn), _admin(lock_probe_dsn) as conn:
        deadline = time.monotonic() + 5.0
        while not conn.execute(
                "SELECT 1 FROM pg_stat_activity"
                " WHERE datname = %s AND backend_type = 'parallel worker'",
                (name,)).fetchone():
            if time.monotonic() > deadline:
                pytest.skip("this cluster started no parallel worker")
            time.sleep(0.02)
        selected = conn.execute(
            "SELECT DISTINCT backend_type " + _lock_probe_db._OTHER_BACKENDS_SQL,
            (name,)).fetchall()
    assert selected == [("client backend",)]


class _NeverEmpty:
    """A connection on which every query finds a row: the database exists
    and somebody stays connected to it."""

    def execute(self, *args: object) -> "_NeverEmpty":
        return self

    def fetchone(self) -> tuple[int]:
        return (1,)


def test_a_connection_that_will_not_go_away_is_reported(monkeypatch) -> None:
    monkeypatch.setattr(_lock_probe_db, "_DISCONNECT_TIMEOUT_S", 0.05)
    with pytest.raises(RuntimeError, match="'stuck_lockprobe' did not close"):
        ensure_probe_database(_NeverEmpty(), "stuck_lockprobe")  # type: ignore[arg-type]


def _sql_strings(path: pathlib.Path) -> list[str]:
    """Every string literal in a module that is not a docstring (f-string
    pieces included): the statements it can send, and not its prose."""
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef))
        and node.body and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in docstrings]


@pytest.mark.parametrize("module", ["_lock_probe_db.py", "conftest.py"])
def test_nothing_in_the_probe_s_life_drops_a_database(module: str) -> None:
    """``DROP DATABASE`` makes Postgres run a checkpoint and wait for it, and
    that checkpoint has to fsync every relation file the cluster's test runs
    created since the last one: each test's ``TRUNCATE`` makes new ones.
    Measured on the DGX (Postgres log): 321,168 files and 90.6 s at the end
    of an 8-shard suite, 40,403 files and 10.8 s for one shard alone.

    Read off the syntax tree, since both modules say in prose why."""
    strings = _sql_strings(_TESTS / module)
    assert strings, "the scan must read something"
    assert [s for s in strings if "drop database" in s.lower()] == []


def test_the_scan_sees_a_drop_and_skips_prose(tmp_path) -> None:
    source = tmp_path / "m.py"
    source.write_text(
        '"""DROP DATABASE is slow."""\n'
        'def f(conn, name):\n'
        '    """Never DROP DATABASE here."""\n'
        '    conn.execute(f\'drop database "{name}"\')\n')
    assert [s for s in _sql_strings(source) if "drop database" in s.lower()] == [
        'drop database "']
