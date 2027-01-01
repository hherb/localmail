# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""localmail CLI entry point."""

from __future__ import annotations

import json as _json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path

import click
import keyring.errors
import psycopg

import logging

from . import __version__, __version_diagnostic__, secrets
from .config import Config, default_config_path, load_config
from .daemon import Daemon
from .daemon_accounts import account_config_from_row
from .daemon_cli import daemon_group
from .account_seed import account_create_kwargs, seed_accounts
from .blob_temps import sweep_blob_temps
from .api.admin.accounts import (
    Account,
    AccountFieldError,
    AccountInUse,
    create_account,
    delete_account,
    get_account_by_name,
    list_accounts_full,
    list_syncable_accounts,
    touch_account_updated_at,
    update_account,
)
from .cli_account_resolve import Found, NotFound, plan_account_resolution
from .cli_help_request import is_help_request
from .cli_sync_toggle import plan_sync_toggle
from .db import DB_CONTENTION_ERRORS, apply_migrations
from .fetch_retry import (
    arm_for_retry,
    list_gave_up,
    plan_uidnext_rewind,
    purge_gave_up,
)
from .imap_client import open_connection
from .oauth_gmail import run_consent_flow
from .secrets_file import FileSecretStore
from .secrets_migrate import plan_secret_migration
from .secrets_store import refresh_username
from .search import create_searcher
from .dropped_recovery import RecoveryResult, recover_dropped_messages
from .sync import backfill_internal_date, retry_failed_messages, sync_account
from .upgrade_estimate import ESTIMATORS, EstimateResult
from .version_report import log_version_diagnostic

#: `--older-than-days` is the operator-facing unit; the service layer takes
#: seconds like every other duration in this codebase.
_SECONDS_PER_DAY = 86_400.0


def _is_loopback_bind(bind: str) -> bool:
    """Return True iff `bind` is unambiguously a loopback interface.

    Accepts literal `localhost`, any literal IPv4/IPv6 address whose
    `.is_loopback` is True (e.g. `127.0.0.1`, `127.0.0.5`, `::1`), and
    rejects everything else — including `0.0.0.0`, public IPs, and DNS
    names that might resolve to non-loopback addresses.
    """
    import ipaddress

    if bind == "localhost":
        return True
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return False


def _warm_reranker_in_background(reranker) -> None:
    """Pre-load the ONNX session so the first user search doesn't pay
    session-init cost on top of inference. Runs in a daemon thread so
    `serve` returns immediately.

    This is a marginal speedup (~0.5s on first query). The dominant cost
    of reranking — the per-pair forward pass — is paid on every query;
    that's controlled by ``search.rerank_pool_size`` /
    ``search.rerank_max_chars``, not by warmup.

    Also serves as a startup smoke test: if the model can't load at all,
    the WARNING fires here rather than waiting for the first user query.
    """
    import threading
    import time

    def _warm() -> None:
        log = logging.getLogger("localmail.search")
        model = getattr(reranker, "model", type(reranker).__name__)
        log.info("warming reranker %r (this loads the ONNX session)", model)
        t0 = time.monotonic()
        try:
            reranker.rerank("warmup", ["the quick brown fox"])
        except Exception as exc:
            log.warning("reranker warmup failed (%s) — first user search may be slow", exc)
            return
        log.info("reranker %r warm in %.1fs", model, time.monotonic() - t0)

    threading.Thread(target=_warm, name="reranker-warmup", daemon=True).start()


def _resolve_account_row(conn: psycopg.Connection, cfg: Config, name: str) -> Account:
    """Resolve `name` to an Account row, seeding it from TOML if absent.

    Returns the DB Account. Raises click.ClickException when the name is in
    neither the DB nor config.toml, or when a malformed TOML block fails
    create_account validation. The caller owns the transaction (commit).
    """
    existing = {row.name: row for row in list_accounts_full(conn)}
    res = plan_account_resolution(name, cfg.accounts, existing)
    if isinstance(res, Found):
        return res.account
    if isinstance(res, NotFound):
        raise click.ClickException(
            f"unknown account {name!r}: not in the DB and no matching "
            f"[[accounts]] block in config.toml"
        )
    try:
        return create_account(conn, **account_create_kwargs(res.config))
    except AccountFieldError as exc:
        raise click.ClickException(
            f"cannot create account {name!r}: {exc}"
        ) from exc


#: The subcommands that report an unresolvable version *themselves*, so the
#: group callback below leaves them alone (#304).
#:
#: The two are here for different reasons, and only `run`'s is about formatting.
#: `run_cmd` calls `basicConfig` before it reports, so its line carries a level
#: and a timestamp; the group callback runs earlier and would win the per-process
#: dedup with an *unformatted* line, silently downgrading it.
#:
#: `serve_cmd` reports as the first statement in its body, ahead of the deferred
#: `import uvicorn`, so nothing has configured logging yet and its line goes out
#: through `logging.lastResort` exactly as the group callback's would. What it
#: keeps is the `localmail.serve` logger name, which is what says *which* process
#: is broken on a host running both planes. Do not restate this as "serve
#: configures logging first": it does not, and `log_version_diagnostic`'s
#: docstring reasons from it not having.
#:
#: Pinned by test_version_startup_report.py::
#: test_the_skip_set_is_exactly_the_commands_that_report_themselves, which reads
#: the registered commands and walks each callback's AST. Both drift directions
#: are closed there, and only one is benign: a command listed here that stops
#: reporting goes **silent**, while one that reports without being listed merely
#: loses its logger name — and, for `run`, its formatting — to the group
#: callback's earlier line.
SELF_REPORTING_COMMANDS = frozenset({"run", "serve"})

#: `ctx.meta` key carrying `_HelpAwareGroup`'s verdict to the group callback.
_HELP_REQUEST_META_KEY = "localmail.help_request"


class _HelpAwareGroup(click.Group):
    """Records, for the callback, whether this invocation only wants help (#307).

    The callback cannot answer that itself: by the time click runs it, the
    resolved subcommand's own arguments have been taken off the context
    (`ctx.args` is empty there, whether or not `--help` was typed). They are
    still in place one frame out, in `Group.invoke`, which is why the question
    is asked here and the answer passed along rather than the report being
    moved — the report stays in the callback beside the skip-set it shares a
    decision with.

    A nested group's help (`localmail daemon status --help`) arrives here as
    the root's pending `['status', '--help']`, which the scan covers.
    """

    def invoke(self, ctx: click.Context) -> object:
        ctx.meta[_HELP_REQUEST_META_KEY] = is_help_request(
            ctx.args, ctx.help_option_names
        )
        return super().invoke(ctx)


