# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Parse a free-text-plus-operators search query into a typed shape.

Supported operators (all optional, in any order, anywhere in the query):
    from:STR / from:"STR"     to:STR / to:"STR"
    subject:STR               label:STR
    attachment_name:STR       (a substring of any attachment's file name)
    from_me:true / from_me:false   (mail the user sent, or the rest; #493)
    account:NAME              folder:STR / folder:"STR"
    after:YYYY-MM-DD          before:YYYY-MM-DD
    has:attachment / has:no-attachment

Anything not matched by an operator becomes free-text (joined with spaces,
preserved in encounter order). The free text keeps web-search syntax for the
lexical arms (#419): ``"quoted phrase"``, ``OR`` (any case), ``-excluded``.
A dash in front of an operator that takes text leaves that mail out:
``-from:STR``, and so on for ``to``, ``subject``, ``label``, ``account``,
``folder``, ``attachment_name`` and ``lang`` (#498). In front of ``after:``,
``before:``, ``has:``, ``account_id:``, ``folder_id:`` or ``from_me:`` it is
refused (#496).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from localmail.search.text_filters import (
    EXCLUDABLE_OPERATORS,
    MAX_EXCLUSIONS,
    Exclusion,
)


class QueryParseError(ValueError):
    """Raised when an operator value can't be parsed (e.g. malformed date)."""


@dataclass(frozen=True)
class SearchFilters:
    account_names: list[str] = field(default_factory=list)
    accounts: list[int] | None = None  # resolved by Searcher from account_names
    account_ids: list[int] | None = None  # set directly from the API layer; bypasses name resolution
    folders: list[str] | None = None
    folder_ids: list[int] | None = None  # mailbox PKs from the API layer
    from_substr: str | None = None
    to_substr: str | None = None
    subject_substr: str | None = None
    after: date | None = None
    before: date | None = None
    has_attachment: bool | None = None
    label: str | None = None
    languages: list[str] | None = None
    attachment_name_substr: str | None = None
    #: ``-from:alice`` and the like: mail each names is left out (#498).
    excluded: tuple[Exclusion, ...] = ()
    #: Keep only mail the user sent (``True``) or only the rest (``False``).
    #: The rule is ``sender_identity.FROM_ME_SQL`` (#493).
    from_me: bool | None = None
    #: The address keys that count as "me", resolved by the Searcher from the
    #: caller's access list (``sender_identity.fetch_my_addresses``). ``None``
    #: until then. Read by the ``from_me`` filter and by every hit's flag.
    my_addresses: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ParsedQuery:
    free_text: str
    rewritten_text: str | None = None
    expansion_terms: list[str] = field(default_factory=list)
    filters: SearchFilters = field(default_factory=SearchFilters)

    @property
    def semantic_text(self) -> str:
        return semantic_text(self.free_text)

    @property
    def excluded_text(self) -> str:
        return excluded_text(self.free_text)


def _is_or(raw: str) -> bool:
    # websearch_to_tsquery reads `or` in any case as the operator.
    return raw.lower() == "or"


def _is_exclusion(raw: str) -> bool:
    # `--foo` is a double negation to websearch_to_tsquery, i.e. requires foo.
    return raw.startswith("-") and not raw.startswith("--")


def semantic_text(free_text: str) -> str:
    """``free_text`` without its web-search syntax, for the embedding,
    reranker, snippet and rankability: quotes dropped, ``OR`` (any case) and
    ``-excluded`` words removed — embedding an excluded word would pull
    toward it (#419). Empty means there is no positive term to rank against.
    """
    return " ".join(
        text for text, raw in _tokenize(free_text)
        if text and not _is_or(raw) and not _is_exclusion(raw)
    )


def excluded_text(free_text: str) -> str:
    """The ``-word`` / ``-"phrase"`` tokens of ``free_text``, as websearch
    syntax, for the message-level exclusion every retrieval path applies —
    the vector arms match no words, so a lexical ``!word`` alone excludes
    nothing from them (#419).

    An exclusion next to an ``OR`` is left out: ``a -b OR c`` is
    ``(a & !b) | c`` to Postgres, and excluding ``b`` outright would drop
    the ``c`` matches that contain it. So is one with no word in it (``-"``,
    ``-!``): its tsquery is empty, and ``@@`` an empty tsquery matches
    nothing, which would exclude every message.
    """
    tokens = _tokenize(free_text)
    raws = [raw for _, raw in tokens]
    return " ".join(
        raw for i, (text, raw) in enumerate(tokens)
        if _is_exclusion(raw) and any(c.isalnum() for c in text)
        and not (i > 0 and _is_or(raws[i - 1]))
        and not (i + 1 < len(raws) and _is_or(raws[i + 1]))
    )


@dataclass(frozen=True)
class TermGroup:
    """One OR-ed alternative of the free text: every ``required`` term must
    match and no ``excluded`` term may. Terms are tokens as typed (a word,
    or a ``"phrase"`` with its quotes), without their leading dashes."""
    required: tuple[str, ...]
    excluded: tuple[str, ...]


def term_groups(free_text: str) -> list[TermGroup]:
    """``free_text`` as the groups ``websearch_to_tsquery`` reads it into:
    ``a b OR c -d`` is ``(a & b) | (c & !d)``, so two groups (#475).

    For a matcher that cannot hand Postgres the whole query at once: the
    attachment-text match tests each term against a document's chunks
    separately, so it needs the query's structure, not just its text.

    The rules are Postgres' own, checked on 18.4 and pinned against it by a
    differential test. An ``or`` (any case) is the operator only when an
    operand precedes it since the last operator and a token follows it;
    otherwise it is a word (``or a``, ``a or``, the second one in ``a or or
    b``). Any other token is an operand, even one with no word in it
    (``...``), which then adds no term. Each leading dash negates once, so
    ``--a`` requires ``a``. A group left with no term is not returned.

    Known imprecision: an ``or`` glued to what follows (``or"b"``) is an
    operator to Postgres and one word-token here.
    """
    tokens = _tokenize(free_text)
    groups: list[TermGroup] = []
    required: list[str] = []
    excluded: list[str] = []
    operand_seen = False  # since the last operator

    def close_group() -> None:
        if required or excluded:
            groups.append(TermGroup(tuple(required), tuple(excluded)))
        required.clear()
        excluded.clear()

    last = len(tokens) - 1
    for i, (text, raw) in enumerate(tokens):
        if _is_or(raw) and operand_seen and i < last:
            close_group()
            operand_seen = False
            continue
        operand_seen = True
        term = raw.lstrip("-")
        if not any(c.isalnum() for c in text):
            continue
        dashes = len(raw) - len(term)
        (excluded if dashes % 2 else required).append(term)
    close_group()
    return groups


_OPERATORS = {
    "from", "to", "subject", "after", "before", "has", "label",
    "account", "folder", "account_id", "folder_id", "lang",
    "attachment_name", "from_me",
}


def quoted_filter_value(value: object) -> str | None:
    """Wrap an operator value in ``"`` so ``_tokenize`` reads it as one token.

    The DSL has no escape syntax, so embedded ``"`` are stripped (one would
    break out of the quotes and inject operators, or swallow what follows)
    and newlines become spaces. Returns ``None`` when nothing is left: a
    composer must refuse that, since ``key:""`` parses as the free-text token
    ``key:`` and the filter would vanish. Shared by the HTTP/MCP composer and
    the CLI's (#374), so the two cannot quote differently.
    """
    s = str(value).replace('"', "").replace("\n", " ").replace("\r", " ")
    return f'"{s}"' if s else None


def _tokenize(s: str) -> list[tuple[str, str]]:
    """Whitespace-split, but keep double-quoted strings intact.

    Each token comes back twice: with its quote characters stripped (what an
    operator value is read from), and with its ``"`` delimiters kept (what
    free text is built from, so a phrase reaches ``websearch_to_tsquery``
    as one, #419). ``'`` is literal text, not a quote (#373): as a quote it
    was dropped, so ``O'Brien`` became ``OBrien``, which no tsvector holds
    (``'o' 'brien'``). The GUI's tokenizer makes the same call.

    An unclosed quote runs to the end of the string: anything after an open
    quote is swallowed into its last token. A composer appending tokens after
    untrusted text must account for that (#367, and #374 for the CLI's).
    """
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    raw: list[str] = []
    quoted = False
    for ch in s:
        if quoted:
            if ch == '"':
                quoted = False
                raw.append(ch)
            else:
                buf.append(ch)
                raw.append(ch)
        elif ch == '"':
            quoted = True
            raw.append(ch)
        elif ch.isspace():
            if buf:
                out.append(("".join(buf), "".join(raw)))
            buf, raw = [], []
        else:
            buf.append(ch)
            raw.append(ch)
    if buf:
        out.append(("".join(buf), "".join(raw)))
    return out


#: Operators whose value has a fixed shape, so no ordinary text spells one:
#: an empty or unparsable value is refused rather than kept as free text
#: (#378). The text operators (``from:``, ``subject:``, …) are left out on
#: purpose: ``subject: meeting`` and ``reply to: bob`` are ordinary queries.
_FIXED_SHAPE_OPERATORS = frozenset(
    {"after", "before", "has", "account_id", "folder_id", "from_me"})


def _parse_language(value: str) -> str:
    normalized = value.strip().lower()
    if not normalized:
        raise QueryParseError("lang: empty value not allowed")
    return normalized


def is_language_code(value: str) -> bool:
    """Whether ``value`` could be in ``messages.body_lang`` (ISO 639-1)."""
    return len(value) == 2 and value.isascii() and value.isalpha()


def _parse_id(value: str, field_name: str) -> int:
    # ASCII digits only, like the wire's parse_int_id: bare int() also takes
    # " 7", "+7", "-1", "1_0" and non-ASCII digits such as "\u0663".
    try:
        if value.isascii() and value.isdigit():
            return int(value)
    except ValueError:  # past Python's int() digit limit
        pass
    raise QueryParseError(f"{field_name}: expected an integer id, got {value!r}")


def _parse_date(value: str, field_name: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise QueryParseError(f"{field_name}: expected YYYY-MM-DD, got {value!r}") from exc


#: ``has:`` values and what each sets ``SearchFilters.has_attachment`` to.
_HAS_VALUES: dict[str, bool] = {"attachment": True, "no-attachment": False}

#: ``from_me:`` values and what each sets ``SearchFilters.from_me`` to (#493).
_FROM_ME_VALUES: dict[str, bool] = {"true": True, "false": False}


def _parse_flag(
    op: str, values: dict[str, bool], value: str, current: bool | None,
) -> bool:
    """Resolve one two-valued operator token (``has:``, ``from_me:``) against
    any earlier one in the same query.

    An unrecognised value used to vanish from the query entirely — not a
    filter, and not free text either — so ``has:attachments`` searched the
    whole archive with a 200 (#364). A contradiction is refused rather than
    letting the last token win, which would be the same silence one step
    removed.
    """
    key = value.lower()
    if key not in values:
        expected = " or ".join(repr(v) for v in values)
        raise QueryParseError(f"{op}: expected {expected}, got {value!r}")
    wanted = values[key]
    if current is not None and current != wanted:
        both = " and ".join(repr(v) for v in values)
        raise QueryParseError(f"{op}: {both} contradict each other")
    return wanted


#: The two-valued operators and their value tables. Only these have an
#: opposite a refusal can name.
_FLAG_VALUES: dict[str, dict[str, bool]] = {
    "has": _HAS_VALUES, "from_me": _FROM_ME_VALUES}

#: Written before a free-text term, this excludes it (``_is_exclusion``).
_NEGATION = "-"


def _negation_refusal(op: str, value: str) -> str:
    """The message for ``-<op>:<value>``: the operator, and for a two-valued
    one the form that says what the dash was meant to (#496)."""
    refusal = f"{op}: cannot be negated with a leading {_NEGATION!r}"
    values = _FLAG_VALUES.get(op)
    if values is None:
        return refusal
    # An unknown or empty value sets neither, so both forms are named.
    negated = values.get(value.lower())
    forms = [f"{op}:{v}" for v, sets in values.items() if sets is not negated]
    return f"{refusal}; write {' or '.join(forms)}"


def _parse_negated(tok: str, raw: str) -> Exclusion | None:
    """Read ``-op:value``: an exclusion, a refusal, or ``None`` when the
    token is not a negated operator.

    An operator that takes text excludes (#498). One with a fixed shape is
    refused (#496), and so is a text one behind two dashes, which websearch
    reads as *requiring* the word. As free text any of them is split at the
    colon by ``websearch_to_tsquery`` (``!'from' & 'alice'``), so the word to
    exclude is required, with a 200, where a filter is to be honoured or
    refused (#364, #378).

    Only dashes outside quotes negate: ``"-from:alice"`` is a phrase, and
    ``-"-from:alice"`` excludes that phrase. An empty value is refused, unlike
    ``subject: meeting`` (#378), which as text still asks for roughly the
    right mail: ``-from: alice`` as text requires "alice". So is a language no
    message can have: ``-lang:german`` would exclude nothing, unseen, where
    ``lang:german`` visibly finds nothing.
    """
    dashes = len(raw) - len(raw.lstrip(_NEGATION))
    op, sep, value = tok[dashes:].partition(":")
    op = op.lower()
    if not dashes or not sep:
        return None
    if op in _FIXED_SHAPE_OPERATORS:
        raise QueryParseError(_negation_refusal(op, value))
    if op not in EXCLUDABLE_OPERATORS:
        return None
    if not value.strip():
        raise QueryParseError(
            f"{op}: empty value not allowed after a leading {_NEGATION!r};"
            f" write {_NEGATION}{op}:VALUE without a space")
    if op == "lang":
        value = _parse_language(value)
        if not is_language_code(value):
            raise QueryParseError(
                f"lang: expected a two-letter code such as 'de', got {value!r}")
    if dashes > 1:
        raise QueryParseError(
            f"{op}: more than one leading {_NEGATION!r} does not exclude;"
            f" write {_NEGATION}{op}:{value}")
    return Exclusion(op, value)


def _reject_or_beside_exclusion(
    left: Exclusion | str | None, right: Exclusion | str,
) -> None:
    """Refuse ``OR`` next to an exclusion, given two neighbouring tokens.

    An exclusion holds for the whole query, so it cannot be one alternative of
    an ``OR``; and once it is lifted out, the ``OR`` left behind is a word the
    mail must contain. The positive operators still do that (#500).
    """
    for one, other in ((left, right), (right, left)):
        if isinstance(one, Exclusion) and isinstance(other, str) and _is_or(other):
            raise QueryParseError(
                f"{one.op}: {_NEGATION}{one.op}: applies to the whole query and"
                " cannot be joined with OR; to search for the word, quote it:"
                ' "or"')


def _reject_unstorable(tok: str) -> None:
    """Refuse a token Postgres cannot take as text, naming its operator (#377).

    Two shapes, one outcome. Postgres ``TEXT`` cannot hold a NUL, so psycopg
    raises ``DataError``; and a lone surrogate (JSON ``"\\ud800"`` decodes to
    one) is not encodable as UTF-8, so psycopg raises ``UnicodeEncodeError``.
    Neither is an ``APIError``, so each was an unhandled 500 on HTTP and, on
    MCP, FastMCP's generic ``ToolError`` carrying psycopg's raw text.

    Refused, not stripped with ``pgtext.strip_nuls``: a stripped query is a
    different question answered as if it were the one asked (#364). Every
    character lands in some token, since the tokenizer drops only whitespace
    and quote characters.
    """
    if "\x00" in tok:
        problem = "a NUL character (U+0000)"
    else:
        try:
            tok.encode("utf-8")
            return
        except UnicodeEncodeError as exc:
            problem = f"a lone surrogate (U+{ord(tok[exc.start]):04X})"
    op = tok.partition(":")[0].lower().lstrip(_NEGATION) if ":" in tok else ""
    field_name = op if op in _OPERATORS else "query"
    raise QueryParseError(f"{field_name}: contains {problem}, which cannot be searched")


def parse_query(query: str) -> ParsedQuery:
    """Decompose a query string into free text + structured filters.

    Raises ``QueryParseError`` for a malformed date or id, an empty ``lang:``
    or fixed-shape operator (``_FIXED_SHAPE_OPERATORS``), a fixed-shape
    operator negated with a leading dash, a text one negated with two or with
    no value, a negated ``lang:`` that is no language code, an exclusion next
    to an ``OR``, more than ``MAX_EXCLUSIONS`` exclusions, an unknown or
    contradictory ``has:`` or ``from_me:``, and a NUL or lone surrogate
    anywhere in the query. An empty text operator (``subject:``) stays free
    text.
    """
    free_parts: list[str] = []
    f_account_names: list[str] = []
    f_folders: list[str] = []
    f_account_ids: list[int] = []
    f_folder_ids: list[int] = []
    f_from = f_to = f_subject = f_label = f_attachment_name = None
    f_after = f_before = None
    f_has_attachment: bool | None = None
    f_from_me: bool | None = None
    f_languages: list[str] = []
    f_excluded: list[Exclusion] = []
    previous: Exclusion | str | None = None

    for tok, raw in _tokenize(query):
        _reject_unstorable(tok)
        exclusion = _parse_negated(tok, raw)
        _reject_or_beside_exclusion(previous, exclusion or raw)
        previous = exclusion or raw
        if exclusion is not None:
            if len(f_excluded) == MAX_EXCLUSIONS:
                raise QueryParseError(
                    f"query: at most {MAX_EXCLUSIONS} exclusions such as"
                    " -from: are allowed")
            f_excluded.append(exclusion)
            continue
        if ":" in tok:
            op, _, value = tok.partition(":")
            op_l = op.lower()
            if op_l == "lang":
                f_languages.append(_parse_language(value))
                continue
            if op_l in _FIXED_SHAPE_OPERATORS and not value:
                raise QueryParseError(f"{op_l}: empty value not allowed")
            if op_l in _OPERATORS and value:
                if op_l == "from":
                    f_from = value
                elif op_l == "to":
                    f_to = value
                elif op_l == "subject":
                    f_subject = value
                elif op_l == "label":
                    f_label = value
                elif op_l == "attachment_name":
                    f_attachment_name = value
                elif op_l == "account":
                    f_account_names.append(value)
                elif op_l == "folder":
                    f_folders.append(value)
                elif op_l == "account_id":
                    f_account_ids.append(_parse_id(value, op_l))
                elif op_l == "folder_id":
                    f_folder_ids.append(_parse_id(value, op_l))
                elif op_l == "after":
                    f_after = _parse_date(value, "after")
                elif op_l == "before":
                    f_before = _parse_date(value, "before")
                elif op_l == "has":
                    f_has_attachment = _parse_flag(
                        op_l, _FLAG_VALUES[op_l], value, f_has_attachment)
                elif op_l == "from_me":
                    f_from_me = _parse_flag(
                        op_l, _FLAG_VALUES[op_l], value, f_from_me)
                continue
        # A spaced dash is a separator ("Order confirmation - Qantas"), but
        # websearch_to_tsquery reads it as negating the next word (#419).
        if raw.strip("-"):
            free_parts.append(raw)

    filters = SearchFilters(
        account_names=f_account_names,
        folders=f_folders or None,
        account_ids=f_account_ids or None,
        folder_ids=f_folder_ids or None,
        from_substr=f_from,
        to_substr=f_to,
        subject_substr=f_subject,
        after=f_after,
        before=f_before,
        has_attachment=f_has_attachment,
        label=f_label,
        languages=f_languages or None,
        attachment_name_substr=f_attachment_name,
        excluded=tuple(f_excluded),
        from_me=f_from_me,
    )
    return ParsedQuery(free_text=" ".join(free_parts), filters=filters)
