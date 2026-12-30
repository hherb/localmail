# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Service-layer tests for localmail.api.admin.accounts."""

from contextlib import contextmanager
from pathlib import Path

import keyring
import pytest

from localmail.account_names import NAME_MAX_CHARS
from localmail.api.admin import accounts as svc
from localmail.api.admin.accounts import (
    Account, AccountSummary,
    AccountFieldError, AccountInUse,
    FolderInfo,
    clear_secret, create_account, delete_account, get_account,
    list_accounts, list_syncable_accounts, probe_connection,
    store_password, update_account,
)
from localmail.api.errors import NotFound
from tests._fake_imap import FakeIMAPClient


def _insert_account(conn, *, name, email='x@y.test', method='password',
                    host='imap.example', port=993, oauth_provider=None):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO accounts (name, email_address, auth_method, "
            "imap_host, imap_port, oauth_provider, config) "
            "VALUES (%s, %s, %s, %s, %s, %s, '{}'::jsonb) RETURNING id",
            (name, email, method, host, port, oauth_provider),
        )
        row = cur.fetchone()
        assert row is not None
        return row[0]


def test_account_in_use_is_a_value_error():
    """AccountInUse and AccountFieldError both signal caller-supplied bad
    state, so they share the ValueError parent (#123)."""
    assert issubclass(AccountInUse, ValueError)
    assert issubclass(AccountFieldError, ValueError)


def test_list_accounts_returns_summaries_in_id_order(db_conn):
    id_a = _insert_account(db_conn, name='alpha')
    id_b = _insert_account(db_conn, name='beta')
    summaries = list_accounts(db_conn)
    assert [s.id for s in summaries] == [id_a, id_b]
    assert all(isinstance(s, AccountSummary) for s in summaries)
    assert summaries[0].name == 'alpha'
    assert summaries[0].auth_method == 'password'


def test_get_account_returns_full_record(db_conn):
    aid = _insert_account(db_conn, name='gamma',
                          email='g@example.test', method='oauth2',
                          host='imap.gmail.com', port=993,
                          oauth_provider='gmail')
    acct = get_account(db_conn, aid)
    assert isinstance(acct, Account)
    assert acct.id == aid
    assert acct.name == 'gamma'
    assert acct.email_address == 'g@example.test'
    assert acct.auth_method == 'oauth2'
    assert acct.oauth_provider == 'gmail'
    assert acct.imap_host == 'imap.gmail.com'
    assert acct.imap_port == 993
    assert acct.sync_enabled is True
    assert acct.folder_allow is None
    assert acct.folder_deny is None
    assert acct.folder_deny_flags is None


def test_get_account_missing_raises_not_found(db_conn):
    with pytest.raises(NotFound):
        get_account(db_conn, 9999)


def test_create_account_password_round_trip(db_conn):
    acct = create_account(
        db_conn,
        name='work',
        email_address='work@example.test',
        auth_method='password',
        imap_host='imap.example',
        imap_port=993,
        oauth_provider=None,
        folder_allow=None,
        folder_deny=['Spam'],
        folder_deny_flags=['\\Junk'],
    )
    assert acct.id > 0 and acct.name == 'work'
    assert acct.folder_deny == ['Spam']
    fetched = get_account(db_conn, acct.id)
    assert fetched == acct


def test_create_account_archive_has_null_host(db_conn):
    acct = create_account(
        db_conn,
        name='legacy-2017',
        email_address='archive@local.test',
        auth_method='archive',
        imap_host=None,
        imap_port=None,
        oauth_provider=None,
        folder_allow=None,
        folder_deny=None,
        folder_deny_flags=None,
    )
    assert acct.auth_method == 'archive'
    assert acct.imap_host is None and acct.imap_port is None


def test_create_account_rejects_blank_name(db_conn):
    with pytest.raises(AccountFieldError):
        create_account(
            db_conn,
            name='',
            email_address='x@y.test',
            auth_method='password',
            imap_host='h', imap_port=993,
            oauth_provider=None,
            folder_allow=None, folder_deny=None, folder_deny_flags=None,
        )


def test_create_account_rejects_colon_in_name(db_conn):
    """#217: the name is the keyring username, and `<name>:refresh` is the OAuth
    refresh-token slot — so an account named `gmail:refresh` would let
    store_password clobber the `gmail` account's refresh token."""
    with pytest.raises(AccountFieldError, match="refresh"):
        create_account(
            db_conn,
            name='gmail:refresh',
            email_address='x@y.test',
            auth_method='password',
            imap_host='h', imap_port=993,
            oauth_provider=None,
            folder_allow=None, folder_deny=None, folder_deny_flags=None,
        )