def _print_version(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    """Print the version, and say so on stderr when it could not be determined.

    Replaces `@click.version_option(__version__)` for two reasons, neither of
    which that decorator can express (#291):

    - **click's callback cannot reach stderr.** Its `message=` is echoed to
      stdout, and stdout here is a machine-readable line that scripts parse —
      the manual's install-verification step runs exactly this flag.
    - **It never sees why the version is what it is.** `0.0.0+unknown` printed
      with exit 0 and nothing else reports "could not be determined" in a format
      indistinguishable from a success, at the one moment an operator is
      diagnosing a broken install.

    The version is still resolved once, by the package, rather than looked up
    again here: a second, independent lookup is what makes a *bare*
    `@click.version_option()` wrong — click raises `RuntimeError` on a tree that
    was never installed, where every other reader degrades to the sentinel.

    The value comes from the module-global `__version__` that this module
    imported from the package — read at call time, not frozen at decoration
    time the way the decorator's argument was, which is what lets the
    derivation be pinned by rebinding `localmail.cli.__version__`. Rebinding
    `localmail.__version__` does *not* reach it: `from . import __version__`
    creates an independent binding. The same holds for
    `__version_diagnostic__` beside it.

    The diagnostic arrives **already rendered** rather than being composed here
    from `__version_source__`: since #296 the line can carry the type of the
    exception the resolution swallowed, which is known only at resolution time.
    Composing it per reader is what would drop that detail silently — see
    `localmail/__init__.py`.

    Exit stays 0 on the unknown path, deliberately: a non-zero status would
    break every script using `--version` as a liveness check, and the stderr
    line is what carries the diagnosis.
    """
    # `resilient_parsing` is set while click is resolving shell completions.
    # Without this the version line is echoed into the completion protocol
    # stream the shell parses — pinned by
    # test_version_single_source.py::test_cli_version_flag_stays_silent_during_completion.
    if not value or ctx.resilient_parsing:
        return
    # Matches click's own `%(prog)s, version %(version)s`, so the manual's
    # expected output is unchanged.
    click.echo(f"{ctx.find_root().info_name}, version {__version__}")
    if __version_diagnostic__ is not None:
        click.echo(__version_diagnostic__, err=True)
    ctx.exit()


@click.group(cls=_HelpAwareGroup)
# Not `@click.version_option(...)` in any spelling — see `_print_version`, and
# test_version_single_source.py::test_cli_does_not_reintroduce_click_version_option,
# which forbids it at source level.
@click.option(
    "--version",
    is_flag=True,
    expose_value=False,
    is_eager=True,
    callback=_print_version,
    help="Show the version and exit.",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help=(
        "Path to config.toml (default: $LOCALMAIL_CONFIG, else "
        "$XDG_CONFIG_HOME/localmail/config.toml, else "
        "~/.config/localmail/config.toml)."
    ),
)
@click.pass_context
def main(ctx: click.Context, config_path: Path | None) -> None:
    """Local PostgreSQL archive of one or more IMAP accounts."""
    # First statement, ahead of everything the command it precedes can fail on
    # — the rule every other call site in this module already follows, applied
    # once for the 36 commands that had no call site at all (#304). Before #296
    # an unreadable METADATA killed them with a traceback; #296 traded that for
    # a graceful degradation and only `serve`/`run` got the compensating report,
    # so a cron `localmail sync` on a host with a failing `site-packages` mount
    # ran to completion with exit 0 and said nothing.
    #
    # `--version` never reaches here: its option is eager and exits inside its
    # own callback, which is what keeps its stderr going through click while its
    # stdout stays the machine-readable line.
    #
    # A help request is skipped (#307): click resolves the subcommand before
    # applying its `--help`, so this ran for `<cmd> --help` and put an ERROR
    # ahead of the text the operator asked to read — while the three shapes that
    # never reach the callback (bare `localmail`, `localmail --help`, an unknown
    # command) stayed quiet. All four are quiet now; `--version` still reports,
    # being the command whose whole job is diagnosing the install.
    if not ctx.meta.get(_HELP_REQUEST_META_KEY) and (
        ctx.invoked_subcommand not in SELF_REPORTING_COMMANDS
    ):
        log_version_diagnostic(logging.getLogger("localmail"), __version_diagnostic__)
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path or default_config_path()


main.add_command(daemon_group)


@main.command("init-db")
@click.pass_context
def init_db(ctx: click.Context) -> None:
    """Apply pending schema migrations, then seed accounts from config.toml."""
    cfg = load_config(ctx.obj["config_path"])
    applied = apply_migrations(
        cfg.database.dsn,
        index_build_work_mem_mb=cfg.search.index_build_maintenance_work_mem_mb,
    )
    if applied:
        for rev in applied:
            click.echo(f"applied {rev}")
    else:
        click.echo("schema already up to date")

    try:
        with psycopg.connect(cfg.database.dsn) as conn:
            result = seed_accounts(conn, cfg.accounts)
            conn.commit()
    except AccountFieldError as exc:
        raise click.ClickException(f"account seed failed: {exc}") from exc
    click.echo(
        f"seeded accounts: inserted={result.inserted} "
        f"skipped={result.skipped} drifted={result.drifted}"
    )


@main.command("list-accounts")
@click.pass_context
def list_accounts(ctx: click.Context) -> None:
    """Show accounts in the DB and whether a secret is stored."""
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        rows = list_accounts_full(conn)
    if not rows:
        click.echo("no accounts")
        return
    for a in rows:
        if a.auth_method == "archive":
            endpoint, secret_label = "archive", "n/a"
        elif a.auth_method == "password":
            endpoint = f"{a.imap_host}:{a.imap_port}"
            secret_label = "password" if secrets.get_password(a.name) else "MISSING"
        else:
            endpoint = f"{a.imap_host}:{a.imap_port}"
            secret_label = "oauth-token" if secrets.get_refresh_token(a.name) else "MISSING"
        click.echo(
            f"{a.name}\t{a.email_address}\t{endpoint}\t{a.auth_method}"
            f"\tsync={a.sync_enabled}\t[{secret_label}]"
        )


@main.command("add-account")
@click.argument("name")
@click.option(
    "--password",
    "password_opt",
    default=None,
    help="Password (prompted securely if omitted). Only for auth_method='password'.",
)
@click.pass_context
def add_account(ctx: click.Context, name: str, password_opt: str | None) -> None:
    """Store the IMAP password for an account in the configured secret store.

    Resolves NAME against the DB; if absent but declared in config.toml, the
    DB row is created from that block first, then the password is stored.
    """
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        account = _resolve_account_row(conn, cfg, name)
        # Validate before commit: a mismatched command must not leave a
        # newly-seeded row behind. Raising here rolls back the seed.
        if account.auth_method == "oauth2":
            raise click.ClickException(
                f"account {name!r} uses oauth2; run `localmail oauth-login {name}` instead"
            )
        if account.auth_method != "password":
            raise click.ClickException(
                f"account {name!r} is an archive account; it has no IMAP secret"
            )
        conn.commit()
    pw = password_opt or click.prompt(
        f"IMAP password for {account.email_address}",
        hide_input=True, confirmation_prompt=True,
    )
    secrets.set_password(name, pw)
    with psycopg.connect(cfg.database.dsn) as conn:
        touch_account_updated_at(conn, account.id)
        conn.commit()
    click.echo(f"stored password for {name} in {secrets.active_backend_name()}")


@main.command("remove-account")
@click.argument("name")
@click.option("--delete-row", is_flag=True, default=False,
              help="Also delete the account row from the DB (not just secrets).")
@click.option("--force", is_flag=True, default=False,
              help="With --delete-row: cascade-delete even if messages exist.")
@click.pass_context
def remove_account(ctx: click.Context, name: str,
                   delete_row: bool, force: bool) -> None:
    """Clear stored secrets for an account. With --delete-row, also remove
    the DB row (refusing if messages reference it unless --force)."""
    if force and not delete_row:
        raise click.ClickException("--force only applies with --delete-row")
    cfg = load_config(ctx.obj["config_path"])
    if not delete_row:
        secrets.delete_password(name)
        secrets.delete_refresh_token(name)
        click.echo(f"cleared secrets for {name}")
        return
    with psycopg.connect(cfg.database.dsn) as conn:
        account = get_account_by_name(conn, name)
        if account is None:
            secrets.delete_password(name)
            secrets.delete_refresh_token(name)
            click.echo(f"no DB row for {name}; cleared stored secrets only")
            return
        try:
            delete_account(conn, account.id, force=force)
        except AccountInUse as exc:
            raise click.ClickException(
                f"{exc}; pass --force to delete it and its messages"
            ) from exc
        conn.commit()
    secrets.delete_password(name)
    secrets.delete_refresh_token(name)
    click.echo(f"deleted account {name} and cleared its secrets")


def _apply_sync_toggle(ctx: click.Context, name: str, *, enable: bool) -> None:
    """Resolve NAME in the DB and enable/disable its sync per the pure planner."""
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        account = get_account_by_name(conn, name)
        if account is None:
            raise click.ClickException(f"no such account: {name!r}")
        plan = plan_sync_toggle(
            name=name, auth_method=account.auth_method,
            currently_enabled=account.sync_enabled, enable=enable,
        )
        if plan.action == "reject":
            raise click.ClickException(plan.message)
        if plan.action == "apply":
            update_account(conn, account.id, sync_enabled=enable)
            conn.commit()
        click.echo(plan.message)


@main.command("enable-account")
@click.argument("name")
@click.pass_context
def enable_account(ctx: click.Context, name: str) -> None:
    """Resume syncing an account (set sync_enabled = TRUE)."""
    _apply_sync_toggle(ctx, name, enable=True)


@main.command("disable-account")
@click.argument("name")
@click.pass_context
def disable_account(ctx: click.Context, name: str) -> None:
    """Pause syncing an account (set sync_enabled = FALSE)."""
    _apply_sync_toggle(ctx, name, enable=False)


@main.command("oauth-login")
@click.argument("name")
@click.pass_context
def oauth_login(ctx: click.Context, name: str) -> None:
    """Run the Gmail OAuth2 consent flow and store the refresh token.

    Resolves NAME against the DB (seeding from config.toml if absent). The
    account must be auth_method='oauth2' with oauth_provider='gmail', and
    [gmail_oauth] client_secrets_file must be set.
    """
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        account = _resolve_account_row(conn, cfg, name)
        # Validate before commit: a mismatched command must not leave a
        # newly-seeded row behind. Raising here rolls back the seed.
        if account.auth_method != "oauth2":
            raise click.ClickException(
                f"account {name!r} uses auth_method={account.auth_method!r}; "
                f"oauth-login only applies to OAuth2 accounts"
            )
        if account.oauth_provider != "gmail":
            raise click.ClickException(
                f"unsupported oauth_provider: {account.oauth_provider!r}"
            )
        conn.commit()
    if cfg.gmail_oauth is None:
        raise click.ClickException(
            "config.toml is missing [gmail_oauth] client_secrets_file"
        )
    click.echo("opening browser for Google consent ...")
    creds = run_consent_flow(cfg.gmail_oauth.client_secrets_file)
    secrets.set_refresh_token(name, creds.refresh_token)
    with psycopg.connect(cfg.database.dsn) as conn:
        touch_account_updated_at(conn, account.id)
        conn.commit()
    click.echo(
        f"stored OAuth refresh token for {name} in {secrets.active_backend_name()}"
    )


def _live_account_rows(conn: psycopg.Connection, account_name: str | None) -> list:
    """The DB accounts an IMAP command acts on: one by name (even if paused),
    else every syncable one. Archive accounts have no server and are refused."""
    if account_name:
        row = get_account_by_name(conn, account_name)
        if row is None:
            raise click.ClickException(f"no such account: {account_name!r}")
        if row.auth_method == "archive":
            raise click.ClickException(
                f"account {account_name!r} is an archive account; not synced"
            )
        rows = [row]
    else:
        rows = list_syncable_accounts(conn)
    if not rows:
        raise click.ClickException("no syncable accounts")
    return rows


@main.command("sync")
@click.option("--account", "account_name", default=None,
              help="Sync only this account (default: all syncable DB accounts).")
@click.option("--no-ssl", is_flag=True, default=False,
              help="Disable TLS — for testing against a local IMAP server only.")
@click.option("--limit-per-folder", "limit_per_folder", type=int, default=None,
              help="Fetch at most N new UIDs per folder in this run. "
                   "The next run resumes from the checkpoint.")
@click.pass_context
def sync_cmd(ctx: click.Context, account_name: str | None,
             no_ssl: bool, limit_per_folder: int | None) -> None:
    """One-shot incremental sync over the DB accounts. For cron + manual testing."""
    cfg = load_config(ctx.obj["config_path"])
    gmail_secrets = cfg.gmail_oauth.client_secrets_file if cfg.gmail_oauth else None
    with psycopg.connect(cfg.database.dsn, autocommit=False) as conn:
        for row in _live_account_rows(conn, account_name):
            account = account_config_from_row(row)
            click.echo(f"--- syncing {account.name} ---")
            with open_connection(
                account, ssl=not no_ssl, gmail_client_secrets=gmail_secrets,
                timeout=cfg.daemon.imap_timeout_s,
            ) as imap:
                results = sync_account(
                    conn, imap, account=account, account_id=row.id,
                    attachments_root=cfg.attachments.root,
                    max_messages=limit_per_folder, progress=click.echo,
                    max_body_fetch_hold_s=cfg.daemon.max_body_fetch_hold_s,
                )
            for folder, n in results.items():
                click.echo(f"  {folder}: +{n} new")


@main.command("list-failed")
@click.option("--account", "account_name", default=None,
              help="Restrict to one account (default: all).")
@click.option("--limit", type=int, default=50, show_default=True,
              help="Maximum rows to display.")
@click.pass_context
def list_failed(ctx: click.Context, account_name: str | None, limit: int) -> None:
    """Show messages that sync skipped due to errors (with raw bytes preserved)."""
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn, conn.cursor() as cur:
        if account_name:
            cur.execute(
                """
                SELECT f.id, a.name, m.name, f.uid, f.error_class,
                       left(f.error_message, 80), f.retry_count, f.failed_at
                FROM failed_messages f
                JOIN accounts a  ON a.id = f.account_id
                JOIN mailboxes m ON m.id = f.mailbox_id
                WHERE a.name = %s
                ORDER BY f.failed_at DESC
                LIMIT %s
                """,
                (account_name, limit),
            )
        else:
            cur.execute(
                """
                SELECT f.id, a.name, m.name, f.uid, f.error_class,
                       left(f.error_message, 80), f.retry_count, f.failed_at
                FROM failed_messages f
                JOIN accounts a  ON a.id = f.account_id
                JOIN mailboxes m ON m.id = f.mailbox_id
                ORDER BY f.failed_at DESC
                LIMIT %s
                """,
                (limit,),
            )
        rows = cur.fetchall()

    if not rows:
        click.echo("no failed messages")
        return
    for row in rows:
        rid, acct, mbox, uid, ecls, emsg, retries, when = row
        click.echo(
            f"#{rid} {acct}/{mbox} uid={uid} retries={retries} "
            f"{when:%Y-%m-%d %H:%M} {ecls}: {emsg}"
        )


@main.command("retry-failed")
@click.option("--account", "account_name", default=None,
              help="Restrict to one account (default: all).")
@click.pass_context
def retry_failed(ctx: click.Context, account_name: str | None) -> None:
    """Re-attempt every failed message with the current parser. Successful
    rows are deleted from failed_messages and inserted into messages."""
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        acct_id: int | None = None
        if account_name:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM accounts WHERE name = %s", (account_name,))
                row = cur.fetchone()
                if not row:
                    raise click.ClickException(f"no such account: {account_name!r}")
                acct_id = row[0]
        try:
            ok, still = retry_failed_messages(
                conn,
                attachments_root=cfg.attachments.root,
                account_id=acct_id,
            )
        except DB_CONTENTION_ERRORS as e:
            raise click.ClickException(
                f"stopped on database contention ({type(e).__name__}: "
                f"{e.diag.message_primary or e}); rows "
                "recovered before it stay recovered; re-run retry-failed") from e
    click.echo(f"recovered: {ok}    still failing: {still}")


def _require_account(conn: psycopg.Connection, name: str) -> None:
    """Reject an unknown `--account` outright.

    Without it a typo scopes the query to nothing and reads back as the good
    news "no given-up fetches".
    """
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM accounts WHERE name = %s", (name,))
        if cur.fetchone() is None:
            raise click.ClickException(f"no such account: {name!r}")


@main.command("list-failed-fetches")
@click.option("--account", "account_name", default=None,
              help="Restrict to one account (default: all).")
@click.option("--limit", type=click.IntRange(min=1), default=50, show_default=True,
              help="Maximum rows to display.")
@click.pass_context
def list_failed_fetches(ctx: click.Context, account_name: str | None,
                        limit: int) -> None:
    """Show UIDs whose body sync permanently gave up on fetching.

    These messages are absent from the archive: the server kept returning an
    empty BODY[] past `[daemon] max_body_fetch_hold_s` while still reporting the
    UID as present (a zero-length message, or a corrupt store entry). Re-drive
    them with `retry-failed-fetches`.

    A row stays listed until the message is actually fetched — including while
    a `retry-failed-fetches` re-drive is in flight, since until it lands the
    message really is still missing. `held_since` is the start of the current
    hold window (a re-drive reopens it); `gave_up` is unmoved by re-drives and
    answers "how long has this been gone".
    """
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        if account_name:
            _require_account(conn, account_name)
        rows = list_gave_up(conn, account_name=account_name, limit=limit)

    if not rows:
        click.echo("no given-up fetches")
        return
    for r in rows:
        click.echo(
            f"{r.account_name}/{r.mailbox_name} uid={r.uid} "
            f"attempts={r.attempt_count} held_since={r.first_seen_at:%Y-%m-%d %H:%M} "
            f"gave_up={r.gave_up_at:%Y-%m-%d %H:%M}"
        )


@main.command("retry-failed-fetches")
@click.option("--account", "account_name", default=None,
              help="Restrict to one account (default: all).")
@click.option("--forget", is_flag=True, default=False,
              help="Drop the records without re-fetching (accept the loss).")
@click.option("--older-than-days", type=float, default=None,
              help="With --forget, only drop records older than N days.")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would happen without changing anything.")
@click.pass_context
def retry_failed_fetches(ctx: click.Context, account_name: str | None,
                         forget: bool, older_than_days: float | None,
                         dry_run: bool) -> None:
    """Re-fetch messages sync gave up on, by rewinding the mailbox watermark.

    Each affected mailbox resumes from its lowest given-up UID, so the next sync
    re-reaches it. Budget for this: everything above that UID is re-scanned, and
    if the body is still unfetchable the UID takes a fresh hold on the watermark
    for up to `[daemon] max_body_fetch_hold_s` — so the re-scan repeats on every
    pass until that window runs out (on INBOX, that is every IDLE notification).
    Re-scanning is idempotent (the existing-id check plus ON CONFLICT DO
    NOTHING), just not free. `--dry-run` shows the rewind first.

    The records are kept, not cleared: they clear when the message actually
    arrives. That also makes this command safely re-runnable — a daemon already
    mid-pass on an affected mailbox overwrites the rewind at its next
    checkpoint, and re-running is then the whole remedy.

    `--forget` is the retention mechanism: it drops the records without
    rewinding, for messages you have accepted are gone. There is no automatic
    expiry — a record is the only trace of permanently lost mail.
    """
    if older_than_days is not None and not forget:
        raise click.ClickException("--older-than-days only applies with --forget")

    older_than_s = (None if older_than_days is None
                    else older_than_days * _SECONDS_PER_DAY)
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        if account_name:
            _require_account(conn, account_name)

        if forget:
            if dry_run:
                doomed = list_gave_up(conn, account_name=account_name,
                                      older_than_s=older_than_s)
                click.echo(f"would forget: {len(doomed)}")
                return
            dropped = purge_gave_up(conn, account_name=account_name,
                                    older_than_s=older_than_s)
            conn.commit()
            click.echo(f"forgotten: {dropped}")
            return

        rows = list_gave_up(conn, account_name=account_name)
        if not rows:
            click.echo("no given-up fetches")
            return
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, uidnext FROM mailboxes WHERE id = ANY(%s)",
                ([r.mailbox_id for r in rows],),
            )
            # `mailboxes.uidnext` is nullable (a mailbox row exists before its
            # first sync). Dropping those instead of `int(None)`-ing on them
            # feeds the planner's own "no known watermark is skipped" branch:
            # a mailbox sync has never checkpointed has nothing to rewind to.
            current = {
                int(mid): int(uidnext)
                for mid, uidnext in cur.fetchall()
                if uidnext is not None
            }
            plan = plan_uidnext_rewind(
                [(r.mailbox_id, r.uid) for r in rows], current
            )
            # Named per mailbox: the rewind is the expensive half of this
            # command, and how far back it reaches is the whole cost estimate.
            labels = {r.mailbox_id: f"{r.account_name}/{r.mailbox_name}" for r in rows}
            for mailbox_id, resume_at in sorted(plan.items()):
                click.echo(
                    f"{labels[mailbox_id]}: uidnext "
                    f"{current[mailbox_id]} -> {resume_at}"
                )
            if dry_run:
                click.echo(
                    f"would rewind {len(plan)} mailbox(es) and re-drive "
                    f"{len(rows)} record(s)"
                )
                return
            for mailbox_id, resume_at in plan.items():
                cur.execute(
                    "UPDATE mailboxes SET uidnext = %s WHERE id = %s",
                    (resume_at, mailbox_id),
                )
        armed = arm_for_retry(conn, account_name=account_name)
        conn.commit()
    click.echo(
        f"rewound {len(plan)} mailbox(es); armed {armed} record(s) for re-fetch. "
        f"Run `localmail sync` (or wait for the daemon) to re-fetch. Records stay "
        f"in `list-failed-fetches` until the message arrives; re-run this if a "
        f"concurrent daemon pass carried the watermark forward again."
    )


