# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""FastMCP server exposing five ACL-scoped localmail tools.

Each tool resolves the authenticated user from the request's access token
(minted by `LocalmailTokenVerifier`), derives that user's allowed account ids,
and delegates to the transport-free tool bodies in `localmail.mcp.tools`.
Domain errors are mapped to `ToolError` so the agent sees a clean message
instead of a stack trace. An argument a tool does not declare is refused by
name (`StrictFastMCP`).
"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import OAuthAuthorizationServerProvider
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from psycopg_pool import ConnectionPool
from pydantic import AnyHttpUrl, Field, StrictBool

from localmail.api.acl import allowed_account_ids
from localmail.api.errors import NotFound, SearchCursorExpired, ValidationFailed
from localmail.api.ids import parse_int_id
from localmail.api.search_response import SearchResponse
from localmail.config import McpConfig
from localmail.header_block import HeaderMode
import localmail.mcp.tools as tools
from localmail.mcp.auth import LocalmailTokenVerifier, user_id_from_access_token
from localmail.mcp.discovery import accepted_resources_for, mcp_resource_url
from localmail.mcp.strict_tools import StrictFastMCP
from localmail.search.searcher import Searcher
from localmail.search.sort_axes import SortMode, SortOrder

SERVER_NAME = "localmail"


def _current_user_id() -> int:
    """The localmail user id for the in-flight MCP request.

    Raises `ToolError` outside an authenticated request (no access token).
    """
    access_token = get_access_token()
    if access_token is None:
        raise ToolError("not authenticated")
    try:
        return user_id_from_access_token(access_token)
    except ValueError as exc:
        raise ToolError("not authenticated") from exc


def _build_filters(
    *,
    account_ids: list[str] | None,
    folder_ids: list[str] | None,
    date_from: str | None,
    date_to: str | None,
    from_addr: str | None,
    to: str | None,
    subject: str | None,
    attachment_name: str | None,
    has_attachment: bool | None,
    lang: str | list[str] | None,
    from_me: bool | None,
    **exclusions: str | list[str] | None,
) -> dict[str, Any]:
    """Compose the filter dict `tool_search` forwards to `run_search`.

    Keys align with `api.search._filter_tokens`; `from_addr` maps to the DSL
    `from` key. `exclusions` are the `not_…` filters, already under their own
    keys (#498). None values are dropped so absent filters don't tokenize.
    """
    raw: dict[str, Any] = {
        "account_ids": account_ids,
        "folder_ids": folder_ids,
        "date_from": date_from,
        "date_to": date_to,
        "from": from_addr,
        "to": to,
        "subject": subject,
        "attachment_name": attachment_name,
        "has_attachment": has_attachment,
        "lang": lang,
        "from_me": from_me,
        **exclusions,
    }
    return {k: v for k, v in raw.items() if v is not None}