def test_create_account_rejects_overlong_name(db_conn):
    with pytest.raises(AccountFieldError):
        create_account(
            db_conn,
            name='x' * (NAME_MAX_CHARS + 1),
            email_address='x@y.test',
            auth_method='password',
            imap_host='h', imap_port=993,
            oauth_provider=None,
            folder_allow=None, folder_deny=None, folder_deny_flags=None,
        )


def test_create_account_rejects_password_without_host(db_conn):
    with pytest.raises(AccountFieldError):
        create_account(
            db_conn,
            name='x',
            email_address='x@y.test',
            auth_method='password',
            imap_host=None, imap_port=None,
            oauth_provider=None,
            folder_allow=None, folder_deny=None, folder_deny_flags=None,
        )


def test_update_account_changes_folders_and_bumps_updated_at(db_conn):
    aid = _insert_account(db_conn, name='u')
    before = get_account(db_conn, aid)
    updated = update_account(
        db_conn,
        aid,
        folder_deny=['Trash', 'Bin'],
        sync_enabled=False,
    )
    assert updated.folder_deny == ['Trash', 'Bin']
    assert updated.sync_enabled is False
    assert updated.updated_at >= before.updated_at


def test_update_account_missing_raises_not_found(db_conn):
    with pytest.raises(NotFound):
        update_account(db_conn, 9999, sync_enabled=False)


def test_update_account_rejects_changing_auth_method_to_archive_with_host(db_conn):
    aid = _insert_account(db_conn, name='live')
    with pytest.raises(AccountFieldError):
        update_account(db_conn, aid, auth_method='archive')


def test_update_account_violation_raises_field_error(db_conn):
    """If an UPDATE violates accounts_live_requires_host, the service layer
    surfaces AccountFieldError rather than the raw psycopg CheckViolation."""
    aid = _insert_account(db_conn, name='constraint-target')
    with pytest.raises(AccountFieldError):
        update_account(db_conn, aid, imap_host=None)


def test_delete_empty_account_succeeds(db_conn):
    aid = _insert_account(db_conn, name='empty')
    delete_account(db_conn, aid)
    with pytest.raises(NotFound):
        get_account(db_conn, aid)


def test_delete_account_with_messages_refuses_without_force(db_conn):
    aid = _insert_account(db_conn, name='busy')
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO messages (account_id, raw_bytes, raw_sha256, "
            "size_bytes, headers, attachments) "
            "VALUES (%s, %s, %s, %s, '{}'::jsonb, '[]'::jsonb)",
            (aid, b'x', b'a'*32, 1))
    with pytest.raises(AccountInUse):
        delete_account(db_conn, aid)


def test_delete_account_with_messages_force_cascades(db_conn):
    aid = _insert_account(db_conn, name='busy2')
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO messages (account_id, raw_bytes, raw_sha256, "
            "size_bytes, headers, attachments) "
            "VALUES (%s, %s, %s, %s, '{}'::jsonb, '[]'::jsonb)",
            (aid, b'x', b'b'*32, 1))
    delete_account(db_conn, aid, force=True)
    with pytest.raises(NotFound):
        get_account(db_conn, aid)


def test_store_password_writes_keyring(db_conn):
    aid = _insert_account(db_conn, name='kring')
    acct = get_account(db_conn, aid)
    store_password(acct, 'sekret')
    assert keyring.get_password('localmail', 'kring') == 'sekret'


def test_clear_secret_removes_keyring_entries(db_conn):
    aid = _insert_account(db_conn, name='kring2')
    acct = get_account(db_conn, aid)
    store_password(acct, 'sekret')
    keyring.set_password('localmail', 'kring2:refresh', 'refr')
    clear_secret(acct)
    assert keyring.get_password('localmail', 'kring2') is None
    assert keyring.get_password('localmail', 'kring2:refresh') is None


def test_clear_secret_tolerates_missing_keyring_entries(db_conn):
    aid = _insert_account(db_conn, name='kring3')
    acct = get_account(db_conn, aid)
    clear_secret(acct)  # no-op, no raise