@main.command("import")
@click.argument("source_path", type=click.Path(exists=True))
@click.option("--account", "account_name", required=True, help="Target archive account name.")
@click.option("--kind", type=click.Choice(["mbox", "maildir"]), required=True)
@click.pass_context
def import_cmd(
    ctx: click.Context, source_path: str, account_name: str, kind: str,
) -> None:
    """Import an mbox file or maildir directory into an archive account.

    Runs synchronously and prints the final counts. Re-running is idempotent
    (per-account dedup), so a re-import skips already-imported messages.
    """
    from localmail.api.admin import accounts as accounts_svc
    from localmail.api.admin import imports as imports_svc
    from localmail.importer import runner

    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn, autocommit=False) as conn:
        account = accounts_svc.get_account_by_name(conn, account_name)
        if account is None:
            raise click.ClickException(f"no such account: {account_name!r}")
        if account.auth_method != "archive":
            raise click.ClickException(f"{account_name!r} is not an archive account")
        try:
            jid = imports_svc.create_job(
                conn, account_id=account.id, source_kind=kind, source_path=source_path)
        except imports_svc.ImportBusyError as e:
            raise click.ClickException(str(e))
        conn.commit()

    try:
        runner.run_import(
            lambda: psycopg.connect(cfg.database.dsn, autocommit=False), jid,
            attachments_root=cfg.attachments.root,
            checkpoint_every=cfg.imports.checkpoint_every,
            checkpoint_seconds=cfg.imports.checkpoint_seconds,
            terminal_write_attempts=cfg.imports.terminal_write_attempts,
            terminal_write_backoff_s=cfg.imports.terminal_write_backoff_s)
    except runner.TerminalStatusUnwritten as e:  # already logged with the remedy
        raise click.ClickException(str(e)) from e

    with psycopg.connect(cfg.database.dsn) as conn:
        job = imports_svc.get_job(conn, jid)
    click.echo(
        f"status={job.status} processed={job.processed} inserted={job.inserted} "
        f"skipped_dup={job.skipped_dup} failed={job.failed}")
    if job.error_msg:
        click.echo(f"error: {job.error_msg}", err=True)
    if job.status == "failed":
        ctx.exit(1)


@main.command("recover-dropped-messages")
@click.option("--account", "account_name", default=None,
              help="Restrict to one account (default: all syncable DB accounts).")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would be stored; write nothing.")
@click.option("--no-ssl", is_flag=True, default=False,
              help="Disable TLS — for local-test IMAP servers only.")
@click.pass_context
def recover_dropped_messages_cmd(
    ctx: click.Context, account_name: str | None, dry_run: bool, no_ssl: bool,
) -> None:
    """Store mail that was dropped for sharing its Message-Id with other mail.

    Before migration 0042 localmail kept one mail per Message-Id and account.
    This asks the server for the size and date of every mail synced so far and
    fetches the ones that are not what is stored. Nothing is deleted, and
    nothing changes on the server. Run `repair-message-ids` first. Safe to
    re-run, and to run beside the daemon. Imported mail has no server: import
    the source again instead.
    """
    cfg = load_config(ctx.obj["config_path"])
    gmail_secrets = cfg.gmail_oauth.client_secrets_file if cfg.gmail_oauth else None
    total = RecoveryResult()
    with psycopg.connect(cfg.database.dsn, autocommit=False) as conn:
        for row in _live_account_rows(conn, account_name):
            account = account_config_from_row(row)
            click.echo(f"--- checking {account.name} ---")
            with open_connection(
                account, ssl=not no_ssl, gmail_client_secrets=gmail_secrets,
                timeout=cfg.daemon.imap_timeout_s,
            ) as imap:
                total += recover_dropped_messages(
                    conn, imap, account_id=row.id,
                    attachments_root=cfg.attachments.root,
                    dry_run=dry_run, progress=click.echo,
                )
    verb = "would be stored" if dry_run else "stored"
    click.echo(
        f"done: {total.recovered} dropped message(s) {verb}; {total.checked} "
        f"checked, {total.relinked} folder link(s) corrected"
    )
    problems = []
    if total.failed:
        problems.append(
            f"{total.failed} could not be stored (see `localmail list-failed`)")
    if total.no_body:
        problems.append(f"{total.no_body} came without a body")
    if total.skipped_mailboxes:
        problems.append(
            "skipped mailbox(es) " + ", ".join(total.skipped_mailboxes)
            + ": run `localmail sync`, then this again")
    if problems:
        raise click.ClickException("; ".join(problems))


