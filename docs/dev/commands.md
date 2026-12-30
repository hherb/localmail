# Commands: why each one behaves as it does

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

**`--config` reaches every command via `ctx.obj["config_path"]` (#245).** The
shared `cli._dsn(ctx)` takes the click context; it used to be zero-argument and
call `load_config()` with no path, so **nine** commands (`extract-backfill`,
`embed-backfill`, `lang-backfill`, `search-status`, `estimate-upgrade`,
`list-failed-embeddings`, `retry-failed-embeddings`, `list-failed-extractions`,
`retry-failed-extractions` — the issue named five, the four `_dsn`-only ones
were equally affected) silently ran against `~/.config/localmail/config.toml`:
a different database, a different attachment root. Making the context a
parameter means a new command cannot omit it without a `TypeError`. Pinned for
every command by `tests/test_cli_config_path.py`, which probes the DSN that
reaches `open_pool`/`psycopg.connect`. `search.create_searcher(cfg=None)` still
falls back to a no-path `load_config()` — that is the library default, where no
click context exists, and is why `secrets.configure`'s pin is kept.

**`--version` is the second reader of `localmail.__version__`, after
`/v1/version` (#279).** The manual's *install-verification* step tells users to
run it, and it printed a usage error — failing at the one point where a user
cannot tell a broken install from a missing flag. It also closes a real
diagnostic gap: it is the only `localmail` command that reports the version, so
on a host running just the sync daemon reading it meant starting `serve` for
`/v1/version`. (`uv pip show localmail` still works — the claim is about the
CLI's own surface, not about the value being unobtainable.) **The version is
never detected by click**: a bare `@click.version_option()` makes click read
the distribution metadata a *second* time, independently of `__version__`, and
the two disagree exactly where the resolution guards earn their keep — on a
tree that was never installed click raises `RuntimeError` where every other
reader degrades to `UNKNOWN_VERSION`.

**#291 replaced the decorator outright**, so `@click.version_option` is now
forbidden in `cli.py` **in every spelling**, not merely required to carry
`__version__`. Two independent reasons, and the first is the new one: click's
own callback prints and exits without ever consulting *why* the version is what
it is, so even the compliant `@click.version_option(__version__)` printed
`0.0.0+unknown` and said nothing. See the `version_report` section below.

**Three pins, each of which was weaker than it read** (review of #289 — every
one was proven by mutation, so do not relax them back):

- The value assertions anchor the *tail* of the output (`_printed_version`),
  because `__version__ in output` is also satisfied by `0.3.0-dev` and
  `0.3.0+local` on a `0.3.0` install — the wrong answers the flag exists to
  rule out.
- The derivation pin was a source regex ending `[,)]`, not `\b` — `\b` stops at
  the identifier and ignores a trailing ` + "-dev"`. **#291 retired the regex
  for a behavioural pin**: it rebinds `localmail.cli.__version__` and asserts
  the flag prints the rebound value. That is why `_print_version` reads the
  module attribute at call time; the decorator froze it at *decoration* time,
  which made it a literal from the callback's point of view (the mutation
  proves it — the pin fails against the old decorator with
  `assert '<installed version>' == '9.9.9+sentinel'`). It catches an
  f-string-assembled version too, which no regex reliably does.
- The config-free pin's `list-accounts` negative control asserts the
  `FileNotFoundError`'s **filename**, not just its class. `list-accounts` raises
  that from the *default* path too, so on any host without
  `~/.config/localmail/config.toml` — i.e. CI — the class check passed whether
  or not `$LOCALMAIL_CONFIG` was read at all. The DB half is asserted
  structurally by the `forbid_db` fixture; `exit_code == 0` tested nothing while
  Postgres was reachable, which it is on CI and both deployments.

**An unresolvable version is reported, not passed off as an answer (#291).**
`localmail --version` printed `0.0.0+unknown` with exit 0 and nothing on
stderr — "the version could not be determined", in a format indistinguishable
from success, at the one moment an operator is diagnosing a broken install. The
sentinel existed in `__init__.py` and was surfaced nowhere.

- The rule is [src/localmail/version_report.py](../../src/localmail/version_report.py):
  `UNKNOWN_VERSION` (named, not repeated — it had been written out twice and
  quoted in a comment), `VersionSource`, `resolve_version`, and the pure
  `unknown_version_diagnostic`. `__init__.py` resolves **once** and exports the
  three projections of that resolution (`__version__` / `__version_source__` /
  `__version_diagnostic__` — see the bullet below); re-deriving any of them per
  reader is the footgun the bare decorator carries. Everything else
  `version_report` exports is aliased private there and `_resolved` is `del`'d,
  so `localmail` gains no public second way to ask the same question.
- **The three failure causes are kept apart because the remedies differ**, which
  is the only reason to read the line: `NOT_INSTALLED` (no dist-info) wants an
  install, `METADATA_INCOMPLETE` (dist-info present, no `Version:`) wants a
  reinstall *over* it, `METADATA_UNREADABLE` (#296 — the read itself raised)
  wants the cause line read **first**, since the catch behind it is broader than
  any single remedy can speak to. `uv sync` does not repair the second. They
  used to collapse to one string.
- **The unreadable remedy defers to the cause line, deliberately.** `MemoryError`,
  `RecursionError` and anything a third-party `sys.meta_path` finder raises are
  all `Exception` subclasses reaching that branch, and none of them is a corrupt
  METADATA. The wording asserted a faulty filesystem for every one of them, which
  would send an OOMing host to `fsck` a healthy volume — the "causes are kept
  apart because remedies differ" principle inverted at the point #296 added a
  cause. Do not restore an unconditional filesystem claim here; the honest move
  when the catch is broad is to name the observation and let `cause:` diagnose.
- **`NOT_INSTALLED` is not reached by `python -m localmail` from a checkout** —
  the src layout makes that a `ModuleNotFoundError` first, and the 2B.4
  supervisor runs `sys.executable -m localmail` against an interpreter where the
  package is installed. The reachable shapes are the sources imported without
  their metadata (`PYTHONPATH=src`, a vendored copy) and a dist-info removed by
  a partial sync. The earlier claim that the supervisor path exercised this was
  wrong in three places and is corrected; do not reinstate it.
- **The remedy lives on the `VersionSource` member, not in a dict beside it.**
  A `dict[VersionSource, str]` read with `.get()` returns `None` for an unmapped
  member, and `None` is also how the module says "healthy, stay quiet" — a cause
  added without a message would report a broken install as fine, i.e. #291 one
  level up. Declared as a member payload, omitting it raises `TypeError` at
  **class creation**, so the common slip cannot reach CI at all. Same
  by-construction call as `ExtractedText.__post_init__` (#249/#266) and
  `_HttpJsonRewriter.base_url_setting` (#235).
  `test_every_unknown_source_has_a_diagnostic` remains as the backstop for the
  one thing construction cannot catch: a member written `("x", None)` on purpose.
  The member *values* are debugging aids, **not** a wire contract — nothing
  serialises or parses them (contrast `rewrite_note_code`).
- **The version line stays on stdout; the diagnostic goes to stderr.** That is
  why the fix is not `version_option(message=…)`, whose message is echoed to
  stdout: `--version` is scripted (it is the manual's install-verification
  step), and a warning on stdout breaks every naive parser of it. Pinned by
  `test_cli_version_flag_keeps_the_diagnostic_off_stdout`.
- **Exit stays 0 on the unknown path** — an explicit decision. A non-zero status
  would break every script using `--version` as a liveness check, and it argues
  against the deliberate choice to degrade gracefully rather than raise the way
  click's own lookup does. The stderr line carries the diagnosis.
- **stdout's `%(prog)s, version %(version)s` shape is pinned separately** by
  `test_cli_version_line_keeps_click_s_documented_format`, and that separation
  is load-bearing: `_printed_version` uses `rpartition`, which returns the whole
  string when the separator is absent, so a bare `0.3.0`, the real line, and
  `nonsense, version 0.3.0` all reduce to the same token. Every value assertion
  in the module survives deleting the documented prefix; only that one test does
  not.
- **The `resilient_parsing` early return is pinned** by
  `test_cli_version_flag_stays_silent_during_completion`. click sets that flag
  while resolving shell completions; without the guard the version line is
  echoed into the completion protocol stream, so `localmail --version <TAB>`
  offers it as a candidate. Deleting the clause otherwise leaves the suite green.
- **`_mentions_version_option` walks the AST, not the text.** The rationale for
  banning that decorator necessarily quotes its spelling — in a comment beside
  the replacement option *and* in `_print_version`'s docstring — and #279's
  regex-over-stripped-comments approach handled the comment but not the
  docstring, so writing the reason down broke the pin that enforces it (it did,
  once, during #291). Prose is not code, and the AST is where that distinction
  already lives. It covers `daemon_cli.py` as well as `cli.py`: that module
  defines a second click group mounted by `main.add_command(daemon_group)`, so a
  `version_option` there would attach to the same CLI from outside the pin.
- **Test helpers take `result.stdout`, never `result.output`.** Since click
  **8.2** `output` interleaves stdout and stderr in write order, so
  `_printed_version`'s tail anchor started reading from whichever stream spoke
  last — and the diagnostic contains the word "version". 8.2 is also why
  `pyproject.toml` floors `click>=8.2`: `CliRunner` gained separately-captured
  stderr there, and on 8.1 the four stderr assertions raise `ValueError: stderr
  not separately captured` instead of failing honestly. The runtime is fine on
  8.1 — this floor is the *tests'*.
- **`import must not fail` is enforced against every exception, not one (#296).**
  `importlib.metadata.version` reads `METADATA` as UTF-8 through a
  `suppress(...)` list covering neither `UnicodeDecodeError` nor a generic
  `OSError`, so a file in another encoding — or an EIO on a network-mounted
  `site-packages` — propagated out of `import localmail` and killed **every**
  entry point with a bare traceback: CLI, `serve`, daemon, MCP, and `--version`
  itself, the one command whose purpose is diagnosing a broken install.
  Reproduced end-to-end with a latin-1 byte in a
  `localmail-9.9.9.dist-info/METADATA` placed ahead on `sys.path`. The shipped
  `METADATA` is pure ASCII today (`[project]` declares no `readme`), so the
  truncation variant was latent; the encoding and `OSError` variants were live.
  - **The broad `except Exception` is defensible only because it reports what it
    caught.** `ResolvedVersion.unreadable(exc)` renders it onto `.detail` and the
    line carries it as `cause:`. The rendering is `traceback.format_exception_only`,
    **not** `type(exc).__name__`: a bare `OSError` cannot separate EIO (hardware)
    from ESTALE (remount) from EACCES (`chmod`) — three different remedies, i.e.
    exactly the distinction this module exists to preserve — and the type name
    also loses the filename and the decode offset that #296's own reproduction
    turns on. It retains **no frame references**, which matters because `detail`
    becomes a module global at import; a traceback would pin frames for the
    process's life. The type name still leads, which is `failure_pacing.py`'s
    point (`str(exc)` alone is empty for much of what fails here). A discarded
    exception would be a silent catch, i.e. #291 wearing a third hat.
  - **The rendering rule lives on `ResolvedVersion.unreadable`, not at the catch
    site**, so a second catch cannot re-decide it — the one-authority argument
    `pgtext.strip_nuls` and `text_empty.is_blank` already make.
  - **It renders the whole `__cause__`/`__context__` chain, not the outermost
    exception (#303).** `format_exception_only` formats one exception, so
    `raise RuntimeError("finder failed") from OSError(5, …, "/nfs/…/METADATA")`
    rendered as `cause: RuntimeError: finder failed` — the errno and filename
    gone, i.e. the rendering discarding exactly what it was chosen over a type
    name to keep, under a remedy that says "read the cause below first". A
    wrapper is the normal shape for the third-party `sys.meta_path` finder the
    docstring names as reachable. The rule is the pure
    `version_report.render_exception_chain`, outermost first, joined by
    `_CHAIN_SEPARATOR`.
    - **Three bounds, because this runs on the import path inside a handler that
      may not fail**: `_MAX_CHAIN_LINKS` (5) ends a pathological wrapper stack,
      an identity set ends a `__context__` cycle (reachable — an exception
      re-raised while its own cause is handled), and `_MAX_DETAIL_CHARS` still
      applies **to the joined result**, so the ceiling is not silently five
      times looser. All four are mutation-pinned. The bound test asserts against
      `_MAX_DETAIL_CHARS + len(_TRUNCATION_MARKER)`, **not** a round number: at
      the shipped values a per-link ceiling renders 1014 characters, so the
      literal `1_000` it used to carry caught that regression by 14 characters —
      a margin shortening `_CHAIN_SEPARATOR` would silently spend.
    - **A walk cut short by either of the first two ends in
      `_TRUNCATION_MARKER`** (review follow-up to #303). The end it drops is the
      *innermost*, which is where the errno and the filename are, so an unmarked
      truncation hands over a degraded cause in a shape indistinguishable from a
      complete one — under a remedy line that says to read it first, i.e. #291's
      defect one layer down. The marker is **named once** and shared with the
      character ceiling: one that appeared for one truncation and not the other
      would teach the reader that an unmarked line is complete. A chain ending
      naturally gains nothing, which keeps the common unwrapped rendering
      byte-identical.
    - **`__suppress_context__` is honoured**, so `raise X from None` prints no
      chain: the author detached it deliberately and `traceback` agrees. The
      walk follows `__cause__` first, then `__context__` unless suppressed —
      following only `__cause__` would miss most real wrappers, since a bare
      `raise` inside an `except` sets the context, not the cause.
    - **The link test is `is not None`, never `or`** (review follow-up to #303).
      An exception whose class defines `__bool__`/`__len__` is falsy while being
      perfectly present, and `or` skipped it — this rendering dropping the
      exception that names the fault, which is the whole of #303, reintroduced
      by the walk added to fix it. The fallback cannot cover for it either:
      assigning `__cause__` sets `__suppress_context__`, so a skipped cause is
      lost rather than replaced by the context. Read lazily, so a hostile
      `__context__` is not touched once a cause has answered.
    - **Each link is rendered in its own `try`** (`render_one_exception`), so one
      hostile link costs its own detail rather than the whole chain's; the outer
      guard in `unreadable` remains, because reading `__cause__` off a hostile
      object can raise too. An unwrapped exception gains **no** separator and no
      empty link — pinned, since both shapes #296 reproduced are unwrapped and a
      chain walk must not change every real rendering to buy an unseen case.
  - **`Exception`, never `BaseException`**, and `PackageNotFoundError` must stay
    **ahead** of it: it is a `ModuleNotFoundError` subclass, so reordering the
    two silently reclassifies every uninstalled tree as a corrupt one and sends
    the operator to `fsck` instead of `uv sync`. Both pinned.
  - **This site carries no `# noqa: BLE001`, and neither do most of its
    siblings.** Of the 79 `except Exception` sites in `src/`, **14 carry the
    directive and 65 do not** — so there is no convention here in either
    direction, and this site is with the majority rather than diverging from
    anything. (An earlier wording said "fourteen sibling broad catches do,
    that is a divergence", which counted correctly and framed it backwards.)
    Nor is the directive inert on principle: BLE001 is **not** in ruff 0.11's
    default set but **is** from 0.16, and this tree has been run with both
    (`.ruff_cache/` holds each) — so "inert under the pinned ruff but live under
    newer ones" was self-refuting, since being live under newer ones *is* it
    entering the default set. **Nothing pins a ruff version**: there is no ruff
    in `pyproject.toml`, none in `uv.lock`, no `[tool.ruff]` section, and no
    lint step in either CI workflow. #285 (open) decides whether ruff gates CI
    at all; revisit this bullet with it.
    The earlier claim that writing `# noqa` inside this comment would itself
    create a directive is **wrong as applied**: a directive binds to its own
    line, and this comment is not on the `except` line. A *trailing* comment on
    that line would suppress.
  - **The reporting step is guarded too, and that is not decoration.**
    `traceback.format_exception_only` is not total — it calls `.rstrip()` on
    `SyntaxError.text` unconditionally, so an exception carrying a non-`str`
    there makes the renderer raise — and it allocates (a `TracebackException`,
    a `StackSummary` per chain link, `linecache` reads), which is what fails
    again under the very `MemoryError` the remedy text names. Running unguarded
    *inside* the handler, it propagated straight back out and killed `import
    localmail`: #296's defect restored by #296's own fix, and violently — the
    unguarded form takes the interpreter down with "lost sys.stderr", and takes
    pytest itself down with an `INTERNALERROR`. `unreadable` therefore renders
    in a `try`, falling back to the bounded pre-#296 `type(exc).__name__`, so
    the cause degrades rather than being lost. The rendering is also **capped**
    (`_MAX_DETAIL_CHARS`, 500): `detail` becomes a module global for the life of
    the process and is logged in full at every startup, while
    `format_exception_only` embeds the whole of `str(exc)` plus every PEP 678
    note — both chosen by whatever raised.
  - **`ResolvedVersion.__post_init__` enforces three pairings, not one.** The
    `detail` ⟺ `METADATA_UNREADABLE` biconditional is the one #301 shipped; the
    other two are rules the field's own comment already claimed and nothing
    checked. A **blank** detail is rejected (`is not None` admitted `""`, which
    rendered a bare `cause:` line — verbatim the "reads as if a detail were
    withheld" outcome the guard exists to prevent). And a **failed source must
    carry the sentinel**: `unresolvable(INSTALLED)` otherwise yielded
    `__version__ = "0.0.0+unknown"` with `__version_diagnostic__ = None`, which
    is #291's shape exactly, in the module written to end it. That rule is
    **one-directional on purpose** — the converse would fail `import localmail`
    for a pyproject that ever declared `0.0.0+unknown`, over a cosmetic
    collision, and import not failing is this module's first rule.
    - **Because that blank check *raises*, `unreadable`'s fallback tests
      `rendered.strip()`, not truthiness** (review follow-up to #303). A bare
      `or` catches only `""`; `"   "` is truthy and sails through to the raise —
      `import localmail` dying inside the handler written to stop `import
      localmail` dying. Unreachable through the real renderer today, and pinned
      anyway, because what makes it unreachable is that `_CHAIN_SEPARATOR`
      happens to contain letters: the guard's correctness rested on a constant it
      does not own. Mutation-pinned (restoring the `or` raises `ValueError`).
  - **An empty remedy on a `VersionSource` member is rejected at class
    creation** by the module-level `reject_empty_diagnostic`, which
    `VersionSource.__new__` is the only caller of. A member written
    `("new-cause", "")` supplies both payload elements, so the signature is
    satisfied and no `TypeError` fires — and `log_version_diagnostic`'s falsy
    guard then discards it, reporting a broken install as healthy. That is #291
    one level up, i.e. precisely what declaring the remedy on the member is
    supposed to make impossible. It is a **module-level function rather than an
    inline check** because enum machinery replaces `__new__` after class
    creation, so no test can reach the production one to prove the rule fires
    for a *future* member.
- **Every entry point reports an unresolvable version at startup (#295, #304).**
  #291 fixed `--version` and only that, leaving `__version_source__` with exactly
  one reader — so on a headless host `serve` and `run` shipped the sentinel in
  silence, `/v1/version` answered `0.0.0+unknown` as if it were a version, and
  the GUI rendered it. #291 verbatim, one reader over.
  - The rule is `version_report.log_version_diagnostic(log, diagnostic)` — one
    ERROR, or nothing — called by `serve_cmd`, `create_app`, `run_cmd`,
    `Daemon.__init__`, and the `main` **group callback**. Shared so they cannot
    drift to different levels or wordings. The CLI's `--version` is deliberately
    **not** a caller: its stderr goes through click because its stdout is the
    machine-readable line, and its option is eager and exits inside its own
    callback, so the group callback never runs for it (pinned).
  - **#304 was the reach gap, and it was the one that mattered operationally.**
    #295 wired the report to the two entry points it named; the other **36** of
    38 commands caught an unresolvable version and surfaced it nowhere. Since
    #296 deliberately traded a loud crash for graceful degradation, that made a
    cron `localmail sync` on a host with a failing `site-packages` mount run to
    completion with exit 0 and say nothing — where before #296 it failed loudly
    on the first night. The RED test reproduced the headline exactly: **36
    failures**, one per command.
    - **`cli.SELF_REPORTING_COMMANDS` (`{"run", "serve"}`) is what the group
      callback steps aside for — and the two are in it for different reasons.**
      Only `run`'s is about formatting: `run_cmd` calls `basicConfig` before it
      reports, so reporting for it in the group callback would win the
      per-process dedup with an *earlier, unformatted* line and silently
      downgrade it. **`serve` does not configure logging first** — it reports as
      the first statement in its body, ahead of the deferred `import uvicorn`,
      so its line goes through `logging.lastResort` exactly as the group
      callback's would; what it keeps is the `localmail.serve` **logger name**,
      which says *which* process is broken on a host running both planes.
      Verified by mutation: dropping `serve` from the set fails three existing
      ordering pins, and the failure names `localmail` vs `localmail.serve`. An
      earlier wording here (and in `cli.py`) said both commands "configure
      logging first"; that was false for `serve` and contradicted
      `log_version_diagnostic`'s own docstring two sections down, which reasons
      from `serve` *not* having configured logging. Do not restore it.
    - **Only one drift direction is survivable, so the set is derived and
      compared, never trusted.** A command listed but not reporting goes
      **silent** (#304 reopened for exactly the long-running processes #295 was
      about); a command reporting but not listed merely loses its logger name
      (and, for `run`, its formatting).
      `test_the_skip_set_is_exactly_the_commands_that_report_themselves` reads
      the **live** `main.commands` registry — so a command added later is in
      scope without anyone updating a list — and decides by walking each
      callback's **AST**, not its text: the reason for the rule is written in
      comments beside it, and #291 already paid for the lesson that a text match
      cannot tell prose from code. Mutation-pinned in both directions, plus a
      third mutation proving a prose mention does *not* count.
    - **A help request is skipped, and all four shapes are now pinned (#307).**
      The callback used to fire for `localmail <cmd> --help` — click resolves
      the subcommand before applying its `--help` — while bare `localmail`,
      `localmail --help` and an unknown command stayed silent, because
      `no_args_is_help` short-circuits ahead of it. Help does no archive work
      and touches neither config nor DB, and the line landed ahead of the text
      the operator had explicitly asked to read; the decision was to quieten
      the odd one out rather than make the other three loud. `--version` still
      reports, being the command whose whole job is diagnosing the install.
      - The rule is the pure
        [src/localmail/cli_help_request.py](../../src/localmail/cli_help_request.py)`::is_help_request`,
        shaped like `account_names.py::account_name_error`. It reads
        `ctx.help_option_names` rather than spelling `--help` (click lets a
        project add `-h`) and stops at a bare `--`, since click would not treat
        a later token as the option either. **Known imprecision, deliberate**:
        a help token consumed as an option *value* reads as a help request,
        because judging otherwise means knowing every option's arity — a second
        parser to keep in step with the first, for the cost of one suppressed
        diagnostic on a pathological invocation.
      - **The callback cannot answer this itself**, which is why there is a
        `_HelpAwareGroup`: by the time click runs the group callback the
        resolved subcommand's own arguments are off the context (`ctx.args` is
        empty whether or not `--help` was typed). They are still in place one
        frame out, in `Group.invoke`, so the *question* is asked there and the
        verdict passed via `ctx.meta`; the **report stays in the callback**,
        beside the `SELF_REPORTING_COMMANDS` skip it shares a decision with. A
        nested group's help (`localmail daemon status --help`) arrives as the
        root's pending `['status', '--help']`, which the scan covers and a rule
        reading only the first pending argument would miss.
      - **The three shapes that were already quiet are pinned too**, since
        their silence is a side effect of click's parse order rather than a
        choice — an `invoke_without_command=True` would flip them loud with
        nothing failing. And a **positive control** (`localmail sync` still
        reports) guards the other direction: a rule matching too broadly
        reopens #304 for the 36 commands it was filed about, and every
        quiet-shape assertion would still pass. Mutation-pinned — forcing
        `is_help_request` to `True` fails 43 tests, including the reach pins.
  - **The severity word is derived from the level, not written beside it
    (#302).** All three remedies opened with `warning:` while the record was an
    ERROR, so journald showed `ERROR … warning: …` and an operator told to grep
    for one found the other. `_SEVERITY_PREFIX` is now
    `logging.getLevelName(_REPORT_LEVEL).lower()`, so the two cannot be changed
    apart — the one-authority call again. The pin reads the word back off a
    record the module actually emitted rather than comparing against a literal
    `"error"`, which would pass against a remedy set and a level that agree with
    the literal and not with each other.
    - **Most paths print no level at all, which is why the word carries weight.**
      `run_cmd` has called `basicConfig`; `serve`, and the group callback that
      covers the other 36, have not, and nothing they import does — so those
      records go out through `logging.lastResort`: stderr, message only, no
      level, no timestamp, no logger name. Configuring logging in the group
      callback to fix that was **rejected**: it precedes every command, and
      installing a root handler for every one of them changes far more than the
      line it would format. The level still matters where it is not decoration —
      `run` after `basicConfig`, `create_app` under uvicorn's `dictConfig`, and
      any embedder constructing `Daemon` directly.
  - **`--version` survives the *other* broken install too (#305, closed).**
    The broad catch buys an unreadable METADATA only: `cli.py` imports the
    daemon — and so `sqlparse`, `psycopg`, `keyring` — at module scope, so a
    partial `uv sync` that dropped any third-party dependency killed every
    command with a bare traceback before click parsed a flag. The console
    script (and `python -m localmail`, via `__main__.py`) is now
    [src/localmail/cli_entry.py](../../src/localmail/cli_entry.py)`::main`, which
    imports `cli` inside a guard; the pure `startup_failure_report` decides the
    output.
    - **A guard at the entry point, not the issue's option 2** (imports
      deferred into every command body). Deferral moves the failure from startup
      to first use and has to be re-learned by every new command; one guard
      keeps it at startup and covers them all. `cli.py` is unchanged.
    - `--version` prints its stdout line and exits **0** (the liveness
      contract); stderr names the failing module and `REPAIR_COMMAND`. Any
      other command prints that stderr line and exits `DEPENDENCY_EXIT_CODE`
      (1). README's stderr contract widened to "version unresolvable **or the
      CLI cannot import**".
    - **The version diagnostic comes first on every branch**, the re-raise
      one included (#304): the group callback that normally reports it never
      runs when `cli` cannot import, and on a failing mount its `cause:` is
      the real fault while the dependency line points at `uv sync`.
    - **It catches `Exception`, not `ImportError`** (review of #450): a
      half-upgraded pydantic raises `SystemError` at import, and an unreadable
      file `PermissionError`. The broad catch is defensible because every
      branch reports what it caught (`render_exception_chain`, itself guarded
      with a type-name fallback), and an own-tree failure is re-raised.
    - **"Dependency" is decided by `ImportError.name`, else by the raising
      frame.** `from psycopg import x` failing names `psycopg`, so a
      half-upgraded package counts. Without a name (psycopg's
      "no pq wrapper available" for a dropped binary wheel or missing libpq,
      pydantic's `SystemError`) the last traceback frame outside `importlib`
      decides — which is also why `.name` is read only off an `ImportError`
      (a `NameError`'s is a variable). A failure inside our own tree keeps
      its traceback; so does one the import machinery raised on *our* import
      of a dependency file, its last non-`importlib` frame being ours — the
      safe direction. `--version` survives every case, with the repair text
      only for a dependency. **Known imprecision**: a localmail import naming
      a package that is not there (a typo, an undeclared dependency) reads as
      a broken dependency; the line still names the module.
    - **`cli_entry` imports nothing third-party** (`localmail` and
      `version_report` are stdlib-only), which is what lets it run on the
      install it diagnoses. Pinned end to end by subprocesses that block
      `sqlparse` on `sys.meta_path` (script and `-m` paths), or shadow it with
      a package raising a nameless `ImportError` / `SystemError`, each with a
      positive control that it really breaks `import localmail.cli`; plus
      an own-tree block (`localmail.daemon`) that must keep its traceback.
      Every branch of `cli_entry` was mutation-checked.
    - **Changing the entry point needs a `uv sync`** to regenerate
      `.venv/bin/localmail`; `uv run` rebuilds it on the next call.
  - **ERROR, not WARNING.** `localmail run --log-level ERROR` is an offered
    `click.Choice` and `run_cmd` calls `basicConfig` with it *before* constructing
    the daemon, so at WARNING the line was filtered out entirely — and
    `basicConfig`'s root handler also removes the `logging.lastResort` escape that
    saves the `serve` path. A report the process can be told to discard is not a
    report. Pinned by a test that reads the choices off `run_cmd` itself, so
    adding a quieter one fails rather than silently reopening the hole.
  - **Reported once per process** (`_REPORTED`, with `reset_version_reports()` and
    an autouse conftest fixture — the `embed_worker._FAILURE_LOG` shape), because
    `serve` and `run` each report at two layers. Under `uvicorn --workers N` each
    worker is its own process and still reports. **Keyed on the diagnostic
    string, not on a "have we said anything yet" flag** — the flag form silences
    a *different* second problem for the life of the process, a suppression bug
    inside the module written to end suppression bugs. Both halves are pinned
    now; neither was, and deleting the dedup outright left the whole suite green,
    which is what let the `cli.py` comment assert "create_app's call below stays
    silent" with nothing behind it. (The `embed_worker._FAILURE_LOG` comparison
    is about the module-global-plus-reset shape only: that one also takes a
    `failure_log=` parameter defaulting to the global, and this has no such
    seam — three callers, all entry points, so there is nothing to inject.)
  - **Every call runs before the gate it precedes**, and that ordering is pinned,
    not just commented: the daemon reports before `retry_with_backoff` waits on
    Postgres (a host broken enough to lose its version may well have a DB down
    too, and that wait is unbounded); `create_app` reports before the
    `state_signing_key` check raises; and **`serve_cmd` reports before
    `pending_migrations`**, which is the one that actually mattered — that check
    raises `ClickException("… Is Postgres reachable?")` and `create_app` is never
    reached, so on an unreachable DB `serve` was still silent after #295's first
    pass. A diagnostic emitted after a raise is a diagnostic never emitted.
  - **`load_config` is a gate too, and it took a third pass to cover it.** The
    rule above was stated absolutely but applied to one gate per command:
    `serve_cmd` reported *after* `load_config`, and `run_cmd` reported only from
    inside `Daemon.__init__` — one gate later still. A missing or malformed
    config raises at `load_config`, so on a host mid-deploy neither command said
    anything. `serve_cmd`'s call is now the **first statement in its body**,
    ahead of the deferred `import uvicorn` (a partial `uv sync` that dropped the
    dist-info can equally have dropped `uvicorn`), the `--no-tls` usage check,
    `load_config`, and the schema check; `run_cmd` gained its own call between
    `basicConfig` and `load_config`, on `localmail.daemon` so the grep target is
    unchanged. The dedup is what makes the extra call sites free. The gap
    survived #295 because the test that pinned the schema gate drives the
    `LOCALMAIL_DSN_OVERRIDE` branch, which **skips `load_config` entirely** — a
    reminder that a pin proves only the path it takes.
  - **`/v1/version` gained no field in #295, deliberately — and gained three in
    #278/#300.** The reasoning then: the GUI's connect probe decodes
    `server_version` as a non-optional String — which is *why* the sentinel
    exists rather than a null — and a new key nothing renders was #278 from the
    other end (the About tab declared a `build_hash` the server never emitted,
    with four test files and a Rust `#[cfg(test)]` module mocking it into
    looking covered). Reversible; removing a shipped wire key is not. #300
    tracked the consequence: an unresolvable version was legible to a human on
    every entry point and to a *machine* on none.
    **Both are closed now** — see the build-provenance bullet below. What
    changed is not the objection but the fact it rested on: the new keys have a
    renderer, which is exactly the test #295 set ("a new key nothing renders").
    The machine-consumer case is stated in README for external monitoring and
    has **no in-tree reader** — do not cite it as though it were shipped. The
    `--version` half of #300 needed no flag: stderr is non-empty iff the version
    is unresolvable (or, since #305, the CLI cannot import), now stated in
    README and pinned. And `__version_source__`'s
    retention paid off as predicted — `version_source` is derived from it.
- **`__init__.py` exports three attributes, and `__version_diagnostic__` is
  rendered there rather than by each reader.** The exception type behind a
  `METADATA_UNREADABLE` resolution is known only at resolution time, so a reader
  handed just `__version_source__` drops it silently — and there are three
  reader *modules* now (`cli.py` reads it twice since #304: `_print_version` and
  the group callback). `unknown_version_diagnostic`'s `detail` is keyword-only **with no
  default** (#234's shape) for the same reason one layer down; there is exactly
  one production call site, which is what makes that free rather than noisy.
  Each reader imports with `from … import`, so a test must rebind the *reader's*
  binding — `localmail.__version_diagnostic__` reaches none of them.
- **The build identity is resolved from the checkout, not stamped at build time
  (#278, #300).** `/v1/version` now carries `build_hash`, `build_source` and
  `version_source`. Design:
  [docs/superpowers/specs/2026-08-15-build-provenance-design.md](../../docs/superpowers/specs/2026-08-15-build-provenance-design.md).
  - **There is no build**, which is why. Both CI workflows are test-only, there
    are no tags, nothing publishes, and *both* deployments run editable installs
    from a git checkout — so a hash stamped into a wheel would be absent on the
    only machines the row is ever read on. `STAMPED` is **reserved and
    unreachable**: nothing reads a `_build_info.py` and nothing writes one, so
    do not go hunting for the branch — the member exists only to settle the
    wire value before a release pipeline does. Implement the hatchling hook
    when there is one, not before.
  - **No source carries a remedy, and only `GIT_FAILED` logs** — where it
    deliberately parts from `version_report`. An unresolvable *version* is
    always a fault; an unresolvable *build hash* usually is not, since
    `NOT_A_REPO` is the correct state of an installed artifact, so copying
    `VersionSource`'s forced-remedy rule across would put an ERROR in front of
    an operator for a healthy install, i.e. #291 inverted.
    - **The silence is scoped, not absolute, and the scope is load-bearing.**
      `GIT_FAILED` is the one member that is a fault by construction, and
      `capture_output=True` means git's own account of it is already in hand.
      Discarding it is precisely the silent catch this codebase forbids of
      `version_report`'s identical broad catch — *"defensible only because it
      reports what it caught"* — so `_git_failed` logs one WARNING carrying
      either git's stderr and exit code or the rendered exception chain
      (`version_report.render_exception_chain`, reused so there is one
      rendering rule). WARNING, not the sibling's ERROR: a broken *version*
      breaks the install, while a broken *build hash* degrades one diagnostic
      field on a server that otherwise works. One line per process, since
      resolution is cached — no dedup machinery needed. It stays out of the
      response body for the reason the human diagnostic does: the route is
      unauthenticated and git's stderr carries filesystem paths.
    - **`NOT_A_REPO` is exit 128 and nothing else.** `!= 0` routed a
      signal-killed git (OOM reports `-9`) and a usage error from a future
      flag change into the *healthy* category — a broken host reported as an
      installed artifact, which is the collapse this whole feature exists to
      end, one probe in. The dirty probe's `not in (0, 1)` had the rule right
      and the two disagreed; they ask the same question now.
  - **Resolution is lazy and cached, never at import.** `import localmail` runs
    for every CLI command and a `git` subprocess there can hang on a stale
    mount — the #296 scenario. Caching also gives the semantics the row wants:
    pinned for the life of the process, so it reports what the process is
    *running*, not what the tree says now. That is live on an editable install,
    where a `git pull` moves the tree under a daemon that keeps executing the
    code it already imported. `reset_build_info()` + an autouse conftest
    fixture, the `reset_version_reports()` shape.
    - **The cache also keeps a *timeout*, and that is a known defect
      (#375).** On the Mac, `serve` under launchd intermittently hits
      `_GIT_TIMEOUT_S` (2 s) on `rev-parse` or `diff --quiet`. The same
      commands take 10–70 ms from a shell, even with launchd's environment.
      One slow probe on a loaded machine then reports `build_hash: null` until
      the next restart. So on the Mac a `git_failed` is not proof the deploy
      is wrong: check the log line and the process start time against the
      tree's HEAD.
  - **The repo it finds must be ours**, checked by requiring
    `<toplevel>/src/localmail/__init__.py` to resolve to the file we imported.
    Containment is not enough: a virtualenv inside a dotfiles repo *is*
    contained, and would report that project's SHA as localmail's build. Its
    own test, because it fails silently.
  - **`-dirty` measures tracked files only** (`git diff --quiet HEAD`). Scratch
    files would make every deployment read dirty forever, and a marker that is
    always on carries no information. A single
    `git describe --always --dirty` would halve the subprocess count and was
    **rejected**: the day someone tags a release it silently returns
    `v0.4.0-3-geec8e09-dirty`, changing the field's format under us.
  - **The probe is parsed with `splitlines()`, never `.split()`.** `git rev-parse
    --show-toplevel --short HEAD` emits two *lines*, and the first is a path:
    `.split()` splits on any whitespace, so a checkout under a directory
    containing a space yielded 3+ tokens and reported a healthy tree as
    `GIT_FAILED`. Found by review before it shipped, and pinned by
    `test_a_repo_path_containing_a_space_still_resolves`.
  - **The wire strings are declared, never derived.** `BuildSource`'s value IS
    its wire string; `VersionSource` carries a separate `wire_name`, because its
    own values are hyphenated debugging aids (`"not-installed"`) while this
    API's wire enums are underscored (`rewrite_note_code` ships
    `not_configured`). `reject_empty_wire_name` enforces non-emptiness at class
    creation, beside `reject_empty_diagnostic` and for the same reason.
  - **The diagnostic text is deliberately NOT on the wire.** `/v1/version` is
    unauthenticated and `__version_diagnostic__` embeds rendered exception text
    carrying errno values and filesystem paths (#303). `version_source` is an
    identifier; the human line stays in the logs where #295 put it. If a
    machine-readable *reason* beyond the enum is ever wanted, it belongs on an
    authenticated endpoint.
  - **`--version` gained no flag.** stderr is non-empty iff the version is
    unresolvable — true since #291, now stated in README and pinned by
    `tests/test_cli_version_stderr_contract.py` — or, since #305, the CLI
    cannot import (`tests/test_cli_entry.py`; `CliRunner` never reaches it). stdout stays the single line
    and exit stays 0, so neither is a failure signal.

Common gotcha when running ad-hoc commands: shells often have `VIRTUAL_ENV`
set to some other pyenv venv, which makes `uv run` warn and (with `--active`)
pick the wrong interpreter. Prefix with `unset VIRTUAL_ENV && …` to be safe.

**Three `uv` footguns met while landing #314.** Each degrades a *running* archive
without announcing itself; the second and third were reproduced on this host, the
first is uv's documented resolution behaviour:

- **Every sync must carry `--extra extraction --extra mcp`.** uv installs only
  the default dependency set and prunes the rest, so omitting them uninstalls
  `docling`, `mcp` and `rapidocr` — the last arriving transitively via
  `extraction`, and being the OCR engine `auto` finds on Linux — costing MCP and
  every scanned-PDF extraction. uv 0.11 has no `default-extras`, so there is no
  declarative fix.
- **`uv sync --dry-run` is not read-only.** On uv 0.11.32 it *replaced* the
  project environment while reporting only what it "would" do, leaving the wrong
  interpreter **and no extras** — observed with the extra flags present, so the
  flags are no protection. Do not reach for it to "just check".
  - **`uv lock --dry-run` is a different command and *is* read-only** —
    verified, not assumed, because of the sibling above: `uv.lock`,
    `pyproject.toml` and the installed versions all compare byte-identical
    across `uv lock --upgrade-package <pkg> --dry-run`. That is the command to
    reach for when sizing a dependency bump.
  - **A branch checkout re-resolves the environment.** Switching to `main` and
    back mid-session silently downgraded `pypdf`/`icalendar` to the versions
    the *other* branch's lock names, and the next `uv run` re-installed them
    again. Re-sync deliberately after any checkout you intend to measure
    against; do not assume the venv followed you.
- **`.python-version` (`3.13`) beats `UV_PYTHON`.** Every uv command reads it,
  including `uv run`, and only an explicit `--python` overrides it. That is why
  `python-ci.yml` passes `--python ${{ matrix.python }}` to both `uv sync` and
  `uv run`: without it the 3.12 matrix leg silently syncs and tests 3.13 and the
  label lies. The matrix carries **both** interpreters because #314's defect is
  an interpreter difference and `requires-python` still admits 3.12.
