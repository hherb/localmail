# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

from datetime import datetime, timezone
import json

import psycopg
from fastapi.testclient import TestClient

from localmail.serve.app import create_app


_RAW = b"Received: by 10.0.0.1\r\nFrom: a@x\r\nreceived: from relay\r\n\r\nhi"


def _seed_msg(conn: psycopg.Connection, raw: bytes = _RAW) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO accounts (name, email_address, imap_host, auth_method) "
            "VALUES ('a','x@y.test','imap.x','password') RETURNING id"
        )
        row = cur.fetchone(); assert row is not None
        aid = row[0]
        cur.execute("INSERT INTO mailboxes (account_id, name) VALUES (%s, 'INBOX') RETURNING id", (aid,))
        row = cur.fetchone(); assert row is not None
        mb = row[0]
        now = datetime.now(timezone.utc)
        cur.execute(
            """INSERT INTO messages (account_id, message_id, subject, from_addr, from_name,
                                     body_text, body_html, attachments, raw_bytes, raw_sha256,
                                     size_bytes, headers, date_sent, date_received)
               VALUES (%s, '<m@x>', 'hello', 'a@x', 'Anna', 'hi', '<p>hi</p>', '[]'::jsonb,
                       %s, %s, 3, %s::jsonb, %s, %s) RETURNING id""",
            (aid, raw, b"\x00" * 32, json.dumps({"From": ["a@x"]}),
             datetime(2026, 3, 4, tzinfo=timezone.utc), now),
        )
        row = cur.fetchone(); assert row is not None
        mid = row[0]
        cur.execute(
            "INSERT INTO message_labels (message_id, mailbox_id, uid) VALUES (%s, %s, %s)",
            (mid, mb, mid),  # fake uid
        )
    conn.commit()
    return mid


def test_get_message(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    mid = _seed_msg(db_conn)
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(f"/v1/messages/{mid}", headers={"Authorization": f"Bearer {api_token}"})
    assert r.status_code == 200
    body = r.json()
    assert body["subject"] == "hello"
    assert "<p>hi" in body["body_html"]


def test_get_message_external_images_require_explicit_query_opt_in(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    mid = _seed_msg(db_conn)
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE messages SET body_html = %s WHERE id = %s",
            ('<p>newsletter</p><img src="https://images.example/hero.jpg">', mid),
        )
    db_conn.commit()
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    headers = {"Authorization": f"Bearer {api_token}"}

    blocked = c.get(f"/v1/messages/{mid}", headers=headers)
    assert blocked.status_code == 200
    assert "images.example" not in blocked.json()["body_html"]

    allowed = c.get(f"/v1/messages/{mid}?external_images=true", headers=headers)
    assert allowed.status_code == 200
    assert 'src="https://images.example/hero.jpg"' in allowed.json()["body_html"]


def test_get_message_attachment_carries_content_type_and_size(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    """#196: the /v1/messages/{id} attachment list exposes content_type + size
    so the kastellan mail worker can branch on type/size without a probe."""
    sha_hex = "ab" * 32
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO accounts (name, email_address, imap_host, auth_method) "
            "VALUES ('att','x@y.test','imap.x','password') RETURNING id"
        )
        row = cur.fetchone(); assert row is not None
        aid = row[0]
        cur.execute(
            "INSERT INTO attachment_blobs (sha256, path, mime_type, size_bytes) "
            "VALUES (%s, %s, 'application/pdf', 84213)",
            (bytes.fromhex(sha_hex), f"/nonexistent/{sha_hex}"),
        )
        cur.execute(
            """INSERT INTO messages (account_id, message_id, subject, attachments,
                                     raw_bytes, raw_sha256, size_bytes, headers,
                                     date_sent, date_received)
               VALUES (%s, '<att@x>', 'hi', %s::jsonb, 'RAW', %s, 3, '{}'::jsonb, %s, %s)
               RETURNING id""",
            (aid, json.dumps([{"filename": "booking.pdf", "sha256": sha_hex}]),
             b"\x01" * 32, datetime(2026, 3, 4, tzinfo=timezone.utc),
             datetime.now(timezone.utc)),
        )
        row = cur.fetchone(); assert row is not None
        mid = row[0]
    db_conn.commit()
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(f"/v1/messages/{mid}", headers={"Authorization": f"Bearer {api_token}"})
    assert r.status_code == 200
    assert r.json()["attachments"] == [
        {"filename": "booking.pdf", "sha256": sha_hex,
         "content_type": "application/pdf", "size": 84213,
         "embedded": False}
    ]


def test_get_message_full_headers(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    mid = _seed_msg(db_conn)
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(
        f"/v1/messages/{mid}?headers=full",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert r.status_code == 200
    assert r.json()["headers"]["From"] == ["a@x"]


def test_get_message_headers_list_is_ordered_per_occurrence(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    mid = _seed_msg(db_conn)
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(
        f"/v1/messages/{mid}?headers=list",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert r.status_code == 200
    assert [e["name"] for e in r.json()["headers"]] == ["Received", "From", "received"]


def test_the_default_mode_still_omits_headers(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    mid = _seed_msg(db_conn)
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(
        f"/v1/messages/{mid}",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert r.status_code == 200
    assert "headers" not in r.json()


def test_an_unknown_headers_mode_is_problem_json_not_a_silent_compact(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    """It used to answer 200 with no headers key — a typo, and a new client's
    `list` against an old server, were indistinguishable from success (#379)."""
    mid = _seed_msg(db_conn)
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(
        f"/v1/messages/{mid}?headers=xyzzy",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert r.status_code == 400
    body = r.json()
    assert body["type"] == "/problems/validation-failed"
    assert "'list'" in body["detail"]


def test_get_message_not_found(db_dsn: str, api_token: str) -> None:
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get("/v1/messages/999999", headers={"Authorization": f"Bearer {api_token}"})
    assert r.status_code == 404


def test_get_raw(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    mid = _seed_msg(db_conn)
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(f"/v1/messages/{mid}/raw", headers={"Authorization": f"Bearer {api_token}"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("message/rfc822")
    assert r.content == (
        b"Received: by 10.0.0.1\r\nFrom: a@x\r\nreceived: from relay\r\n\r\nhi"
    )


def test_get_message_malformed_id_returns_400(db_dsn: str, api_token: str) -> None:
    """Non-integer message_id surfaces as problem+json 400, not FastAPI 422."""
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(
        "/v1/messages/not-a-number",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert r.status_code == 400
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["type"] == "/problems/validation-failed"
    assert "message_id" in body["detail"]


def test_get_raw_malformed_id_returns_400(db_dsn: str, api_token: str) -> None:
    """Non-integer message_id on the /raw subpath also returns problem+json 400."""
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(
        "/v1/messages/not-a-number/raw",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert r.status_code == 400
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["type"] == "/problems/validation-failed"
    assert "message_id" in body["detail"]


def test_get_message_string_id_works(
    db_dsn: str, api_token: str, db_conn, grant_alice_all_accounts,
) -> None:
    """Path param accepts well-formed digit string and resolves to the same row."""
    mid = _seed_msg(db_conn)
    grant_alice_all_accounts()
    c = TestClient(create_app(db_dsn=db_dsn, searcher=None))
    r = c.get(
        f"/v1/messages/{mid!s}",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    assert r.status_code == 200
    assert r.json()["subject"] == "hello"
