# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""How Postgres is asked to plan a retrieval statement (#475).

Two settings, both from measurements on a copy of the DGX archive (40k
messages, 33k attachment chunks). They live together so that the arms, the
date walk and the walk's snippet lookup cannot differ.
"""
from __future__ import annotations

import psycopg

#: Retrieval statements are planned for the words they carry, never
#: prepared. psycopg prepares a statement after its fifth run on a
#: connection, and Postgres then moves it to a generic plan, which cannot
#: know how common a word is: the date walk for a two-word query took
#: 150 ms for ten runs and 7 s from the eleventh.
PREPARE_RETRIEVAL = False

#: No JIT compilation inside a retrieval transaction. The planner's
#: estimate of how many messages carry a document is far too high (403 a
#: document, where 1.4 is real), so a statement that runs in 20 ms is costed
#: past ``jit_above_cost``: 158 ms of compilation ahead of 22 ms of work.
#: ``SET LOCAL``, so it ends with the transaction.
RETRIEVAL_SETTINGS_SQL = "SET LOCAL jit = off"


def apply_retrieval_settings(conn: psycopg.Connection) -> None:
    """Run once at the start of a retrieval transaction on ``conn``."""
    conn.execute(RETRIEVAL_SETTINGS_SQL)
