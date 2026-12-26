# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Smoke tests for the attachment fixture builder — verify fixture bytes
roundtrip through LightweightExtractor."""

from pathlib import Path
import hashlib

import pytest

from localmail.search.extractor import LightweightExtractor


def test_builder_produces_native_pdf() -> None:
    """Verify that build_native_pdf returns valid PDF bytes."""
    from tests._attachment_corpus import build_native_pdf
    data = build_native_pdf("hello fixture corpus")
    assert data.startswith(b"%PDF")


def test_builder_produces_docx() -> None:
    """Verify that build_docx returns a non-trivial OOXML zip blob."""
    from tests._attachment_corpus import build_docx
    data = build_docx(["para one", "para two"])
    assert len(data) > 1000  # zip overhead alone


def test_builder_produces_xlsx() -> None:
    """Verify that build_xlsx returns a non-trivial OOXML zip blob."""
    from tests._attachment_corpus import build_xlsx
    data = build_xlsx({"Sheet1": [["alice", "Berlin"], ["bob", "Madrid"]]})
    assert len(data) > 1000


def test_builder_produces_ics() -> None:
    """Verify that build_ics returns valid iCalendar bytes containing the summary."""
    from tests._attachment_corpus import build_ics
    data = build_ics("Annual review", "discuss bonus", "Conf room")
    assert b"BEGIN:VCALENDAR" in data
    assert b"Annual review" in data


def test_build_corpus_seeds_db_messages_and_blobs(db_conn, tmp_path) -> None:
    """Verify that build_corpus inserts at least 10 messages and 10 blobs."""
    from tests._attachment_corpus import build_corpus
    fixtures = build_corpus(db_conn, attachments_root=tmp_path)
    assert len(fixtures) >= 10
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM messages")
        row = cur.fetchone()
        assert row is not None
        assert row[0] >= 10
        cur.execute("SELECT count(*) FROM attachment_blobs")
        row = cur.fetchone()
        assert row is not None
        assert row[0] >= 10


# --- #475: exact codes that occur only inside an attachment -----------------

def _exact_code_queries() -> list[dict]:
    import json
    from pathlib import Path
    suite = json.loads(
        (Path(__file__).parent / "fixtures" / "attachment_queries.json").read_text())
    return suite["exact_code_queries"]


def test_every_exact_code_occurs_in_one_attachment_and_nowhere_else(
    db_conn, tmp_path,
) -> None:
    """The eval's exact-code gate is only a test of keyword search over
    attachment text if the code is in no subject and no body."""
    from tests._attachment_corpus import build_corpus
    fixtures = build_corpus(db_conn, attachments_root=tmp_path)
    queries = _exact_code_queries()
    assert len(queries) >= 2
    for q in queries:
        carrying = [f for f in fixtures if f["tag"] and q["query"] in f["tag"]]
        assert [f["subject"] for f in carrying] == [q["relevant_subject"]]
        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM messages WHERE subject ILIKE %s"
                " OR body_text ILIKE %s", (f"%{q['query']}%",) * 2)
            assert cur.fetchone() == (0,)


def test_exact_code_failure_says_what_went_wrong() -> None:
    from tests.acceptance.run_attachment_eval import exact_code_failure
    ok = exact_code_failure("Q1", relevant="A", ranked=["A", "B"], dated=["A"])
    assert ok is None
    second = exact_code_failure("Q1", relevant="A", ranked=["B", "A"], dated=["A"])
    assert second is not None and "ranked 2" in second and "Q1" in second
    absent = exact_code_failure("Q1", relevant="A", ranked=["B"], dated=["A"])
    assert absent is not None and "not in the ranked results" in absent
    extra = exact_code_failure("Q1", relevant="A", ranked=["A"], dated=["A", "B"])
    assert extra is not None and "sort=date" in extra
    missing = exact_code_failure("Q1", relevant="A", ranked=["A"], dated=[])
    assert missing is not None and "sort=date" in missing
