# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""#475: retrieval statements are planned for the words they carry.

psycopg prepares a statement after its fifth run on a connection, and
Postgres then moves a prepared statement to a generic plan, which cannot
know how common a word is. Measured on a copy of the DGX archive, the
date-sorted search for a two-word query took 150 ms for ten runs and 7 s
from the eleventh. A timing cannot be asserted at fixture scale; what can
is that no retrieval statement is left prepared on the connection.
"""

from __future__ import annotations

import pytest
from psycopg_pool import ConnectionPool

from localmail.config import SearchConfig
from localmail.search.embed_worker import run_embed_worker_once
from localmail.search.searcher import Searcher
from tests._attachment_text_corpus import (
    ISSUE_WORD, FakeEmbeddings, seed_issue_archive,
)

# psycopg's default `prepare_threshold` is 5; twice that is also past the
# five custom plans Postgres tries before it considers a generic one.
RUNS = 12


@pytest.fixture
def one_connection_searcher(db_dsn, db_conn):
    seed_issue_archive(db_conn)
    cfg = SearchConfig()
    run_embed_worker_once(db_conn, cfg, FakeEmbeddings())
    pool = ConnectionPool(db_dsn, min_size=1, max_size=1, open=True)
    try:
        yield Searcher(pool=pool, cfg=cfg, embeddings=FakeEmbeddings(),
                       reranker=None, rewriter=None), pool
    finally:
        pool.close()


def _prepared(pool: ConnectionPool) -> list[str]:
    with pool.connection() as conn:
        return [row[0] for row in conn.execute(
            "SELECT statement FROM pg_prepared_statements").fetchall()]


@pytest.mark.parametrize("sort", ["date", "rank"])
@pytest.mark.parametrize("query", [ISSUE_WORD, f"invoice -{ISSUE_WORD}"])
def test_no_retrieval_statement_is_left_prepared(
    one_connection_searcher, sort: str, query: str,
) -> None:
    searcher, pool = one_connection_searcher
    for _ in range(RUNS):
        searcher.search(query, allowed_account_ids=None, sort=sort,
                        use_cache=False)
    retrieval = [s for s in _prepared(pool)
                 if "tsquery" in s or "<=>" in s]
    assert retrieval == []


def test_the_connection_does_prepare_other_statements(
    one_connection_searcher,
) -> None:
    # Positive control: on this pool a repeated statement IS prepared, so
    # the empty list above is the search's doing, not the pool's.
    _, pool = one_connection_searcher
    for _ in range(RUNS):
        with pool.connection() as conn:
            conn.execute("SELECT count(*) FROM messages WHERE id > %s", [0])
    assert any("count(*) FROM messages" in s for s in _prepared(pool))


# --- no JIT for a retrieval transaction ----------------------------------

@pytest.mark.parametrize("sort", ["date", "rank"])
def test_retrieval_runs_with_jit_off(
    one_connection_searcher, monkeypatch, sort: str,
) -> None:
    """The planner's row estimates for "which messages carry this
    document" are far too high (403 a document, where 1.4 is real), which
    pushes a 20 ms statement's estimated cost past ``jit_above_cost``.
    Measured on the DGX archive: 158 ms of JIT compilation ahead of 22 ms
    of work, on every date-sorted search for a common word."""
    import psycopg
    searcher, _ = one_connection_searcher
    seen: list[str] = []
    original = psycopg.Cursor.execute

    def recording(self, sql, params=None, **kwargs):
        seen.append(str(sql))
        return original(self, sql, params, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", recording)
    searcher.search(ISSUE_WORD, allowed_account_ids=None, sort=sort,
                    use_cache=False)
    monkeypatch.undo()
    first_retrieval = next(
        i for i, s in enumerate(seen) if "tsquery" in s or "<=>" in s)
    assert "SET LOCAL jit = off" in seen[:first_retrieval]