def test_probe_connection_returns_folder_list(db_conn, monkeypatch):
    aid = _insert_account(db_conn, name='tc')

    fake = FakeIMAPClient.with_folders(['INBOX', '[Gmail]/All Mail', 'Sent'])

    @contextmanager
    def fake_open_connection(account, *, gmail_client_secrets=None):
        yield fake

    monkeypatch.setattr(
        'localmail.api.admin.accounts._open_imap_connection',
        fake_open_connection,
    )
    folders = probe_connection(db_conn, aid)
    assert [f.name for f in folders] == ['INBOX', '[Gmail]/All Mail', 'Sent']
    assert all(isinstance(f, FolderInfo) for f in folders)


def test_probe_connection_archive_raises_field_error(db_conn):
    aid = _insert_account(db_conn, name='arch-probe', method='archive',
                          host=None, port=None)
    with pytest.raises(AccountFieldError):
        probe_connection(db_conn, aid)


def test_probe_connection_oauth2_raises_field_error(db_conn):
    """Until Sub-plan 2A.2 wires Gmail credentials, oauth2 probes are
    short-circuited at the service layer so the HTTP route can translate
    to a clean 400 rather than a confusing 500."""
    aid = _insert_account(db_conn, name='gm-probe', method='oauth2',
                          host='imap.gmail.com', port=993,
                          oauth_provider='gmail')
    with pytest.raises(AccountFieldError):
        probe_connection(db_conn, aid)


def test_create_account_rejects_blank_email(db_conn):
    with pytest.raises(AccountFieldError):
        create_account(
            db_conn, name='blank-email', email_address='   ',
            auth_method='password',
            imap_host='h', imap_port=993,
            oauth_provider=None,
            folder_allow=None, folder_deny=None, folder_deny_flags=None,
        )


def test_create_account_rejects_email_without_at(db_conn):
    with pytest.raises(AccountFieldError):
        create_account(
            db_conn, name='bad-email', email_address='nope',
            auth_method='password',
            imap_host='h', imap_port=993,
            oauth_provider=None,
            folder_allow=None, folder_deny=None, folder_deny_flags=None,
        )


def test_update_archive_to_password_without_host_raises_field_error(db_conn):
    """archive → live transition must require host at the service layer
    (DB CHECK is the second line of defense, not the first)."""
    aid = _insert_account(db_conn, name='arch2live', method='archive',
                          host=None, port=None)
    with pytest.raises(AccountFieldError):
        update_account(db_conn, aid, auth_method='password')


def test_update_password_to_oauth2_without_provider_raises_field_error(db_conn):
    """password → oauth2 transition without setting oauth_provider must
    fail at the service layer (DB has no CHECK to catch this)."""
    aid = _insert_account(db_conn, name='pw2oauth', method='password')
    with pytest.raises(AccountFieldError):
        update_account(db_conn, aid, auth_method='oauth2')


def test_update_email_rejects_blank(db_conn):
    aid = _insert_account(db_conn, name='blank-update')
    with pytest.raises(AccountFieldError):
        update_account(db_conn, aid, email_address='')


def test_get_account_by_name_returns_row(db_conn):
    from localmail.api.admin.accounts import get_account_by_name
    created = create_account(
        db_conn, name="work-by-name", email_address="w@example.com",
        auth_method="password", imap_host="imap.example.com", imap_port=993,
        oauth_provider=None, folder_allow=None, folder_deny=None,
        folder_deny_flags=None,
    )
    got = get_account_by_name(db_conn, "work-by-name")
    assert got is not None
    assert got.id == created.id
    assert got.name == "work-by-name"


def test_get_account_by_name_missing_returns_none(db_conn):
    from localmail.api.admin.accounts import get_account_by_name
    assert get_account_by_name(db_conn, "nope") is None


def test_list_syncable_accounts_excludes_archive_and_disabled(db_conn):
    pw = _insert_account(db_conn, name='pw')
    oauth = _insert_account(db_conn, name='oauth', method='oauth2',
                            host='imap.gmail.com', oauth_provider='gmail')
    # archive: check constraint requires NULL host/port
    _insert_account(db_conn, name='arch', method='archive', host=None, port=None)
    off = _insert_account(db_conn, name='off')
    update_account(db_conn, off, sync_enabled=False)
    db_conn.commit()

    rows = list_syncable_accounts(db_conn)

    assert [r.name for r in rows] == ['pw', 'oauth']
    assert [r.id for r in rows] == [pw, oauth]
    assert all(isinstance(r, Account) for r in rows)


