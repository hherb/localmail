# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The scratch database the session-lock tests take their locks in.

The running pytest session holds the advisory lock on its own test database
for the whole run (``_db_session_lock``), so a test cannot take that lock to
prove anything about it. Postgres scopes advisory locks per database, so the
tests need a second database, and one no other suite uses.

**It is created once and kept; nothing here removes it.** Removing a database
makes Postgres run a checkpoint and wait for it, and that checkpoint fsyncs
every relation file created in the cluster since the last one. Each test's
``TRUNCATE`` creates new files for every table and index, so by the end of a
run there are a great many. Measured on the DGX, from the Postgres log:
321,168 files and 90.6 s at the end of an 8-shard suite, 40,403 files and
10.8 s for one shard alone. That was the teardown of whichever test ran last
in the session that owned the probe, which is why one shard was "always
slow" and the slow test kept changing.

So the probe is named after the test database instead of after the process.
That is still one probe per suite: a second session on the same test
database is shut out by the session lock before it gets here, and a suite on
another test database gets another probe.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql

#: Appended to the test database's name.
PROBE_SUFFIX = "_lockprobe"

#: Postgres cuts a longer identifier to this many bytes (NAMEDATALEN - 1)
#: with only a NOTICE.
MAX_DATABASE_NAME_BYTES = 63

#: How long a connection an earlier run left in the probe is given to go
#: away once it has been told to, and how often that is checked.
_DISCONNECT_TIMEOUT_S = 5.0
_DISCONNECT_POLL_S = 0.02

#: Clients' connections only. An autovacuum worker in the database holds no
#: advisory lock, and an ordinary role may not terminate one.
_OTHER_BACKENDS_SQL = ("FROM pg_stat_activity"
                       " WHERE datname = %s AND pid <> pg_backend_pid()"
                       " AND backend_type = 'client backend'")


def repointed(dsn: str, database: str) -> str:
    """``dsn`` (a URL) naming ``database`` instead, every other part kept."""
    return urlunsplit(urlsplit(dsn)._replace(path=f"/{database}"))


def probe_database_name(test_database: str) -> str:
    """The probe that belongs to ``test_database``.

    Refuses a name Postgres would cut short: the cut name is not the one the
    tests would then connect to.
    """
    name = test_database + PROBE_SUFFIX
    if len(name.encode()) > MAX_DATABASE_NAME_BYTES:
        raise ValueError(
            f"the lock probe for {test_database!r} would be named {name!r}, "
            f"which is over Postgres' {MAX_DATABASE_NAME_BYTES}-byte limit "
            "for a database name; use a shorter test database name")
    return name


def ensure_probe_database(conn: psycopg.Connection, name: str) -> None:
    """Create database ``name`` unless it exists, and disconnect whatever is
    still connected to it.

    ``conn`` is an autocommit connection to another database of the cluster.
    The disconnecting is for a process an earlier, killed run left behind,
    which may still hold the lock the tests are about to take.
    """
    exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s",
                          (name,)).fetchone()
    if exists is None:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        return
    conn.execute("SELECT pg_terminate_backend(pid) " + _OTHER_BACKENDS_SQL, (name,))
    deadline = time.monotonic() + _DISCONNECT_TIMEOUT_S
    while conn.execute("SELECT 1 " + _OTHER_BACKENDS_SQL, (name,)).fetchone():
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"connections to the lock-probe database {name!r} did not "
                f"close within {_DISCONNECT_TIMEOUT_S:g} s of being terminated")
        time.sleep(_DISCONNECT_POLL_S)
