# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""#475: migration 0040 gives attachment chunks a full-text index and
re-opens the documents the old chunking limit cut."""

from __future__ import annotations

import hashlib
from pathlib import Path

from localmail.config import SearchConfig
from localmail.db import _split_statements
from localmail.search.chunking import TRUNCATION_MARKER
from localmail.search.embed_worker import run_embed_worker_once

_MIGRATION = (Path(__file__).parent.parent / "migrations"
              / "0040_attachment_chunks_fts.sql")


class _E:
    name = "s"; model = "s"; dimension = 768
    def embed_documents(self, t): return [[1.0] * 768 for _ in t]
    def embed_query(self, t): return [0.5] * 768
    def health_check(self): pass


def _blob(conn, label: str) -> bytes:
    sha = hashlib.sha256(label.encode()).digest()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO attachment_blobs (sha256, path, mime_type, size_bytes)"
            " VALUES (%s, %s, 'application/pdf', 10)", (sha, f"/blobs/{label}"))
    return sha


def _chunk(conn, sha: bytes, idx: int, text: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO attachment_chunks (sha256, chunk_idx, text, token_count)"
            " VALUES (%s, %s, %s, 1)", (sha, idx, text))


def _statements() -> list[str]:
    return _split_statements(_MIGRATION.read_text())


def _delete_statement() -> str:
    (delete,) = [s for s in _statements() if "DELETE FROM" in s]
    return delete


def test_chunks_carry_a_generated_tsvector_with_a_gin_index(db_conn) -> None:
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT data_type, is_generated FROM information_schema.columns"
            " WHERE table_name = 'attachment_chunks' AND column_name = 'fts'")
        assert cur.fetchone() == ("tsvector", "ALWAYS")
        cur.execute("SELECT indexdef FROM pg_indexes"
                    " WHERE indexname = 'attachment_chunks_fts_idx'")
        row = cur.fetchone()
        assert row is not None
        assert "USING gin (fts)" in row[0]


def test_a_chunk_is_keyword_searchable_before_it_is_embedded(db_conn) -> None:
    # The lexical paths never read embedding_v1, so an unembedded chunk (a
    # busy or broken embedding backend) is still found by its words.
    sha = _blob(db_conn, "code")
    _chunk(db_conn, sha, 0, "Invoice QX7-KLM for the trimaran")
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT embedding_v1 IS NULL,"
            " fts @@ websearch_to_tsquery('simple', 'qx7-klm'),"
            " fts @@ websearch_to_tsquery('simple', 'catamaran')"
            " FROM attachment_chunks WHERE sha256 = %s", (sha,))
        assert cur.fetchone() == (True, True, False)


def test_the_migration_reopens_cut_documents_before_it_rewrites_the_table() -> None:
    statements = _statements()
    # The runner keeps a statement's leading comments attached to it.
    kinds = [
        next(line for line in s.splitlines()
             if line.strip() and not line.lstrip().startswith("--")).split()[0]
        for s in statements
    ]
    # The settings and the lock come first (review of #477): the rewrite
    # rebuilds the HNSW index, which needs more than the default 64 MB to
    # stay in memory and must not build in parallel (a parallel build's
    # shared memory is sized by maintenance_work_mem; a container's
    # /dev/shm is 64 MB, measured as an error on the DGX); and taking the
    # table lock before the DELETE's row locks removes a lock upgrade that
    # can deadlock against a running worker.
    assert kinds == ["SET", "SET", "LOCK", "DELETE", "ALTER", "CREATE"]
    sql = _MIGRATION.read_text()
    assert "SET LOCAL maintenance_work_mem" in sql
    assert "SET LOCAL max_parallel_maintenance_workers = 0" in sql
    assert "LOCK TABLE attachment_chunks IN ACCESS EXCLUSIVE MODE" in sql
    # The DELETE names the chunker's own marker, by its exact length.
    assert f"right(text, {len(TRUNCATION_MARKER)}) = '{TRUNCATION_MARKER}'" \
        in _delete_statement()


def test_only_a_cut_document_loses_its_chunks_and_the_worker_rebuilds_them(
    db_conn,
) -> None:
    cut, whole = _blob(db_conn, "cut"), _blob(db_conn, "whole")
    full_text = "alpha beta gamma. " * 50 + "the last sentence omega"
    with db_conn.cursor() as cur:
        for sha in (cut, whole):
            cur.execute(
                "INSERT INTO attachment_text (sha256, extractor, extracted_text)"
                " VALUES (%s, 'lightweight@1.0', %s)", (sha, full_text))
    _chunk(db_conn, cut, 0, "alpha beta gamma.")
    _chunk(db_conn, cut, 1, f"alpha beta\n{TRUNCATION_MARKER}")
    _chunk(db_conn, whole, 0, full_text)
    db_conn.commit()

    with db_conn.cursor() as cur:
        cur.execute(_delete_statement())
        cur.execute("SELECT sha256, count(*) FROM attachment_chunks GROUP BY 1")
        assert dict(cur.fetchall()) == {whole: 1}
    db_conn.commit()

    run_embed_worker_once(db_conn, SearchConfig(), _E())
    with db_conn.cursor() as cur:
        cur.execute("SELECT text FROM attachment_chunks WHERE sha256 = %s"
                    " ORDER BY chunk_idx", (cut,))
        texts = [t for (t,) in cur.fetchall()]
    assert texts, "the lazy chunker did not re-chunk the document"
    assert texts[-1].endswith("omega")
    assert not any(TRUNCATION_MARKER in t for t in texts)