def build_mcp_server(
    pool: ConnectionPool,
    *,
    searcher: Searcher | None,
    config: McpConfig,
    auth_server_provider: OAuthAuthorizationServerProvider | None = None,
) -> FastMCP:
    """Construct the FastMCP server with five ACL-scoped tools.

    Auth wiring requires `auth` settings (the SDK rejects a verifier/provider
    without them); the issuer / resource-server URLs come from `config`. When
    `auth_server_provider` is supplied, localmail acts as the OAuth
    authorization server: the SDK uses the provider for the `/mcp` resource
    check and mounts `/authorize`, `/token`, `/register`, `/revoke`, and the
    AS metadata. Otherwise the opaque-bearer `token_verifier` path is used.
    """
    auth_settings = AuthSettings(
        issuer_url=config.issuer_url,
        resource_server_url=AnyHttpUrl(
            mcp_resource_url(str(config.resource_server_url))
        ),
        required_scopes=[],
        # Neither verifier sets AccessToken.resource, so the SDK's check would
        # refuse every token; both verifiers go through access.load_access,
        # which enforces the RFC 8707 binding itself (NULL = unrestricted).
        validate_token_resource=False,
    )
    common_kwargs: dict[str, Any] = dict(
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        # localmail serves /mcp on a network bind (see [serve] --bind), but the
        # SDK auto-enables DNS-rebinding protection with a localhost-only Host
        # allow-list whenever transport_security is unset. That rejects every
        # non-localhost client with 421 Misdirected Request. /mcp is gated by a
        # bearer token and is not browser-facing, so rebinding protection buys
        # nothing here — disable it so network clients can connect.
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
    if auth_server_provider is not None:
        auth_settings.client_registration_options = ClientRegistrationOptions(
            enabled=True
        )
        auth_settings.revocation_options = RevocationOptions(enabled=True)
        server = StrictFastMCP(
            SERVER_NAME,
            auth_server_provider=auth_server_provider,
            auth=auth_settings,
            **common_kwargs,
        )
    else:
        server = StrictFastMCP(
            SERVER_NAME,
            token_verifier=LocalmailTokenVerifier(
                pool, accepted_resources=accepted_resources_for(config)
            ),
            auth=auth_settings,
            **common_kwargs,
        )

    @server.tool()
    def search(
        query: Annotated[str | None, Field(description=(
            "Free-text query matched against message subjects/bodies and "
            "extracted attachment text. Every word is required unless you "
            'use web-search syntax: `invoice OR bill` (either; `or` in any '
            'case), `"payment overdue"` (exact phrase), `invoice -anthropic` '
            "(exclude a word, on every ordering). Required words and phrases "
            'are exact with `sort="date"`; the rank ordering also returns '
            "semantic neighbours. "
            "A code or number that occurs only inside an attachment (a "
            "booking reference, an invoice number) is found as a keyword; "
            "the required words must all be in the message, or all in one "
            "attachment, not split between them. "
            "Optional: omit it (or pass null) to "
            "search by filters alone, newest first — for example "
            "`has_attachment=true` for recent mail with attachments. "
            "Filter operators typed here (`from:`, `to:`, `subject:`, "
            "`after:`, `before:`) override the matching parameter below, so "
            "set a constraint in one place, not both. A `-` in front of "
            "`from:`, `to:`, `subject:`, `attachment_name:`, `label:`, "
            "`folder:`, `account:` or `lang:` leaves that mail out "
            "(`-from:newsletter`, `-folder:\"[Gmail]/Trash\"`; a folder, "
            "label or account is named in full, and an unknown name leaves "
            "nothing out). In front of any other operator, or next to `OR`, "
            "it is an error."))] = "",
        sort: Annotated[SortMode | None, Field(description=(
            'Result ordering: "rank" (hybrid relevance — what an omitted '
            '`sort` resolves to whenever the query has text to rank, with '
            'equally relevant messages returned newest first) or '
            '"date" (strictly by date — newest first unless '
            '`sort_order` says otherwise). Leave it unset when '
            "paging — a `cursor` already carries the ordering it continues, "
            "and a sort that contradicts it is rejected. Leave it unset "
            "too when `query` has no free text (empty, or only filter "
            'operators such as subject:): there is nothing to rank, so '
            '"rank" is rejected for such a query and unset resolves to the '
            "ordering that will actually serve it."))] = None,
        sort_order: Annotated[SortOrder | None, Field(description=(
            'Direction for `sort`: "desc" (the default when omitted) or '
            '"asc". Only applicable to sort="date" — oldest first; '
            'sort="rank" with sort_order="asc" is rejected, because the '
            "rank path searches a bounded candidate pool and reversing it "
            "returns the least relevant of the top hits rather than of the "
            'archive. A `query` with no free text is date-ordered anyway, '
            'so "asc" alone gives you oldest-first over the whole archive '
            "or any filter. Leave it unset when paging — a `cursor` already "
            "carries the direction it continues, and a direction that "
            "contradicts it is rejected."))] = None,
        limit: Annotated[int, Field(ge=1, le=200, description=(
            "Maximum results in this page (1–200)."))] = 50,
        cursor: Annotated[str | None, Field(description=(
            "Opaque pagination cursor — pass back a previous response's "
            "`next_cursor` to get the next page; omit for the first page. "
            "Send the same `query` and filters with it: a date-ordered "
            "cursor walks the archive by date (lexically when the query has "
            "free text, over every filtered row when it does not) and "
            "rebuilds that walk from the query. Omitting the query a text "
            "search's cursor was minted from is an error, not a wider "
            "search."))]
            = None,
        account_ids: Annotated[list[str] | None, Field(description=(
            "Restrict to these account ids (string integers). Omit to search "
            "every account you may read; discover ids via `list_accounts`."))]
            = None,
        folder_ids: Annotated[list[str] | None, Field(description=(
            "Restrict to these folder/mailbox ids (string integers)."))]
            = None,
        date_from: Annotated[str | None, Field(description=(
            "Lower bound (inclusive) on the sender's header Date, as "
            "YYYY-MM-DD. Note this filters the header Date, which may differ "
            "from the displayed/sort date (newest-first uses the IMAP arrival "
            "date when present). An `after:` in `query` overrides it."))]
            = None,
        date_to: Annotated[str | None, Field(description=(
            "Upper bound (exclusive) on the sender's header Date, as "
            "YYYY-MM-DD. Filters the header Date — see `date_from`. A "
            "`before:` in `query` overrides it."))]
            = None,
        from_addr: Annotated[str | None, Field(description=(
            "Case-insensitive substring the From address or display name "
            "must contain. A `from:` in `query` overrides it."))]
            = None,
        to: Annotated[str | None, Field(description=(
            "Case-insensitive substring any To address must contain. A "
            "`to:` in `query` overrides it."))]
            = None,
        subject: Annotated[str | None, Field(description=(
            "Case-insensitive substring the subject must contain. A "
            "`subject:` in `query` overrides it."))]
            = None,
        attachment_name: Annotated[str | None, Field(description=(
            "Case-insensitive substring some attachment's file name must "
            "contain (`_` and `%` are literal). An `attachment_name:` in "
            "`query` overrides it."))]
            = None,
        has_attachment: Annotated[bool | None, Field(description=(
            "True for only messages with attachments, False for only those "
            "without; omit to match either. Images embedded in the HTML body "
            "(logos, signatures) do not count, unless larger than 1 MB."))] = None,
        lang: Annotated[str | list[str] | None, Field(description=(
            'Restrict to a detected body language by ISO 639-1 code '
            '(e.g. "en", "de", "ja"); a list matches any of them.'))] = None,
        # Strict: the SDK's argument model is lax by default and would read
        # "yes" and 1 as true, a filter the agent never stated (#493).
        from_me: Annotated[StrictBool | None, Field(description=(
            "True for only mail the user sent, False for only mail from "
            "others; omit to match either. A message counts as sent by the "
            "user when its sender address is an address of one of the "
            "accounts you may read. It repeats the From: header, which "
            "anyone can write, so it is not proof of who sent a message."))]
            = None,
        not_from: Annotated[str | list[str] | None, Field(description=(
            "Leave out mail `from_addr` would match for this value; a list "
            "leaves out mail matching any of them. Mail with no sender is "
            "kept. Same as `-from:` in `query`, and added to it."))]
            = None,
        not_to: Annotated[str | list[str] | None, Field(description=(
            "Leave out mail `to` would match for this value, or for any "
            "value of a list. Same as `-to:` in `query`, and added to it."))]
            = None,
        not_subject: Annotated[str | list[str] | None, Field(description=(
            "Leave out mail `subject` would match for this value, or for any "
            "value of a list. Mail with no subject is kept. Same as "
            "`-subject:` in `query`, and added to it."))]
            = None,
        not_attachment_name: Annotated[str | list[str] | None, Field(description=(
            "Leave out mail `attachment_name` would match for this value, or "
            "for any value of a list. Mail without attachments is kept. Same "
            "as `-attachment_name:` in `query`, and added to it."))]
            = None,
        not_lang: Annotated[str | list[str] | None, Field(description=(
            "Leave out mail detected as this language (ISO 639-1; anything "
            "but a two-letter code is an error), or as any "
            "of a list. Mail whose language was not detected is kept. Same "
            "as `-lang:` in `query`, and added to it."))]
            = None,
        smart: Annotated[bool, Field(description=(
            "Opt into an LLM query rewrite of the free-text query before "
            "searching (page 1 only): a richer vector query, synonym expansion "
            "OR-ed into the keyword arms, and natural-language filters. The "
            "response carries `rewrite_status` (one of `applied`, "
            "`unavailable`, `failed`, `not_attempted`, `not_requested`), an "
            "optional curated `rewrite_note` with an actionable detail, and a "
            "machine-readable `rewrite_note_code` (`missing_model`, "
            "`unreachable`, `unparseable`, `not_configured`, "
            "`continuation_page`, or null); "
            "`rewrite_skipped` (kept for back-compat) is true only for "
            "`unavailable` and `failed`. On a continuation page `smart` is "
            "ignored and the status is `not_attempted`. Defaults to false."))]
            = False,
    ) -> SearchResponse:
        """Hybrid lexical + vector search over message text and extracted
        attachment text — the default way to answer "find mail about X".

        Results are ACL-scoped: only the accounts you have been granted are
        searched. Rank-ordered whenever there is text to rank; pass
        `sort="date"` for strictly newest-first, and `sort_order="asc"`
        alongside it for oldest-first.
        A `query` with no free text — empty, or only filter operators — has
        nothing to rank, so it is always date-ordered and `sort="rank"` for
        one is rejected rather than dropped; omit `sort` there, which also
        lets `sort_order="asc"` alone mean oldest-first.
        The response reports the ordering that actually ran as
        `sort_applied` (`rank` or `date`) — the *resolution*, not the
        request, so an omitted `sort` comes back naming the branch that
        served it. Read it rather than assuming the request was honoured.
        `rankable` (true/false) says whether the query had anything to rank
        at all, which `sort_applied` cannot: a `sort="date"` you asked for
        and a `date` imposed on a textless query are the same value there.
        Use `rankable` if you tell a user why the ordering is what it is.
        Each hit's `from_me` says whether its sender address is an address
        of one of the accounts you may read, i.e. mail the user sent; pass
        `from_me=false` to leave such mail out ("what did I receive?") or
        `from_me=true` to see only it. It repeats the From: header.
        Page forward by calling again with the same `query` and filters plus
        the returned `next_cursor` in `cursor`, and leave `sort` and
        `sort_order` unset — the cursor carries the ordering it continues,
        and stating a different one is an error rather than a silent
        restart. Dropping the `query` is an error too when the cursor came
        from a text search: without it there is no lexical walk to continue,
        and the alternative was serving the next slice of the whole archive
        as though it were one. A `null` next_cursor means there are no more
        results. If the cursor has expired (the result pool was evicted),
        re-run the same query without a cursor and skip rows you already
        hold.

        Use `list_messages` for recent mail narrowed at most by account or
        folder; use `search` without a `query` for any other filter (sender,
        dates, `has_attachment`, …). Use `get_message` to read a full message
        once a result surfaces its id.
        """
        if searcher is None:
            raise ToolError("search is unavailable: no searcher configured")
        user_id = _current_user_id()
        with pool.connection() as conn:
            allowed = allowed_account_ids(conn, user_id)
        filters = _build_filters(
            account_ids=account_ids,
            folder_ids=folder_ids,
            date_from=date_from,
            date_to=date_to,
            from_addr=from_addr,
            to=to,
            subject=subject,
            attachment_name=attachment_name,
            has_attachment=has_attachment,
            lang=lang,
            from_me=from_me,
            not_from=not_from,
            not_to=not_to,
            not_subject=not_subject,
            not_attachment_name=not_attachment_name,
            not_lang=not_lang,
        )
        try:
            return tools.tool_search(
                searcher=searcher,
                user_id=user_id,
                allowed_account_ids=allowed,
                query=query or "",
                sort=sort,
                sort_order=sort_order,
                limit=limit,
                cursor=cursor,
                filters=filters,
                smart=smart,
            )
        except SearchCursorExpired as exc:
            raise ToolError(
                "search cursor expired; re-run search without a cursor"
            ) from exc
        except ValidationFailed as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def get_message(
        message_id: Annotated[str, Field(description=(
            "The message id to fetch (string integer), as returned by "
            "`search` or `list_messages`."))],
        headers: Annotated[HeaderMode, Field(description=(
            "\"compact\" (default) omits headers; \"full\" returns an object "
            "keyed by the header name as spelled on the wire (so `Received` "
            "and `received` are separate keys), each value that spelling's "
            "occurrences; \"list\" returns one {name, value} entry per "
            "occurrence in wire order — use it when order matters, e.g. a "
            "Received chain or Authentication-Results."))] = "compact",
    ) -> dict[str, Any]:
        """Fetch one message — headers, body, and attachment list — by id,
        ACL-scoped to your granted accounts.

        Call this after `search` or `list_messages` surfaces a message id.
        Returns not-found if the id doesn't exist *or* isn't in an account you
        may read (the two are indistinguishable by design). The returned
        attachment list carries the `sha256` values to pass to `get_attachment`.
        """
        user_id = _current_user_id()
        try:
            mid = parse_int_id(message_id, field="message_id")
        except ValidationFailed as exc:
            raise ToolError(str(exc)) from exc
        with pool.connection() as conn:
            allowed = allowed_account_ids(conn, user_id)
            try:
                return tools.tool_get_message(
                    conn,
                    message_id=mid,
                    allowed_account_ids=allowed,
                    headers=headers,
                )
            except NotFound as exc:
                raise ToolError(f"message {message_id} not found") from exc
            except ValidationFailed as exc:
                # The `HeaderMode` annotation refuses a bad mode before the
                # body runs, so this is a backstop — but `tools.tool_get_message`
                # types the seam `str`, and an api-layer refusal left unmapped
                # at one transport is #348's shape.
                raise ToolError(str(exc)) from exc

    @server.tool()
    def get_attachment(
        sha256: Annotated[str, Field(description=(
            "The attachment's content hash (hex sha256), taken from a "
            "message's attachment list (see `get_message`)."))],
        mode: Annotated[Literal["text", "metadata"], Field(description=(
            'What to return: "text" (extracted plain text, the default) or '
            '"metadata" (filename, mime type, size).'))] = "text",
    ) -> dict[str, Any]:
        """Read an attachment's extracted text (`mode="text"`) or its blob
        metadata (`mode="metadata"`), keyed by sha256, ACL-scoped to your
        granted accounts.

        Never returns raw bytes — raw download is intentionally HTTP-only via
        `GET /v1/attachments/{sha256}` (stored HTML/SVG blobs are an XSS sink).
        `mode="text"` is not-found until the extraction worker has processed
        the blob; retry later or fall back to `mode="metadata"`.
        """
        user_id = _current_user_id()
        with pool.connection() as conn:
            allowed = allowed_account_ids(conn, user_id)
            try:
                return tools.tool_get_attachment(
                    conn,
                    sha256=sha256,
                    allowed_account_ids=allowed,
                    mode=mode,
                )
            except NotFound as exc:
                raise ToolError(f"attachment {sha256} not found") from exc
            except ValidationFailed as exc:
                raise ToolError(str(exc)) from exc
            except ValueError as exc:
                raise ToolError(str(exc)) from exc

    @server.tool()
    def list_messages(
        account_ids: Annotated[list[str] | None, Field(description=(
            "Restrict to these account ids (string integers). Omit for every "
            "account you may read; discover ids via `list_accounts`."))]
            = None,
        folder_ids: Annotated[list[str] | None, Field(description=(
            "Restrict to these folder/mailbox ids (string integers)."))]
            = None,
        limit: Annotated[int, Field(ge=1, le=200, description=(
            "Maximum messages in this page (1–200)."))] = 50,
        cursor: Annotated[str | None, Field(description=(
            "Opaque pagination cursor — pass back a previous response's "
            "`next_cursor` to get the next page; omit for the first page."))]
            = None,
    ) -> dict[str, Any]:
        """Browse messages newest-first with no search query — "show me recent
        mail" — ACL-scoped to your granted accounts.

        Keyset-paginated and date-ordered (most recent first). Narrow with
        `account_ids` / `folder_ids`, and page forward with `next_cursor`. Use
        `search` instead whenever you have a query to match against.
        """
        user_id = _current_user_id()
        try:
            account_id_ints = (
                [parse_int_id(a, field="account_id") for a in account_ids]
                if account_ids is not None
                else None
            )
            folder_id_ints = (
                [parse_int_id(f, field="folder_id") for f in folder_ids]
                if folder_ids is not None
                else None
            )
            with pool.connection() as conn:
                allowed = allowed_account_ids(conn, user_id)
                return tools.tool_list_messages(
                    conn,
                    allowed_account_ids=allowed,
                    account_ids=account_id_ints,
                    folder_ids=folder_id_ints,
                    limit=limit,
                    cursor=cursor,
                )
        except ValidationFailed as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def list_accounts() -> list[dict[str, Any]]:
        """List the accounts you are allowed to read (your per-user ACL grants).

        Use this first to discover the `account_ids` you can pass as filters to
        `search` and `list_messages`. Returns an empty list when you have been
        granted no accounts.
        """
        user_id = _current_user_id()
        with pool.connection() as conn:
            allowed = allowed_account_ids(conn, user_id)
            return tools.tool_list_accounts(conn, allowed_account_ids=allowed)

    return server
