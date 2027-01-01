# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Minimal in-memory IMAP server suitable for sync.py's Protocol surface."""

from __future__ import annotations

import imaplib
import time
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace


@dataclass
class FakeFolder:
    name: str
    delimiter: str = "/"
    flags: tuple[str, ...] = ()
    uidvalidity: int = 1
    # Maps UID -> (raw_bytes, flags_tuple, internal_date | None).
    messages: dict[int, tuple[bytes, tuple[str, ...], datetime | None]] = field(default_factory=dict)

    @property
    def uidnext(self) -> int:
        return (max(self.messages) + 1) if self.messages else 1


class FakeIMAPClient:
    """Implements just enough of the imapclient.IMAPClient surface for sync.py."""

    def __init__(self) -> None:
        self.folders: dict[str, FakeFolder] = {}
        self._selected: FakeFolder | None = None
        self._idle_active: bool = False
        self._idle_pending: list = []
        self._socket = SimpleNamespace(settimeout=lambda seconds: None)
        # Test counters so assertions can verify protocol transitions.
        self.idle_call_count = 0
        self.idle_done_call_count = 0
        # Every search() call — sweeps and single-UID probes alike — so tests
        # can pin how many round trips a sync pass costs (#222A probe skip).
        self.search_call_count = 0
        # --- empty-BODY[] simulation (#222A) ---------------------------------
        # UIDs whose FETCH omits BODY[] although the message is still in the
        # mailbox: a transient server hiccup. The targeted probe finds them.
        self.suppress_body: set[int] = set()
        # UIDs the *sweep* reports but that are no longer in the mailbox: the
        # message was expunged between SEARCH and FETCH. Neither the FETCH nor
        # the targeted probe finds them.
        self.phantom_uids: set[int] = set()
        # imaplib refuses a response line over ``_MAXLINE`` bytes, and a SEARCH
        # reply is one line of UIDs. Modelled as a cap on the result count: a
        # SEARCH answering more raises what imaplib raises.
        self.max_search_results: int | None = None
        # The UIDNEXT SELECT reports, when not the folder's real one: a server
        # whose tail was expunged (higher) or whose answer is stale (lower).
        self.reported_uidnext: int | None = None
        # UID -> how far off its RFC822.SIZE is; Gmail misreports a few.
        self.size_error: dict[int, int] = {}
        # Which UIDs were asked for with their body, and which without.
        self.fetched_bodies: list[int] = []
        self.fetched_without_body: set[int] = set()

    # --- test setup helpers (not part of the IMAP protocol) ------------------

    @classmethod
    def with_folders(cls, names: list[str]) -> 'FakeIMAPClient':
        """Construct a FakeIMAPClient with the named folders already created.

        All folders get empty flags and the standard '/' delimiter.
        """
        client = cls()
        for name in names:
            client.add_folder(name)
        return client

    def add_folder(self, name: str, *, flags: tuple[str, ...] = (), uidvalidity: int = 1) -> FakeFolder:
        f = FakeFolder(name=name, flags=flags, uidvalidity=uidvalidity)
        self.folders[name] = f
        return f

    def append(
        self,
        folder: str,
        raw: bytes,
        flags: tuple[str, ...] = (),
        internal_date: datetime | None = None,
    ) -> int:
        f = self.folders[folder]
        uid = f.uidnext
        f.messages[uid] = (raw, flags, internal_date)
        return uid

    def bump_uidvalidity(self, folder: str) -> None:
        f = self.folders[folder]
        f.uidvalidity += 1

    # --- IMAP protocol surface -----------------------------------------------

    def list_folders(self) -> list[tuple]:
        return [
            (tuple(f.flags), f.delimiter, f.name) for f in self.folders.values()
        ]

    def select_folder(self, folder: str) -> dict:
        self._selected = self.folders[folder]
        return {
            b"UIDVALIDITY": self._selected.uidvalidity,
            b"UIDNEXT": (
                self._selected.uidnext if self.reported_uidnext is None
                else self.reported_uidnext
            ),
            b"EXISTS": len(self._selected.messages),
        }

    def search(self, criteria) -> list[int]:
        """SEARCH over the selected folder.

        The sweep forms sync uses (its "lo:hi" windows and final "lo:*")
        also report `phantom_uids` — modelling a message that was still
        listed when the mailbox was swept but has since been expunged. The
        single-UID form ("N:N"), which sync uses to probe a UID after an
        empty FETCH, reflects current reality and never reports a phantom.
        "ALL" is no longer sent by sync and is kept for direct callers.
        """
        self.search_call_count += 1
        assert self._selected is not None
        hits = self._search(criteria)
        if self.max_search_results is not None and len(hits) > self.max_search_results:
            raise imaplib.IMAP4.error("command: SEARCH => got more than 1000000 bytes")
        return hits

    def _search(self, criteria) -> list[int]:
        if criteria == "ALL" or criteria == ["ALL"]:
            return sorted(set(self._selected.messages) | self.phantom_uids)
        if isinstance(criteria, list) and len(criteria) == 2 and criteria[0] == "UID":
            spec = criteria[1]
            lo_s, _, hi_s = spec.partition(":")
            lo = int(lo_s)
            if hi_s == "*":
                uids = sorted(set(self._selected.messages) | self.phantom_uids)
                hits = [u for u in uids if u >= lo]
                if not hits and uids:
                    # Emulate the IMAP quirk that "N:*" always returns at least one UID.
                    return [max(uids)]
                return hits
            hi = int(hi_s)
            swept = set(self._selected.messages)
            if lo != hi:
                swept |= self.phantom_uids
            return [u for u in sorted(swept) if lo <= u <= hi]
        raise NotImplementedError(f"unsupported search criteria: {criteria!r}")

    def socket(self) -> SimpleNamespace:
        """The session only sets a timeout on it."""
        return self._socket

    # IDLE protocol surface (test-only, deterministic).

    def idle(self) -> None:
        self._idle_active = True
        self.idle_call_count += 1

    def idle_done(self) -> tuple:
        self._idle_active = False
        self.idle_done_call_count += 1
        return ((), ())

    def idle_check(self, timeout: float = 0.0) -> list:
        """Pending responses at once, else [] after `timeout`, like the real one.

        An empty answer before the timeout makes the caller renew the IDLE
        (`localmail.idle_wait`), so this must wait; a test keeps it short by
        patching `idle.HEARTBEAT_SECONDS`.
        """
        if not self._idle_pending:
            time.sleep(timeout)
        responses = list(self._idle_pending)
        self._idle_pending.clear()
        return responses

    def simulate_new_mail(self, count: int = 1) -> None:
        """Queue an EXISTS notification for the next idle_check()."""
        self._idle_pending.append((b"EXISTS", count))

    def fetch(self, uids: list[int], data: list) -> dict:
        assert self._selected is not None
        out: dict[int, dict] = {}
        for uid in uids:
            entry = self._selected.messages.get(int(uid))
            if entry is None:
                continue
            raw, flags, internal_date = entry
            item = {b"FLAGS": flags, b"UID": int(uid), b"INTERNALDATE": internal_date}
            if b"RFC822.SIZE" in data:
                item[b"RFC822.SIZE"] = len(raw) + self.size_error.get(int(uid), 0)
            if b"BODY.PEEK[HEADER.FIELDS (DATE)]" in data:
                item[b"BODY[HEADER.FIELDS (DATE)]"] = b"".join(
                    line for line in raw.splitlines(keepends=True)
                    if line.lower().startswith(b"date:")) + b"\r\n"
            if b"BODY.PEEK[]" not in data:
                self.fetched_without_body.add(int(uid))
                out[int(uid)] = item
                continue
            self.fetched_bodies.append(int(uid))
            if int(uid) not in self.suppress_body:
                item[b"BODY[]"] = raw
            out[int(uid)] = item
        return out