@main.command("repair-message-ids")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would change without writing anything.")
@click.pass_context
def repair_message_ids_cmd(ctx: click.Context, dry_run: bool) -> None:
    """Strip white space from stored Message-Ids and merge the copies it caused.

    Versions of July 2026 and before could store an id with white space around
    it. Such a message is not recognised when it is seen again (under a new
    label, in an import) and is stored twice. This repairs the ids, and merges
    two rows when they hold exactly the same mail: the older one gets the
    folders of both, the newer one is deleted. In-Reply-To is repaired the
    same way; every version before this command stored it unstripped.

    Restart the daemon on the new version first, and run this before
    `recover-dropped-messages`. Database only. Safe to interrupt and re-run,
    and to run beside the daemon; should `list-failed` show a
    ForeignKeyViolation afterwards, `retry-failed` settles it.
    """
    from localmail import message_id_repair

    def _name_pair(dropped: int, kept: int) -> None:
        click.echo(f"message {dropped} {'would be ' if dry_run else ''}"
                   f"merged into {kept}")

    with psycopg.connect(_dsn(ctx)) as conn:
        try:
            result = message_id_repair.repair_message_ids(
                conn, dry_run=dry_run, on_merge=_name_pair)
        except DB_CONTENTION_ERRORS + (psycopg.errors.UniqueViolation,) as e:
            if e.diag.constraint_name == "messages_acct_msgid_uniq":
                raise click.ClickException(
                    "stopped: migration 0042 is not applied; run `localmail "
                    "init-db`, then this again (what was repaired is kept)") from e
            raise click.ClickException(
                f"stopped, another writer was in the way ({type(e).__name__}: "
                f"{e.diag.message_primary or e}); what was repaired is kept; "
                "re-run repair-message-ids") from e
    click.echo(
        f"{'would repair' if dry_run else 'repaired'} {result.renamed} Message-Ids "
        f"and {result.replies} In-Reply-Tos on {result.scanned} messages; "
        f"copies {'to be ' if dry_run else ''}merged: {len(result.merged)}"
    )
    if result.skipped:
        raise click.ClickException(
            f"{result.skipped} messages were removed by something else during the "
            "run, or their copy was; re-run repair-message-ids")


@main.command("backfill-internal-date")
@click.option("--account", "account_name", default=None,
              help="Restrict to one account (default: all syncable DB accounts).")
@click.option("--refetch", is_flag=True, default=False,
              help="Overwrite every row with the server's value, not only NULL "
                   "rows. Repairs dates stored before #415.")
@click.option("--no-ssl", is_flag=True, default=False,
              help="Disable TLS — for local-test IMAP servers only.")
@click.pass_context
def backfill_internal_date_cmd(
    ctx: click.Context, account_name: str | None, refetch: bool, no_ssl: bool,
) -> None:
    """Set `messages.internal_date` by re-fetching INTERNALDATE from IMAP.

    By default only rows where it is NULL (pre-migration-0018 syncs, or rows
    sync could not date). With `--refetch`, every row: dates synced before
    #415 are host-local time read in the Postgres session's zone, and can be
    off by hours. No message bodies are re-fetched, so it is fast. Each
    mailbox is committed as it finishes; idempotent and safe to re-run.
    Paused accounts are left out unless named with `--account`.
    """
    cfg = load_config(ctx.obj["config_path"])
    gmail_secrets = cfg.gmail_oauth.client_secrets_file if cfg.gmail_oauth else None
    total_scanned = total_updated = total_missing = total_unusable = 0
    total_skipped: list[str] = []
    with psycopg.connect(cfg.database.dsn, autocommit=False) as conn:
        if not account_name:
            paused = [r.name for r in list_accounts_full(conn)
                      if r.auth_method != "archive" and not r.sync_enabled]
            if paused:
                click.echo(
                    f"skipping paused account(s) {', '.join(paused)}; "
                    f"name one with --account to include it"
                )
        for row in _live_account_rows(conn, account_name):
            account = account_config_from_row(row)
            click.echo(f"--- backfilling {account.name} ---")
            with open_connection(
                account, ssl=not no_ssl, gmail_client_secrets=gmail_secrets,
                timeout=cfg.daemon.imap_timeout_s,
            ) as imap:
                result = backfill_internal_date(
                    conn, imap, account_id=row.id, refetch=refetch,
                    progress=click.echo,
                )
            total_scanned += result.scanned
            total_updated += result.updated
            total_missing += result.missing
            total_unusable += result.unusable
            total_skipped += [f"{account.name}/{m}" for m in result.skipped_mailboxes]
            click.echo(
                f"  {account.name}: {result.updated}/{result.scanned} updated, "
                f"{result.missing} not on the server, "
                f"{result.unusable} without a usable date"
            )
    click.echo(
        f"done: {total_updated} rows updated across {total_scanned} candidates; "
        f"{total_missing} not on the server, {total_unusable} without a usable "
        f"date (both left as they were)"
    )
    if total_skipped:
        raise click.ClickException(
            f"skipped mailbox(es) {', '.join(total_skipped)}, whose messages are "
            f"in no count above; run `localmail sync`, then re-run this command"
        )


@main.command("backfill-embedded-attachments")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would change without writing anything.")
@click.pass_context
def backfill_embedded_attachments_cmd(ctx: click.Context, dry_run: bool) -> None:
    """Mark images embedded in the HTML body on messages already stored.

    Needed once after the upgrade to api_minor 8: until then those messages still
    count as having attachments. Reads and writes the database only, and is
    safe to interrupt and re-run. Restart the daemon on the new version first,
    or it keeps storing messages without the mark.

    A part is judged by its own MIME type, as it is when the mail arrives:
    where only the type says whether a shown part is an image, the stored
    mail is re-read for it.
    """
    from localmail.embedded_backfill import backfill_embedded
    with psycopg.connect(_dsn(ctx)) as conn:
        try:
            result = backfill_embedded(conn, dry_run=dry_run)
        except DB_CONTENTION_ERRORS as e:
            raise click.ClickException(
                f"stopped on database contention ({type(e).__name__}: "
                f"{e.diag.message_primary or e}); finished batches are kept; "
                "re-run backfill-embedded-attachments") from e
    click.echo(
        f"{'would update' if dry_run else 'updated'} the embedded-image mark on "
        f"{result.changed} of {result.scanned} messages with stored parts; "
        f"{result.only_embedded} have no other attachment"
    )
    if result.too_large:
        click.echo(f"{result.too_large} left as attachments: "
                   "HTML body too large to check")
    if result.undecided:
        click.echo("messages left as they were, a part's own type could not "
                   f"be read: {result.undecided} (see the log)")


@main.command("backfill-nested-attachments")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would be stored without writing anything.")
@click.pass_context
def backfill_nested_attachments_cmd(ctx: click.Context, dry_run: bool) -> None:
    """Store images nested beside the HTML body on messages already stored.

    Needed once after the upgrade that fixed #484: until then the message view
    cannot show an image that sits in a multipart/related below the top level.
    Re-reads every stored mail, writes the missing parts to the blob tree and
    appends them to the message; existing attachments keep their positions.
    Safe to interrupt and re-run. Restart the daemon on the new version first,
    or it keeps storing messages without them.
    """
    from localmail import nested_backfill
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        try:
            result = nested_backfill.backfill_nested(
                conn, root=cfg.attachments.root, dry_run=dry_run)
        except DB_CONTENTION_ERRORS as e:
            raise click.ClickException(
                f"stopped on database contention ({type(e).__name__}: "
                f"{e.diag.message_primary or e}); finished batches are kept; "
                "re-run backfill-nested-attachments") from e
    click.echo(
        f"{'would store' if dry_run else 'stored'} {result.parts} nested parts on "
        f"{result.changed} of {result.scanned} messages; "
        f"new blobs: {result.new_blobs} ({result.new_bytes} bytes)"
    )
    if result.newly_with_attachments:
        click.echo("messages that now count as having attachments: "
                   f"{result.newly_with_attachments}")
    if result.unparsable:
        click.echo("messages that could not be parsed, left as they were: "
                   f"{result.unparsable} (see the log)")


@main.command("run")
@click.option("--no-ssl", is_flag=True, default=False,
              help="Disable TLS — for local-test IMAP servers only.")
@click.option("--log-level", default="INFO",
              type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
              help="Logging verbosity (default: INFO).")
@click.pass_context
def run_cmd(ctx: click.Context, no_ssl: bool, log_level: str) -> None:
    """Run the localmail daemon in the foreground.

    Maintains one IMAP IDLE connection per account (on INBOX) plus a periodic
    poll loop for the remaining folders. Intended to be supervised by systemd
    or launchd; SIGTERM and SIGINT shut it down cleanly.
    """
    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s %(levelname)s %(threadName)s %(name)s %(message)s",
    )
    # After `basicConfig` so the line is formatted like every other, but before
    # `load_config` — `Daemon.__init__` reports too, and that is one gate too
    # late: a missing or malformed config raises here and the daemon is never
    # constructed. Same logger the daemon uses, so an operator has one grep
    # target; deduped per process, so the daemon's own call stays silent.
    log_version_diagnostic(logging.getLogger("localmail.daemon"), __version_diagnostic__)
    cfg = load_config(ctx.obj["config_path"])
    daemon = Daemon(cfg, ssl=not no_ssl)
    daemon.run_forever()


@main.command("migrate-secrets")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would be copied without writing anything.")
@click.pass_context
def migrate_secrets(ctx: click.Context, dry_run: bool) -> None:
    """Copy every account's stored secrets from the OS keyring into the file
    backend, so a headless host can read them with nothing unlocked.

    Run this once, with the keyring unlocked, then set
    `[secrets] backend = "file"` and restart. The keyring is left intact — a
    failed run has to be re-runnable, and nothing here is destructive.

    The source is always the keyring and the target always the file, regardless
    of which backend the config currently names: the realistic order of
    operations is to flip the config, watch the daemon fail, then migrate.
    """
    cfg = load_config(ctx.obj["config_path"])
    with psycopg.connect(cfg.database.dsn) as conn:
        names = [a.name for a in list_accounts_full(conn)]

    source_store = secrets.KeyringSecretStore()
    candidates = [n for name in names for n in (name, refresh_username(name))]
    try:
        source = {username: source_store.get(username) for username in candidates}
    except keyring.errors.KeyringError as exc:
        # This is the command an operator reaches for *because* the keyring has
        # become unreadable, so a raw traceback out of the rescue tool is the
        # worst available answer. Name the precondition instead.
        raise click.ClickException(
            f"could not read the OS keyring ({exc}). Run this from an "
            "interactive desktop session with the keyring unlocked — that is "
            "the only context it can be read from, and the reason this "
            "migration exists."
        ) from exc
    plan = plan_secret_migration(names, source)

    target = FileSecretStore(cfg.secrets.file_path)
    verb = "would copy" if dry_run else "copied"
    for item in plan.to_copy:
        value = item.value
        if value is None:  # pragma: no cover - to_copy is defined by value not None
            raise click.ClickException(
                f"migration planner put {item.username} in to_copy with no value"
            )
        if not dry_run:
            target.set(item.username, value)
        click.echo(f"{verb} {item.account_name} ({item.kind})")
    for item in plan.absent:
        click.echo(f"skipped {item.account_name} ({item.kind}): not in keyring")
    click.echo(
        f"{verb} {len(plan.to_copy)} secret(s) for {len(names)} account(s) "
        f"-> {cfg.secrets.file_path}"
    )
    if not dry_run and plan.to_copy:
        click.echo('now set [secrets] backend = "file" and restart localmail')