def test_touch_account_updated_at_bumps_timestamp(db_conn):
    from localmail.api.admin.accounts import get_account, touch_account_updated_at
    acct = create_account(
        db_conn, name="touch-me", email_address="t@example.com",
        auth_method="password", imap_host="imap.example.com", imap_port=993,
        oauth_provider=None, folder_allow=None, folder_deny=None,
        folder_deny_flags=None,
    )
    db_conn.commit()
    before = get_account(db_conn, acct.id).updated_at
    touch_account_updated_at(db_conn, acct.id)
    db_conn.commit()
    after = get_account(db_conn, acct.id).updated_at
    assert after > before


def test_touch_account_updated_at_unknown_id_raises(db_conn):
    from localmail.api.admin.accounts import touch_account_updated_at
    from localmail.api.errors import NotFound
    with pytest.raises(NotFound):
        touch_account_updated_at(db_conn, 999999)


# ---------- probe_connection oauth2 tests ----------


def _make_oauth_account(db_conn) -> int:
    acct = svc.create_account(
        db_conn,
        name="g", email_address="g@gmail.com", auth_method="oauth2",
        imap_host="imap.gmail.com", imap_port=993, oauth_provider="gmail",
        folder_allow=None, folder_deny=None, folder_deny_flags=None,
    )
    return acct.id


class _FakeClient:
    def list_folders(self):
        return [((rb"\HasNoChildren",), b"/", "INBOX"),
                ((rb"\Junk",), b"/", "[Gmail]/Spam")]


def test_probe_connection_oauth2_lists_folders(db_conn, monkeypatch):
    aid = _make_oauth_account(db_conn)

    @contextmanager
    def fake_open(account, *, gmail_client_secrets=None):
        assert account.auth_method == "oauth2"
        assert gmail_client_secrets == Path("/tmp/secrets.json")
        yield _FakeClient()

    monkeypatch.setattr(svc, "_open_imap_connection", fake_open)
    folders = svc.probe_connection(
        db_conn, aid, gmail_client_secrets=Path("/tmp/secrets.json")
    )
    names = [f.name for f in folders]
    assert names == ["INBOX", "[Gmail]/Spam"]


def test_probe_connection_oauth2_missing_token_is_field_error(db_conn, monkeypatch):
    aid = _make_oauth_account(db_conn)

    @contextmanager
    def fake_open(account, *, gmail_client_secrets=None):
        raise RuntimeError("no OAuth refresh token stored for 'g'; run oauth-login")
        yield  # pragma: no cover

    monkeypatch.setattr(svc, "_open_imap_connection", fake_open)
    with pytest.raises(svc.AccountFieldError):
        svc.probe_connection(
            db_conn, aid, gmail_client_secrets=Path("/tmp/secrets.json")
        )


def test_probe_connection_archive_still_refused(db_conn):
    acct = svc.create_account(
        db_conn, name="arch", email_address="a@x.org", auth_method="archive",
        imap_host=None, imap_port=None, oauth_provider=None,
        folder_allow=None, folder_deny=None, folder_deny_flags=None,
    )
    with pytest.raises(svc.AccountFieldError):
        svc.probe_connection(db_conn, acct.id)


# --- other addresses this person sends from -----------------------------------

def _live(conn, **kw):
    return create_account(
        conn, name='mine', email_address='me@example.org',
        auth_method='password', imap_host='h', imap_port=993,
        oauth_provider=None, folder_allow=None, folder_deny=None,
        folder_deny_flags=None, **kw)


def test_other_addresses_are_stored_updated_and_cleared(db_conn):
    acct = _live(db_conn, other_addresses=['old@example.net'])
    assert acct.other_addresses == ['old@example.net']
    acct = update_account(db_conn, acct.id, other_addresses=['a@b.c', 'd@e.f'])
    assert acct.other_addresses == ['a@b.c', 'd@e.f']
    assert update_account(db_conn, acct.id, imap_host='h2').other_addresses == [
        'a@b.c', 'd@e.f']
    assert update_account(
        db_conn, acct.id, other_addresses=None).other_addresses is None


@pytest.mark.parametrize('bad', ['', '   ', 'example.net'])
def test_an_other_address_that_is_no_address_is_refused(db_conn, bad):
    with pytest.raises(AccountFieldError, match='other_addresses'):
        _live(db_conn, other_addresses=['ok@example.net', bad])
    acct = _live(db_conn)
    with pytest.raises(AccountFieldError, match='other_addresses'):
        update_account(db_conn, acct.id, other_addresses=[bad])
