# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Structured filter values as query tokens, each one token whatever it holds.

``api.search.build_query_string`` puts filter tokens ahead of the caller's
free text, which is only safe while no value can end its token early or
swallow what follows (#367).
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from localmail.api.errors import ValidationFailed
from localmail.search.query import is_language_code, quoted_filter_value

#: Structured filters that leave mail out, and the operator each negates
#: (#498). One per text filter that has a structured form; a label, account
#: or folder *name* is reachable only from the query, negated or not.
EXCLUSION_FILTERS: dict[str, str] = {
    "not_from": "from",
    "not_to": "to",
    "not_subject": "subject",
    "not_attachment_name": "attachment_name",
    "not_lang": "lang",
}


def quote_value(v: Any, key: str) -> str:
    """Wrap a free-form filter value in double quotes so the DSL tokenizer
    treats it as a single token.

    Without this, a value like 'alice OR account:other' would tokenize into
    three tokens and inject an extra `account:` operator, bypassing the
    requested scope. Embedded quotes and newlines have no useful meaning for
    substring filters and are stripped — the DSL has no escape syntax.

    A value with nothing left after stripping is refused: `key:""` parses as
    the free-text token `key:`, so the filter would vanish and a filter-only
    request would become a text search.
    """
    quoted = quoted_filter_value(v)
    if quoted is None:
        raise ValidationFailed(f"{key}: value is empty once its quotes are removed")
    return quoted


def language_code(value: Any, key: str) -> str:
    """A language code as its unquoted token text, or a refusal naming ``key``."""
    s = str(value).strip().lower()
    if not s:
        raise ValidationFailed(f"{key}: empty value not allowed")
    # Emitted unquoted, so whitespace or a quote here re-tokenizes the
    # composed query: `en has:no-attachment` injected a filter, and `en"`
    # would open a quote swallowing every token after it — the `has:` filter
    # and the free text alike. `'` is no quote since #373, but no language
    # code holds one either.
    if any(ch.isspace() or ch in "\"'" for ch in s):
        raise ValidationFailed(
            f"{key}: expected a language code such as 'en', got {value!r}")
    return s


def exclusion_tokens(filters: Mapping[str, Any]) -> list[str]:
    """``-op:value`` for every value of every ``not_…`` filter present.

    ``None`` and an empty list exclude nothing. An empty string is refused:
    for ``from``, ``to``, ``subject`` and ``attachment_name`` it is an absent
    filter for the sake of older clients, and these keys have none.
    """
    tokens: list[str] = []
    for key, op in EXCLUSION_FILTERS.items():
        given = filters.get(key)
        if given is None:
            continue
        for value in given if isinstance(given, list) else [given]:
            if not isinstance(value, str):
                raise ValidationFailed(
                    f"{key}: expected a string or a list of strings, got {value!r}")
            if not value.replace('"', "").strip():
                raise ValidationFailed(f"{key}: empty value not allowed")
            text = (language_code(value, key) if op == "lang"
                    else quote_value(value, key))
            if op == "lang" and not is_language_code(text):
                raise ValidationFailed(
                    f"{key}: expected a two-letter code such as 'de', got {value!r}")
            tokens.append(f"-{op}:{text}")
    return tokens