@main.command("sweep-blob-temps")
@click.option("--max-age-seconds", "max_age_s", type=click.IntRange(min=1),
              default=None,
              help="Age gate in seconds (default: [attachments] temp_max_age_s).")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would be reclaimed without deleting anything.")
@click.pass_context
def sweep_blob_temps_cmd(ctx: click.Context, max_age_s: int | None,
                         dry_run: bool) -> None:
    """Delete attachment temp files a hard kill stranded in the blob tree.

    A SIGKILL / OOM / power loss between an attachment's write and its atomic
    rename leaves a `<sha>.<pid>.<uuid>.tmp` that nothing reuses (#237). The
    daemon also runs this at startup; use the command for an ad-hoc reclaim or
    to preview with --dry-run.
    """
    cfg = load_config(ctx.obj["config_path"])
    result = sweep_blob_temps(
        cfg.attachments.root,
        max_age_s=cfg.attachments.temp_max_age_s if max_age_s is None else max_age_s,
        now=time.time(),
        dry_run=dry_run,
    )
    verb = "would remove" if dry_run else "removed"
    click.echo(
        f"blob temps: walked={result.walked} scanned={result.scanned} "
        f"{verb}={result.removed} bytes={result.bytes_reclaimed} "
        f"errors={result.errors}"
    )


def _page_to_dict(page) -> dict:
    """Convert a SearchPage into a JSON-serializable dict."""
    out = asdict(page)
    return _json.loads(_json.dumps(out, default=str))


def _print_text_page(page) -> None:
    if not page.results:
        click.echo("no results")
        return
    for r in page.results:
        click.echo(f"[{r.rank}] {r.date_sent or '-'}  {r.from_addr or '-':40.40s}  "
                   f"{r.subject or '(no subject)':60.60s}")
        click.echo(f"    score={r.score:.3f} (rrf={r.rrf_score:.4f})  {r.snippet_source}")
        if r.attachment_filename:
            click.echo(f"    [{r.attachment_filename}]")
        click.echo(f"    {r.snippet}")
        click.echo("")
    if page.search_token:
        click.echo(f"token: {page.search_token}   "
                   f"(page {page.page}, pool {page.pool_size})")
        if page.has_more_in_pool or page.can_grow_pool:
            click.echo(
                "hint: pagination/grow is in-process only — for follow-up pages, "
                "use the Python API (localmail.search.create_searcher) or the "
                "MCP server (Phase 3). To widen this query in one shot, re-run "
                "with --candidates-per-arm 200 --rerank-pool 200."
            )


@main.command()
@click.argument("query", nargs=-1, required=True)
@click.option("--account", "accounts", multiple=True, help="restrict to account name(s)")
@click.option("--folder", "folders", multiple=True)
@click.option("--after", type=click.DateTime(formats=["%Y-%m-%d"]))
@click.option("--before", type=click.DateTime(formats=["%Y-%m-%d"]))
@click.option("--from", "from_substr")
@click.option("--to", "to_substr")
@click.option("--subject", "subject_substr")
@click.option("--has-attachment", is_flag=True, default=None)
@click.option("--label")
@click.option("--page-size", type=int)
@click.option("--candidates-per-arm", type=int)
@click.option("--rerank-pool", type=int)
@click.option("--no-rerank", is_flag=True)
@click.option("--smart", is_flag=True)
@click.option("--no-cache", is_flag=True)
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
@click.option("--verbose", is_flag=True)
@click.pass_context
def search(ctx, query, accounts, folders, after, before, from_substr, to_substr,
           subject_substr, has_attachment, label, page_size, candidates_per_arm,
           rerank_pool, no_rerank, smart, no_cache, fmt, verbose):
    """Hybrid BM25 + vector search over the local archive."""
    from localmail.cli_search_query import compose_cli_query
    from localmail.search.argument_errors import SearchArgumentRefused
    from localmail.search.query import QueryParseError

    try:
        text_q = compose_cli_query(
            " ".join(query), accounts=accounts, folders=folders, after=after,
            before=before, from_substr=from_substr, to_substr=to_substr,
            subject_substr=subject_substr, has_attachment=has_attachment,
            label=label,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc

    searcher = create_searcher(load_config(ctx.obj["config_path"]))
    try:
        page = searcher.search(
            text_q, allowed_account_ids=None,
            page_size=page_size, candidates_per_arm=candidates_per_arm,
            rerank_pool_size=rerank_pool, use_cache=not no_cache, smart=smart,
            disable_rerank=no_rerank,
        )
    except SearchArgumentRefused as exc:
        # The family owns its rendering (label, blank fallback), as at the
        # api boundaries. Never widen these to bare ValueError, which
        # psycopg, datetime and the backends raise (#305).
        raise click.UsageError(exc.wire_message()) from exc
    except QueryParseError as exc:
        raise click.UsageError(str(exc)) from exc
    except RuntimeError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(2)

    # The CLI drives the Searcher directly (single page; hard-errors above when
    # no rewriter is configured), so FAILED is the only "rewrite didn't take"
    # status reachable here — unavailable/not_attempted are run_search-only.
    from localmail.search.rewrite_status import FAILED

    if page.rewrite_status == FAILED:
        detail = page.rewrite_note or "ran the original query"
        click.echo(f"note: --smart {detail}", err=True)

    if verbose:
        click.echo(f"timing(ms): {page.timing_ms}", err=True)
    if fmt == "json":
        click.echo(_json.dumps(_page_to_dict(page), default=str))
    else:
        _print_text_page(page)


def _dsn(ctx: click.Context) -> str:
    """Resolve the DSN from the config the operator actually named.

    Takes the context rather than reading the default path, because `--config`
    is resolved once in `main` and left in `ctx.obj` (#245). The zero-argument
    version this replaces called `load_config()` with no path, so nine commands
    silently ran against `~/.config/localmail/config.toml` whatever the operator
    asked for — a different database, a different attachment root. Making the
    context a parameter means the next command cannot omit it without a
    `TypeError` at the call site.
    """
    return load_config(ctx.obj["config_path"]).database.dsn


def _make_backend(cfg):
    """Build the configured EmbeddingBackend. Override via monkeypatch in tests."""
    from localmail.search.embeddings import FastEmbedBackend
    return FastEmbedBackend(cfg.search)


@main.command("extract-backfill")
@click.option("--no-progress", is_flag=True)
@click.pass_context
def extract_backfill(ctx: click.Context, no_progress: bool) -> None:
    """Drain the attachment-extraction queue in the foreground; exit when empty.

    Account-agnostic — extracts text from all eligible blobs whose MIME type or
    file extension matches the configured allowlists.
    """
    from localmail.db import open_pool
    from localmail.search.extract_worker import run_extract_worker_once
    cfg = load_config(ctx.obj["config_path"])
    pool = open_pool(_dsn(ctx))
    try:
        total = 0
        while True:
            with pool.connection() as conn:
                touched = run_extract_worker_once(conn, cfg.search)
            if touched == 0:
                break
            total += touched
            if not no_progress:
                click.echo(
                    f"extracted {touched} blobs (total {total})",
                    err=True,
                )
    finally:
        pool.close()
    click.echo(f"done: {total} blobs processed")


@main.command("embed-backfill")
@click.option("--no-progress", is_flag=True)
@click.pass_context
def embed_backfill(ctx, no_progress):
    """Drain the embedding queue in the foreground; exit when empty.

    Account-agnostic — fills embeddings for all accounts. Each embedding
    sweep also processes one `body_lang_detect_batch_size` slice of
    language-detection work; after the embedding queue drains, any
    remaining NULL `body_lang` rows are flushed in a tight loop so the
    command's exit means both queues are empty.
    """
    from localmail.db import open_pool
    from localmail.search.embed_worker import run_embed_worker_once
    from localmail.search.lang_detect import make_detector, run_lang_detect_pass
    cfg = load_config(ctx.obj["config_path"])
    backend = _make_backend(cfg)
    lang_detector = make_detector(cfg.search)
    pool = open_pool(_dsn(ctx))
    try:
        total = 0
        while True:
            with pool.connection() as conn:
                sweep = run_embed_worker_once(
                    conn, cfg.search, backend, lang_detector=lang_detector,
                )
            # Drains the *embedding* queue only; the language queue gets its
            # own tight loop below, which reports visited/labelled separately.
            wrote = sweep.embedded
            if wrote == 0:
                break
            total += wrote
            if not no_progress:
                click.echo(f"embedded {wrote} chunks (total {total})", err=True)
        lang_total = 0
        if lang_detector is not None:
            while True:
                with pool.connection() as conn:
                    result = run_lang_detect_pass(conn, cfg.search, lang_detector)
                # See lang-backfill: terminating on `labelled` abandons every
                # message behind an unlabelable batch (#251).
                if result.visited == 0:
                    break
                lang_total += result.labelled
                if not no_progress:
                    click.echo(
                        f"visited {result.visited}, labelled {result.labelled}"
                        f" (total {lang_total})",
                        err=True,
                    )
    finally:
        pool.close()
    click.echo(
        f"done: {total} chunks embedded, {lang_total} messages lang-detected"
    )


@main.command("lang-backfill")
@click.option("--no-progress", is_flag=True)
@click.option(
    "--retry-declined",
    is_flag=True,
    help="First re-open every row a previous detector policy declined to label.",
)
@click.option(
    "--relabel",
    is_flag=True,
    help="Discard EVERY existing body_lang label and re-detect the archive.",
)
@click.option(
    "--yes",
    is_flag=True,
    help="Skip the --relabel confirmation prompt (for scripted use).",
)
@click.pass_context
def lang_backfill(
    ctx: click.Context,
    no_progress: bool,
    retry_declined: bool,
    relabel: bool,
    yes: bool,
) -> None:
    """Populate `messages.body_lang` for every message with NULL body_lang.

    Account-agnostic. Runs the same per-message detector the embed worker
    uses, in a tight foreground loop until no rows remain to claim. Pre-existing
    body_lang values are never overwritten; messages with NULL body_text
    are skipped (no body to detect).

    Rows the detector declines are stamped `body_lang_attempted_at` and leave
    the queue, so a batch of unlabelable bodies can no longer starve everything
    behind it (#251). Use `--retry-declined` after lowering
    `body_lang_min_confidence` / `body_lang_min_text_chars` or swapping the
    detector to bring those rows back.

    `--relabel` is for a change in detector *policy* rather than in
    thresholds: it clears every label, not just the declines, because the rows
    a wrong policy labelled confidently are precisely the ones
    `--retry-declined` cannot reach (#255). It is destructive — the archive is
    unsearchable by `lang:` until the drain completes — so it prompts unless
    `--yes` is given.
    """
    from localmail.db import open_pool
    from localmail.search import lang_detect
    cfg = load_config(ctx.obj["config_path"])
    detector = lang_detect.make_detector(cfg.search)
    if detector is None:
        # Ahead of --retry-declined deliberately: re-opening rows nothing will
        # then process only inflates body_lang_pending.
        click.echo("body_lang detection is disabled in config; nothing to do", err=True)
        return
    pool = open_pool(_dsn(ctx))
    try:
        # Ahead of --retry-declined: reopen_all is a superset, so re-opening
        # declines afterwards would report a second, meaningless count.
        if relabel:
            if not yes:
                click.confirm(
                    "Discard every existing body_lang label and re-detect"
                    " the whole archive?",
                    abort=True,
                )
            with pool.connection() as conn:
                reopened = lang_detect.reopen_all(conn)
            click.echo(f"re-opened {reopened} messages for re-detection")
        if retry_declined:
            with pool.connection() as conn:
                reopened = lang_detect.retry_declined(conn)
            click.echo(f"re-opened {reopened} previously-declined messages")
        seen = 0
        labelled = 0
        while True:
            with pool.connection() as conn:
                result = lang_detect.run_lang_detect_pass(conn, cfg.search, detector)
            # Terminate on "nothing left to claim", never on "labelled nothing"
            # — the latter stops on a batch of unlabelable bodies and abandons
            # every message behind it (#251).
            if result.visited == 0:
                break
            seen += result.visited
            labelled += result.labelled
            if not no_progress:
                click.echo(
                    f"visited {result.visited}, labelled {result.labelled}"
                    f" (total {labelled}/{seen})",
                    err=True,
                )
    finally:
        pool.close()
    click.echo(f"done: {seen} messages processed, {labelled} labelled")


@main.command("search-status")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
@click.pass_context
def search_status(ctx, fmt):
    """Show progress: how many chunks remain to be embedded, failures, etc.

    Reports message embedding status (Phase 1) and attachment extraction /
    embedding status (Phase 2), plus failure counts for both subsystems.

    `body_lang_pending` counts rows the lang detector will actually claim;
    rows it has already run on and declined are reported separately as
    `body_lang_declined`. The two together account for every message that has
    a body and no detected language.

    The four `blobs_*` dispositions partition `blobs_eligible` the same way:
    `blobs_extracted` produced text, `blobs_no_text` was disposed of with an
    empty-text sentinel (skipped by size or type, extracted to nothing, or
    healed), `blobs_gave_up` exhausted a retry budget, and only `blobs_pending`
    is outstanding work. Break the sentinel bucket down with
    `SELECT extractor, count(*) FROM attachment_text WHERE extracted_text = ''
    GROUP BY extractor`; clear `blobs_gave_up` with `retry-failed-extractions`
    (`list-failed-extractions` shows only its poison-pill half — the transient
    half of #153 writes no `failed_extractions` row).

    `attachment_texts_unchunked` is extracted text the embed worker has yet
    to chunk. Normally 0 or a handful; after migration 0040 it also counts the
    documents that migration re-opened, which no search finds until it is 0
    again (`localmail embed-backfill` drains it).

    `blobs_claimable` stands outside that partition: it is every blob the
    extract worker will claim, allowlist and all, of which `blobs_pending` is
    the allowlisted subset. The gap between them is blobs the worker will pick
    up only to dispose of with a `type-skipped` row, so `blobs_pending` alone
    can read as an empty queue while the worker still has thousands to burn
    through (#216).
    """
    from localmail.db import open_pool
    from localmail.search import embed_worker, extract_queue, lang_detect
    cfg = load_config(ctx.obj["config_path"])
    pool = open_pool(_dsn(ctx))
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM messages")
            row = cur.fetchone()
            assert row is not None
            messages_total = row[0]
            cur.execute("SELECT COUNT(*) FROM message_chunks")
            row = cur.fetchone()
            assert row is not None
            chunks_total = row[0]
            cur.execute("SELECT COUNT(*) FROM message_chunks WHERE embedding_v1 IS NOT NULL")
            row = cur.fetchone()
            assert row is not None
            chunks_embedded = row[0]
            cur.execute("SELECT COUNT(*) FROM failed_embeddings")
            row = cur.fetchone()
            assert row is not None
            failed = row[0]
            cur.execute("SELECT count(*) FROM attachment_chunks")
            row = cur.fetchone()
            assert row is not None
            attachment_chunks_total = row[0]
            cur.execute(
                "SELECT count(*) FROM attachment_chunks "
                "WHERE embedding_v1 IS NOT NULL"
            )
            row = cur.fetchone()
            assert row is not None
            attachment_chunks_embedded = row[0]
            # The lazy chunker's own claim predicate (#475), so this is
            # exactly the text it has yet to chunk.
            cur.execute(
                f"SELECT count(*) {embed_worker.UNCHUNKED_TEXT_FROM_SQL}"  # noqa: S608
            )
            row = cur.fetchone()
            assert row is not None
            attachment_texts_unchunked = row[0]
            cur.execute("SELECT count(*) FROM failed_extractions")
            row = cur.fetchone()
            assert row is not None
            failed_extractions_count = row[0]
            cur.execute("SELECT count(*) FROM messages WHERE body_lang IS NOT NULL")
            row = cur.fetchone()
            assert row is not None
            body_lang_populated = row[0]
            # Both predicates come from lang_detect so this can never report
            # work the worker will not claim — the drift that hid #251.
            cur.execute(
                f"SELECT count(*) FROM messages"
                f" WHERE {lang_detect.CLAIMABLE_WHERE_SQL}"  # noqa: S608
            )
            row = cur.fetchone()
            assert row is not None
            body_lang_pending = row[0]
            cur.execute(
                f"SELECT count(*) FROM messages"
                f" WHERE {lang_detect.DECLINED_WHERE_SQL}"  # noqa: S608
            )
            row = cur.fetchone()
            assert row is not None
            body_lang_declined = row[0]
            # Last, because it is the one read that can refuse to answer: its
            # buckets must account for every eligible blob. Reading it here
            # means an attachment-side inconsistency still reports the
            # embedding and body_lang counters rather than taking them with it.
            #
            # Both the claim predicate and the allowlist come from
            # extract_queue, so this can never report work the worker will not
            # claim — the drift that hid #251 and, on this half, #277.
            blob_counts: dict[str, int | None] = dict.fromkeys(
                extract_queue.QueueCounts.status_field_names()
            )
            blobs_error: str | None = None
            try:
                blob_counts.update(
                    extract_queue.fetch_queue_counts(conn, cfg.search).status_fields()
                )
            except extract_queue.QueueCountsInconsistent as exc:
                blobs_error = str(exc)
    finally:
        pool.close()
    payload = {
        "messages_total": messages_total,
        "chunks_total": chunks_total,
        "chunks_embedded": chunks_embedded,
        "chunks_pending": chunks_total - chunks_embedded,
        "failed_embeddings": failed,
        **blob_counts,
        "attachment_chunks_total": attachment_chunks_total,
        "attachment_chunks_embedded": attachment_chunks_embedded,
        "attachment_texts_unchunked": attachment_texts_unchunked,
        "failed_extractions": failed_extractions_count,
        "body_lang_populated": body_lang_populated,
        "body_lang_pending": body_lang_pending,
        "body_lang_declined": body_lang_declined,
    }
    if fmt == "json":
        click.echo(_json.dumps(payload))
    else:
        for k, v in payload.items():
            click.echo(f"{k:24s} {v}")
    if blobs_error is not None:
        raise click.ClickException(blobs_error)


def _applied_revisions(conn: psycopg.Connection) -> set[str]:
    """Return revisions from schema_migrations as a set.

    Returns the empty set if schema_migrations doesn't exist yet
    (treats everything as pending — same convention as
    db.pending_migrations).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_name = 'schema_migrations'"
        )
        if cur.fetchone() is None:
            return set()
        cur.execute("SELECT revision FROM schema_migrations")
        return {row[0] for row in cur.fetchall()}


def _format_estimate_text(results: list[EstimateResult]) -> str:
    """Render EstimateResult list as a human-readable table."""
    lines = []
    for r in results:
        lines.append(f"revision: {r.revision}")
        lines.append(f"  status: {r.status}")
        if r.current_bytes:
            for k, v in r.current_bytes.items():
                lines.append(f"  {k}: {v:>15,} bytes ({v / (1024*1024):.1f} MiB)")
        if r.projected_bytes:
            for k, v in r.projected_bytes.items():
                lines.append(f"  {k} (projected): {v:>15,} bytes ({v / (1024*1024):.1f} MiB)")
        if r.projected_duration_s > 0:
            mins, secs = divmod(int(r.projected_duration_s), 60)
            lines.append(f"  projected lock duration: ~{mins}m {secs}s")
        for w in r.warnings:
            lines.append(f"  WARNING: {w}")
        lines.append("")  # blank line between revisions
    return "\n".join(lines).rstrip()


def _estimate_to_json(r: EstimateResult) -> dict:
    """Project an EstimateResult to a JSON-serialisable dict."""
    return {
        "revision": r.revision,
        "status": r.status,
        "current_bytes": r.current_bytes,
        "projected_bytes": r.projected_bytes,
        "projected_duration_s": r.projected_duration_s,
        "warnings": r.warnings,
    }


@main.command("estimate-upgrade")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Output format. text (default) is human-readable; json emits a list.",
)
@click.pass_context
def estimate_upgrade(ctx: click.Context, fmt: str) -> None:
    """Pre-flight estimator for lock-heavy schema migrations.

    Reports projected (or actual) size + duration for migrations that
    hold long locks against a populated `messages` table. Read-only;
    safe to run against a live archive. See
    docs/operations/upgrade-runbook.md for the full procedure.
    """
    dsn = _dsn(ctx)
    try:
        with psycopg.connect(dsn) as conn:
            applied = _applied_revisions(conn)
            cfg = load_config(ctx.obj["config_path"]).upgrade
            results = [
                fn(conn, cfg, rev in applied)
                for rev, fn in ESTIMATORS.items()
            ]
    except psycopg.Error as exc:
        # Only DB-level errors are user-facing here (unreachable host,
        # auth failure, missing schema_migrations on a never-init'd DB
        # — though that last case is masked by _applied_revisions
        # returning empty). Programming bugs still raise with their
        # original traceback.
        raise click.ClickException(str(exc)) from exc

    if fmt == "json":
        click.echo(_json.dumps([_estimate_to_json(r) for r in results]))
    else:
        click.echo(_format_estimate_text(results))


@main.command("list-failed-embeddings")
@click.option("--limit", type=int, default=50)
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
@click.pass_context
def list_failed_embeddings(ctx, limit, fmt):
    """Show recent failed_embeddings rows."""
    from localmail.db import open_pool
    pool = open_pool(_dsn(ctx))
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, chunk_table, chunk_id, error_class, error_message,"
                " retry_count, failed_at, last_retry_at FROM failed_embeddings"
                " ORDER BY failed_at DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
    finally:
        pool.close()
    cols = ["id", "chunk_table", "chunk_id", "error_class", "error_message",
            "retry_count", "failed_at", "last_retry_at"]
    payload = [dict(zip(cols, r, strict=True)) for r in rows]
    if fmt == "json":
        click.echo(_json.dumps(payload, default=str))
    else:
        for p in payload:
            click.echo(f"#{p['id']:6d}  {p['chunk_table']}:{p['chunk_id']}  "
                       f"{p['error_class']}  retries={p['retry_count']}  "
                       f"{p['failed_at']}")
            click.echo(f"        {p['error_message']}")


@main.command("retry-failed-embeddings")
@click.option("--chunk-table", default=None,
              help="restrict to message_chunks or attachment_chunks")
@click.pass_context
def retry_failed_embeddings(ctx, chunk_table):
    """Clear failed_embeddings rows so the embed worker re-attempts them."""
    from localmail.db import open_pool
    pool = open_pool(_dsn(ctx))
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            if chunk_table:
                cur.execute("DELETE FROM failed_embeddings WHERE chunk_table = %s",
                            (chunk_table,))
            else:
                cur.execute("DELETE FROM failed_embeddings")
            n = cur.rowcount
        conn.commit()
    finally:
        pool.close()
    click.echo(f"cleared {n} failed_embeddings rows")


def _dsn_from_ctx(ctx: click.Context) -> str:
    """DSN resolver: env override wins over config (useful for tests)."""
    override = os.environ.get("LOCALMAIL_DSN_OVERRIDE")
    if override:
        return override
    cfg = load_config(ctx.obj["config_path"])
    return cfg.database.dsn


@main.command("add-api-user")
@click.argument("username")
@click.option("--password", "password_opt", default=None,
              help="If omitted, prompt on TTY or read from stdin via --password-stdin.")
@click.option("--password-stdin", "password_stdin", is_flag=True, default=False,
              help="Read the password from stdin (no echo, no prompt). For "
                   "scripts and CI; refuses to run on a TTY to avoid silent "
                   "hangs.")
@click.option("--admin", "is_admin", is_flag=True, default=False,
              help="Create the user with is_admin=TRUE (admin-UI bootstrap).")
@click.pass_context
def add_api_user(
    ctx: click.Context,
    username: str,
    password_opt: str | None,
    password_stdin: bool,
    is_admin: bool,
) -> None:
    """Create a new API user. Password is hashed with argon2id.

    Newly-created users have no account grants — their `/v1/*` calls will
    return empty lists and 404s until ``localmail grant-account`` is used.
    """
    from localmail.api.auth import create_user
    if password_stdin and password_opt is not None:
        raise click.ClickException("--password and --password-stdin are mutually exclusive")
    if password_stdin:
        if sys.stdin.isatty():
            raise click.ClickException(
                "--password-stdin requires piped input; refusing to read from a TTY"
            )
        password = sys.stdin.readline().rstrip("\n")
        if not password:
            raise click.ClickException("--password-stdin: empty password")
    elif password_opt is not None:
        password = password_opt
    elif not sys.stdin.isatty():
        raise click.ClickException(
            "stdin is not a TTY; pass --password or --password-stdin"
        )
    else:
        password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        try:
            uid = create_user(conn, username, password)
            conn.commit()
        except psycopg.errors.UniqueViolation:
            raise click.ClickException(f"user {username!r} already exists")
        if is_admin:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE api_users SET is_admin = TRUE WHERE username = %s",
                    (username,),
                )
            conn.commit()
    click.echo(f"created user {username!r} (id={uid})")
    click.echo(
        f"note: no account grants yet. Use "
        f"`localmail grant-account {username} <account-name>` to give this "
        f"user read access to mail.",
        err=True,
    )


@main.command("remove-api-user")
@click.argument("username")
@click.pass_context
def remove_api_user(ctx: click.Context, username: str) -> None:
    """Delete an API user and all its tokens."""
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM api_users WHERE username = %s", (username,))
        if cur.rowcount == 0:
            raise click.ClickException(f"no such user: {username!r}")
        conn.commit()
    click.echo(f"removed user {username!r}")


@main.command("list-api-users")
@click.option("--with-grants", is_flag=True, default=False,
              help="Show each user's account grants below their name.")
@click.pass_context
def list_api_users(ctx: click.Context, with_grants: bool) -> None:
    """List configured API users, marking service principals and disabled rows.

    A ``[service]`` row is an API key's principal, not a person — see
    ``localmail list-api-keys``.
    """
    from localmail.api.acl import grants_for_user
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, username, disabled_at, is_service FROM api_users "
            "ORDER BY username"
        )
        rows = cur.fetchall()
        if not rows:
            click.echo("(no users)")
            return
        for uid, username, disabled_at, is_service in rows:
            marker = " [service]" if is_service else ""
            marker += " [disabled]" if disabled_at else ""
            click.echo(f"{username}{marker}")
            if with_grants:
                grants = grants_for_user(conn, uid)
                if not grants:
                    click.echo("  (no grants)")
                    continue
                for _aid, name, granted_at in grants:
                    click.echo(f"  {name} (granted {granted_at.date()})")


@main.command("add-api-key")
@click.argument("name")
@click.option("--grant", "grants", multiple=True, metavar="ACCOUNT",
              help="Account name this key may read; repeat for several.")
@click.pass_context
def add_api_key(ctx: click.Context, name: str, grants: tuple[str, ...]) -> None:
    """Create an API key for a machine consumer.

    The key is printed to stdout once and stored only as a SHA-256; it cannot
    be recovered afterwards. Everything else goes to stderr so a provisioning
    script can capture stdout verbatim.
    """
    from localmail.api.acl import resolve_account_id_by_name
    from localmail.api.admin import api_keys as svc
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        account_ids = []
        for account_name in grants:
            account_id = resolve_account_id_by_name(conn, account_name)
            if account_id is None:
                raise click.ClickException(f"no such account: {account_name!r}")
            account_ids.append(account_id)
        try:
            created = svc.create_key(conn, name=name, account_ids=account_ids)
        except svc.ApiKeyFieldError as e:
            raise click.ClickException(str(e))
        conn.commit()
    click.echo(created.raw_key)
    click.echo(
        f"created API key {created.name!r} (id={created.user_id}). "
        f"It is shown once — store it now.",
        err=True,
    )
    if not grants:
        click.echo(
            f"note: no account grants yet. Use "
            f"`localmail grant-account {created.name} <account-name>` to give "
            f"this key read access to mail.",
            err=True,
        )


@main.command("list-api-keys")
@click.pass_context
def list_api_keys(ctx: click.Context) -> None:
    """List API keys, their granted accounts, and when each was last used."""
    from localmail.api.admin import api_keys as svc
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        rows = svc.list_keys(conn)
    if not rows:
        click.echo("(no API keys)")
        return
    for row in rows:
        state = "active" if row.has_key else "no key"
        if row.disabled:
            state += ", disabled"
        if row.revoked:
            state += ", sessions revoked"
        last_used = row.last_used_at.strftime("%Y-%m-%d") if row.last_used_at else "never"
        click.echo(f"{row.name} [{state}] last-used={last_used}")
        click.echo(f"  accounts: {', '.join(row.account_names) or '(none)'}")


def _person_not_a_key(name: str) -> str:
    """The refusal for a person's username, naming what the operator typed (#462).

    The service layer words it by user id, which the operator never typed.
    """
    return f"{name!r} is a person's account, not an API key"


@main.command("revoke-api-key")
@click.argument("name")
@click.pass_context
def revoke_api_key(ctx: click.Context, name: str) -> None:
    """Revoke an API key, keeping its principal and account grants.

    Re-mint under the same name with `localmail add-api-key NAME`; the grants
    survive.
    """
    from localmail.api.acl import resolve_user_id_by_username
    from localmail.api.admin import api_keys as svc
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        user_id = resolve_user_id_by_username(conn, name)
        if user_id is None:
            raise click.ClickException(f"no such API key: {name!r}")
        try:
            svc.revoke_key(conn, user_id)
        except svc.NotAnApiKeyPrincipal:
            raise click.ClickException(_person_not_a_key(name))
        except svc.ApiKeyNotFound as e:
            raise click.ClickException(str(e))
        conn.commit()
    click.echo(f"revoked API key {name!r}")


@main.command("remove-api-key")
@click.argument("name")
@click.pass_context
def remove_api_key(ctx: click.Context, name: str) -> None:
    """Delete an API key's principal, its key, and its account grants."""
    from localmail.api.acl import resolve_user_id_by_username
    from localmail.api.admin import api_keys as svc
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        user_id = resolve_user_id_by_username(conn, name)
        if user_id is None:
            raise click.ClickException(f"no such API key: {name!r}")
        try:
            svc.delete_key_principal(conn, user_id)
        except svc.NotAnApiKeyPrincipal:
            raise click.ClickException(_person_not_a_key(name))
        except svc.ApiKeyNotFound as e:
            raise click.ClickException(str(e))
        conn.commit()
    click.echo(f"removed API key {name!r}")


@main.command("grant-account")
@click.argument("username")
@click.argument("account_name")
@click.pass_context
def grant_account_cmd(ctx: click.Context, username: str, account_name: str) -> None:
    """Grant USERNAME read access to ACCOUNT_NAME. Idempotent."""
    from localmail.api.acl import (
        grant_account,
        resolve_account_id_by_name,
        resolve_user_id_by_username,
        user_has_account,
    )
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        uid = resolve_user_id_by_username(conn, username)
        if uid is None:
            raise click.ClickException(f"no such user: {username!r}")
        aid = resolve_account_id_by_name(conn, account_name)
        if aid is None:
            raise click.ClickException(f"no such account: {account_name!r}")
        already = user_has_account(conn, uid, aid)
        grant_account(conn, uid, aid)
        conn.commit()
    if already:
        click.echo(
            f"user {username!r} already had access to account {account_name!r} "
            f"(id={aid}); no change"
        )
    else:
        click.echo(
            f"granted user {username!r} access to account {account_name!r} (id={aid})"
        )


@main.command("revoke-account")
@click.argument("username")
@click.argument("account_name")
@click.pass_context
def revoke_account_cmd(ctx: click.Context, username: str, account_name: str) -> None:
    """Revoke USERNAME's access to ACCOUNT_NAME."""
    from localmail.api.acl import (
        resolve_account_id_by_name,
        resolve_user_id_by_username,
        revoke_account,
    )
    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        uid = resolve_user_id_by_username(conn, username)
        if uid is None:
            raise click.ClickException(f"no such user: {username!r}")
        aid = resolve_account_id_by_name(conn, account_name)
        if aid is None:
            raise click.ClickException(f"no such account: {account_name!r}")
        affected = revoke_account(conn, uid, aid)
        conn.commit()
    if affected == 0:
        click.echo(
            f"user {username!r} did not have access to account {account_name!r} "
            f"(id={aid}); no change"
        )
    else:
        click.echo(
            f"revoked user {username!r} access to account {account_name!r} (id={aid})"
        )


@main.command("rotate-tls")
@click.option("--cert", "cert_path", required=True, type=click.Path(path_type=Path))
@click.option("--key", "key_path", required=True, type=click.Path(path_type=Path))
@click.option("--hostname", default="localhost", show_default=True)
@click.option("--force", is_flag=True, default=False,
              help="Overwrite existing cert/key without prompting.")
def rotate_tls(cert_path: Path, key_path: Path, hostname: str, force: bool) -> None:
    """Generate (or regenerate with --force) a self-signed TLS cert + key."""
    from localmail.serve.tls import (
        cert_fingerprint_sha256_hex,
        ensure_self_signed_cert,
        rotate_self_signed_cert,
    )
    if force and (cert_path.exists() or key_path.exists()):
        rotate_self_signed_cert(
            cert_path=cert_path, key_path=key_path, hostname=hostname,
        )
    else:
        ensure_self_signed_cert(
            cert_path=cert_path, key_path=key_path, hostname=hostname,
        )
    fp = cert_fingerprint_sha256_hex(cert_path=cert_path)
    click.echo(f"cert: {cert_path}")
    click.echo(f"key:  {key_path}")
    click.echo(f"sha256 fingerprint: {fp}")


@main.command("serve")
@click.option("--bind", default="127.0.0.1", show_default=True,
              help="Interface to bind. Use 0.0.0.0 to expose to the network.")
@click.option("--port", default=8443, type=int, show_default=True)
@click.option("--tls-cert", "tls_cert", default=None, type=click.Path(path_type=Path))
@click.option("--tls-key", "tls_key", default=None, type=click.Path(path_type=Path))
@click.option("--no-tls", is_flag=True, default=False,
              help="Disable TLS. Only valid when --bind is 127.0.0.1.")
@click.pass_context
def serve_cmd(
    ctx: click.Context,
    bind: str,
    port: int,
    tls_cert: Path | None,
    tls_key: Path | None,
    no_tls: bool,
) -> None:
    """Run the HTTPS API server."""
    # First statement in the body, ahead of every gate this command can exit
    # through — the deferred `import uvicorn` below, the `--no-tls` usage check,
    # `load_config`, and the schema check. A diagnostic emitted after a raise is
    # a diagnostic never emitted, and each of those gates shares a plausible
    # cause with an unreadable version: a partial `uv sync` that dropped the
    # dist-info can equally have dropped `uvicorn`, and a host mid-deploy can
    # equally be missing its config. Same reasoning `Daemon.__init__` acts on.
    # The report is deduped per process, so `create_app`'s call stays silent
    # (#295).
    log_version_diagnostic(logging.getLogger("localmail.serve"), __version_diagnostic__)

    import uvicorn
    from localmail.db import pending_migrations
    from localmail.serve.app import create_app
    from localmail.serve.tls import ensure_self_signed_cert

    if no_tls and not _is_loopback_bind(bind):
        raise click.ClickException(
            "--no-tls is only valid when --bind resolves to a loopback address"
        )

    from localmail.config import AuthConfig, DaemonConfig, McpConfig, ServeConfig
    override = os.environ.get("LOCALMAIL_DSN_OVERRIDE")
    if override:
        cfg = None
        dsn = override
        serve_cfg = ServeConfig()
        auth_cfg = AuthConfig()
        daemon_cfg = DaemonConfig()
        mcp_cfg = McpConfig()
        gmail_secrets = None
        imports_cfg = None
        attachments_root = None
    else:
        cfg = load_config(ctx.obj["config_path"])
        dsn = cfg.database.dsn
        serve_cfg = cfg.serve
        auth_cfg = cfg.auth
        daemon_cfg = cfg.daemon
        mcp_cfg = cfg.mcp
        gmail_secrets = (
            cfg.gmail_oauth.client_secrets_file if cfg.gmail_oauth else None
        )
        imports_cfg = cfg.imports
        attachments_root = cfg.attachments.root

    try:
        pending = pending_migrations(dsn)
    except Exception as exc:
        raise click.ClickException(
            f"could not check schema: {exc}. Is Postgres reachable?"
        ) from exc
    if pending:
        raise click.ClickException(
            "database is missing migrations: "
            + ", ".join(pending)
            + ". Run `localmail init-db` first."
        )

    try:
        from localmail.search import create_searcher
        # Pin the searcher to the same DSN the rest of serve uses. In the
        # LOCALMAIL_DSN_OVERRIDE branch `cfg` is None (create_searcher loads the
        # default config for search tunables) but `dsn` is the override, so the
        # searcher can never query a different database than serve itself.
        searcher = create_searcher(cfg, dsn=dsn)
    except Exception as exc:
        click.echo(f"warning: search disabled ({exc})", err=True)
        searcher = None

    if searcher is not None and searcher._reranker is not None:
        _warm_reranker_in_background(searcher._reranker)

    app = create_app(
        db_dsn=dsn,
        searcher=searcher,
        serve_config=serve_cfg,
        auth_config=auth_cfg,
        gmail_client_secrets_file=gmail_secrets,
        daemon_config=daemon_cfg,
        daemon_config_path=ctx.obj["config_path"],
        enable_control_socket=serve_cfg.supervise_daemon,
        imports_config=imports_cfg,
        attachments_root=attachments_root,
        enable_mcp=mcp_cfg.enabled,
        mcp_config=mcp_cfg,
    )

    if no_tls:
        click.echo(f"serving HTTP on {bind}:{port}", err=True)
        uvicorn.run(app, host=bind, port=port, log_level="info")
        return

    cert_path = tls_cert or Path.home() / ".config" / "localmail" / "tls" / "cert.pem"
    key_path = tls_key or Path.home() / ".config" / "localmail" / "tls" / "key.pem"
    if tls_cert is None and not _is_loopback_bind(bind):
        click.echo(
            f"warning: --bind {bind} accepts non-loopback traffic but no --tls-cert "
            "was given; using a self-signed cert. Clients must pin its fingerprint "
            "(see `rotate-tls --force` and the printed sha256).",
            err=True,
        )
    ensure_self_signed_cert(
        cert_path=cert_path, key_path=key_path,
        hostname=bind if bind != "0.0.0.0" else "localhost",
    )
    click.echo(f"serving HTTPS on {bind}:{port}", err=True)
    click.echo(f"cert: {cert_path}", err=True)
    uvicorn.run(
        app, host=bind, port=port, log_level="info",
        ssl_certfile=str(cert_path), ssl_keyfile=str(key_path),
    )


@main.command("list-failed-extractions")
@click.option("--limit", type=int, default=50)
@click.option(
    "--format", "fmt",
    type=click.Choice(["text", "json"]), default="text",
)
@click.pass_context
def list_failed_extractions(ctx: click.Context, limit: int, fmt: str) -> None:
    """Show recent failed_extractions rows.

    Each row represents a blob for which text extraction failed.  Use
    ``retry-failed-extractions`` to clear rows so the worker re-attempts them.
    """
    from localmail.db import open_pool
    pool = open_pool(_dsn(ctx))
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT encode(sha256,'hex'), extractor, error_class, "
                "error_message, retry_count, failed_at, last_retry_at "
                "FROM failed_extractions "
                "ORDER BY failed_at DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
    finally:
        pool.close()
    cols = ["sha256_hex", "extractor", "error_class", "error_message",
            "retry_count", "failed_at", "last_retry_at"]
    payload = [dict(zip(cols, r, strict=True)) for r in rows]
    if fmt == "json":
        click.echo(_json.dumps(payload, default=str))
    else:
        for p in payload:
            click.echo(
                f"{p['sha256_hex'][:12]}  {p['extractor']}  "
                f"{p['error_class']}  retries={p['retry_count']}  "
                f"{p['failed_at']}"
            )
            click.echo(f"    {p['error_message']}")


@main.command("retry-failed-extractions")
@click.option(
    "--sha256", "sha256_hex", default=None,
    help="Restrict to one blob (full hex sha256); clears all rows when omitted.",
)
@click.pass_context
def retry_failed_extractions(ctx: click.Context, sha256_hex: str | None) -> None:
    """Clear failed-extraction state so the extract worker re-attempts blobs.

    Removes both ``failed_extractions`` (poison-pill) rows and
    ``transient_extractions`` (stuck-transient, #153) counter rows so a blob
    that exhausted either budget becomes eligible again — e.g. after fixing a
    parser bug or a misconfigured HF token. Without ``--sha256`` every row in
    both tables is removed; with ``--sha256 HEX`` only the single matching blob.
    """
    from localmail.db import open_pool
    pool = open_pool(_dsn(ctx))
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            if sha256_hex:
                cur.execute(
                    "DELETE FROM failed_extractions "
                    "WHERE sha256 = decode(%s,'hex')",
                    (sha256_hex,),
                )
                n = cur.rowcount
                cur.execute(
                    "DELETE FROM transient_extractions "
                    "WHERE sha256 = decode(%s,'hex')",
                    (sha256_hex,),
                )
                n_transient = cur.rowcount
            else:
                cur.execute("DELETE FROM failed_extractions")
                n = cur.rowcount
                cur.execute("DELETE FROM transient_extractions")
                n_transient = cur.rowcount
        conn.commit()
    finally:
        pool.close()
    click.echo(
        f"cleared {n} failed_extractions rows, "
        f"{n_transient} transient_extractions rows"
    )


@main.command("grant-admin")
@click.argument("username")
@click.pass_context
def grant_admin_cmd(ctx: click.Context, username: str) -> None:
    """Grant admin privileges to USERNAME (shell-only bootstrap path)."""
    from localmail.api.admin.auth import UserNotFound, grant_admin
    from localmail.api.admin.users import UserFieldError

    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        try:
            grant_admin(conn, username=username)
        except (UserNotFound, UserFieldError) as exc:
            raise click.ClickException(str(exc))
    click.echo(f"granted admin to {username!r}")


@main.command("revoke-admin")
@click.argument("username")
@click.pass_context
def revoke_admin_cmd(ctx: click.Context, username: str) -> None:
    """Revoke admin privileges from USERNAME."""
    from localmail.api.admin.auth import UserNotFound, revoke_admin

    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        try:
            revoke_admin(conn, username=username)
        except UserNotFound as exc:
            raise click.ClickException(str(exc))
    click.echo(f"revoked admin from {username!r}")


@main.command("revoke-admin-sessions")
@click.argument("username")
@click.pass_context
def revoke_admin_sessions_cmd(ctx: click.Context, username: str) -> None:
    """Invalidate every outstanding credential for USERNAME.

    Bumps `api_users.sessions_invalidated_at` to now(), so any credential
    minted before this moment stops working: admin cookies (redirected to
    /admin/login), bearer tokens on every /v1/* endpoint and /mcp — which
    signs USERNAME out of the desktop GUI — and OAuth refresh tokens, so an
    agent cannot mint a replacement access token. USERNAME simply logs in
    again to get working credentials.

    Admin privileges themselves are unaffected — use `revoke-admin` for that.
    """
    from localmail.api.admin.auth import UserNotFound, revoke_admin_sessions

    with psycopg.connect(_dsn_from_ctx(ctx)) as conn:
        try:
            revoke_admin_sessions(conn, username=username)
        except UserNotFound as exc:
            raise click.ClickException(str(exc))
    click.echo(f"revoked outstanding sessions for {username!r}")


if __name__ == "__main__":
    main()
