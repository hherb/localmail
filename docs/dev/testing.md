# Testing notes

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

## Testing notes

- `LOCALMAIL_TEST_DSN` defaults to the **`localmail_test`** database, not the
  live `localmail` one. This is intentional and important — running pytest
  must not touch live archives.
- **One pytest session at a time per test database, enforced (#335, #329).**
  `db_conn` opens every test with `TRUNCATE … RESTART IDENTITY CASCADE` over
  every data table, so two pytest processes on one database delete each
  other's seeded rows and seed rows into each other's queries. Nothing errors
  — the truncate *succeeds* — so it surfaces as impossible archive states
  ("48 rows where 9 were seeded"), mid-insert reads, and tests that pass alone
  and fail in company, all of which read as product bugs. The `db_session_lock`
  fixture holds a **session-level Postgres advisory lock** keyed on the
  database name; `db_dsn` requests it, so `apply_migrations` cannot run before
  the lock is held and two sessions cannot race the migration runner either.
  That ordering is a **fixture-graph dependency, not a statement order**, and
  is pinned as such — a line-order pin inside one function reads as though it
  covers this and is undone by any refactor that splits them. Rules:
  [tests/_db_session_lock.py](../../tests/_db_session_lock.py).
  - **#335 named the wrong mechanism, and the correction is the point.** It
    attributed this to `TRUNCATE` *blocking* on a connection left open by a
    previous test's `open_pool`. Measured against that: with a `lock_timeout`
    armed on the truncate, three full-suite runs and seven targeted runs
    recorded **zero** blocked truncates, while one concurrent pytest process
    reproduced the exact tests the issue names on the first attempt. A second
    session explains every symptom the issue lists; a lingering pool explains
    none of them. Note the issue *does* carry a real `DeadlockDetected`
    traceback, so contention is not impossible — it simply did not reproduce
    across those ten instrumented runs, and it is not what #329 was. Do not
    reach for a truncate-side fix without first reproducing one; the
    instrumentation was temporary and is not in the tree.
  - **A second session waits, then fails by name** — as a single
    `pytest.exit` line, not a raise: a session fixture that raises reports one
    ERROR block per dependent test, ~850 lines for a single file against a
    suite of ~1000 DB tests, which buries the one sentence saying what to do.
    `DEFAULT_LOCK_TIMEOUT_S` is the literal 600 s (a full suite is ~3 min
    here); `resolve_lock_timeout_s` applies the
    `LOCALMAIL_TEST_DB_LOCK_TIMEOUT_S` override **per call, not at import** —
    read at import, a typo was a bare `ValueError` that failed collection of
    the whole suite, including the ~2000 tests that never touch a database.
    The two are kept apart so the test pinning "long enough for a full suite"
    asserts the constant; asserting the resolved value turns the documented
    override into a red suite. The wait is announced once through
    pytest's terminal reporter — fixture-setup output is captured, so a plain
    `print` would be invisible for exactly as long as the wait lasts, which is
    the window where silence reads as a hung run.
  - **An advisory lock, not a row in a table**, because it dies with its
    backend: a run killed with SIGKILL releases it instead of wedging every
    later run. **Keyed per database**, so a session pointed at its own DSN
    never blocks on the shared one — the escape hatch for anyone who genuinely
    wants two suites at once.
  - **That same property is the guard's own failure mode, so it is re-checked
    rather than trusted.** The lock rides the most idle connection in the
    suite — open for the whole run with no traffic — which is the first thing
    a Postgres restart, an `idle_session_timeout`, a failover or a reaped TCP
    flow takes out. The lock then dies with that backend, a second session
    acquires freely, and **nothing notices**: psycopg does not see a dead
    backend until the connection is used, so `conn.closed` still reads `False`
    and even `close()` returns clean. `db_conn` therefore calls
    `verify_still_held` immediately **before** its `TRUNCATE` — guarding the
    destructive act itself, which bounds the damage to one test — and that
    ordering is pinned structurally. The check asks `pg_locks`, **not** whether
    the connection is alive: a pooler issuing `DISCARD ALL` releases every
    advisory lock while the socket survives, and a liveness ping would call
    that healthy.
  - **Postgres already scopes advisory locks per database** (`pg_locks` keys
    them by database OID), so the per-database key is defence in depth and is
    what keeps `busy_message` honest about *which* database is contended — it
    is **not** what provides the isolation. Three comments claimed otherwise
    and were wrong; the refutation is one query (`pg_try_advisory_lock(K)`
    succeeds concurrently in two databases). It matters because a shared probe
    database *does* collide: the exclusion tests below create their own.
  - **`database_name` defers to libpq** (`psycopg.conninfo.conninfo_to_dict`),
    never to `urlsplit`. `LOCALMAIL_TEST_DSN` may legitimately carry the
    keyword/value form (`host=… dbname=…`), which `urlsplit` returns *whole*
    as the "database name" with no error — so two sessions spelling one
    database differently derived two keys, both acquired, and the guard
    excluded nothing. That is the same silent failure the blake2b rule below
    exists to prevent, one function earlier; it also put `password=…` into
    `busy_message`, which is printed to the terminal and into CI logs.
  - **The key is a blake2b digest, never `hash()`.** `hash()` is salted per
    process, so two sessions would derive different keys, both acquire, and
    the guard would exclude nothing while every unit test still passed. That
    is the one way this fails silently, so it is pinned **across processes**
    (`test_the_key_is_stable_ACROSS_processes` spawns a subprocess) — the
    same-process assertion beside it is satisfied by the broken version.
  - **The exclusion tests create their own scratch database**, because the
    live session holds `localmail_test`'s lock for the whole run — that is the
    fix — so a test cannot acquire that key to prove anything. It must be
    one no other suite uses (see the next bullet for its name): a
    fixed probe database means every concurrent suite contends on one key, so
    the test file for the concurrency guard would itself break the escape
    hatch the guard documents. Measured against the shared `postgres` it used
    to use: two suites, **6 failures apiece**. `CREATE DATABASE` needs only
    `CREATEDB`, which the test role has — and notably *not* the superuser that
    `CREATE EXTENSION vector` would, since nothing migrates that database.
    A missing maintenance database is caught as `psycopg.OperationalError`
    alone, not `Exception`: the broad form also swallowed a bug in the
    fixture's own DSN rewrite and reported it as an environment fact, turning
    the entire exclusion proof into six silent skips on a green suite.
  - **That scratch database is named after the test database and kept
    (`<test database>_lockprobe`); nothing drops it.** It used to be
    `localmail_locktest_<pid>`, dropped at session teardown, and that drop was
    the "one test shard is always slow" of sessions 106–109. `DROP DATABASE`
    makes Postgres run a checkpoint and wait for it, and the checkpoint
    fsyncs every relation file created in the cluster since the last one;
    each test's `TRUNCATE` creates new files for every table and index.
    - **Measured from the Postgres log on the DGX:** `sync files=321168`,
      `sync=90.6 s` at the end of an 8-shard suite; 40,403 files and 10.8 s
      for that shard alone. It was charged to the teardown of whichever test
      ran last in the session owning the probe, so the slow test kept
      changing. Found with `-o faulthandler_timeout=4`, which printed the
      stack of the stuck teardown.
    - **The 8-shard suite went from 2:16 to 0:47** on the DGX with nothing
      else changed. A single-process run there took 3:55; the same run was
      not timed before the change. **CI did not get faster**: the pytest
      step took 272 s and 295 s on this branch against 198 s and 256 s on
      `main`'s last run, which is within the runners' spread. The drop is
      evidently cheap on a fresh CI container.
    - **Still one probe per suite.** `lock_probe_dsn` (now in `conftest.py`)
      requests `db_dsn`, so the session already holds the lock on its test
      database: a second session on that database never gets this far, and a
      suite on another database gets another probe. The rules are
      [tests/_lock_probe_db.py](../../tests/_lock_probe_db.py)
      (`probe_database_name`, `ensure_probe_database`).
    - **A connection an earlier run left in the probe is terminated at
      setup**, and setup waits until it is gone: `DROP … WITH (FORCE)` used
      to see to that. A name over Postgres' 63 bytes is refused, since
      Postgres would cut it with only a NOTICE.
    - **Only a client's connection counts** (`backend_type = 'client
      backend'`; final review of #489). An autovacuum worker visiting the
      probe holds no lock, and a role that is neither a superuser nor in
      `pg_signal_autovacuum_worker` may not terminate one, so setup would
      have failed for every lock test. Not reproduced: the DGX and CI roles
      are superusers, and autovacuum cannot be summoned. Pinned with a
      parallel worker standing in for it.
    - **Pinned by reading the syntax tree** of `_lock_probe_db.py` and
      `conftest.py` for a `DROP DATABASE` in any string that is not a
      docstring, plus the database's OID staying the same across a second
      `ensure_probe_database`. Ten mutations, each caught, and an
      eleventh for the client-only rule.
    - **Anything that drops a scratch database after a test run pays the
      same checkpoint** (a shard runner, a mutation harness). Drop after the
      results are out, or in the background.
  - **CI reports `1 skipped`, and that is pre-existing.** The `0 skipped`
    reading is macOS-only. The control run on `main` at `815e74b` reads
    `2950 passed, 1 skipped` against 2951 collected, so the skip predates this
    work; do **not** read it as a missing uv extra (this repo's usual meaning
    for a non-zero skip count) without checking a `main` run first. The
    count has grown since: `main` at `e91471e` reads `4 skipped` on CI, and
    #399 adds 3 more (its real-docling tests, since CI installs no
    `[extraction]`).
  - **Adding `pytest-xdist` needs `_db_session_lock.py` changed first.** It is
    not a dependency today. Each worker is its own process, so under one shared
    DSN exactly one acquires and the rest block for `DEFAULT_LOCK_TIMEOUT_S`
    and then fail — which reads as the guard being broken rather than as the
    workers sharing a database they must not share. The fix then is per-worker
    DSNs (`PYTEST_XDIST_WORKER` suffixing), which the per-database key already
    supports. Migrating such a database needs `CREATE EXTENSION vector`
    (migration **`0004`**, not `0001`), and `vector` is **not** a trusted
    extension, so that needs superuser — which the reference cluster's role
    does not have. This does not generalise: CI passes `POSTGRES_USER:
    localmail` to the `pgvector` image, making that role the bootstrap
    superuser, so the constraint does not bind there. Measure before relying
    on it either way.
  - **The guard covers the database now, not just pytest (#337, fixed).** The
    **five** standalone harnesses under `tests/acceptance/` truncate the same
    tables against the same `LOCALMAIL_TEST_DSN` and took no lock, so running
    one beside a suite reproduced exactly this corruption, in both directions
    and with the same silence. (This entry and the #337 issue both said
    **six**; `browse_explain_lib.py` touches the database but is imported by
    `run_browse_explain.py`, never started, so its work already runs inside
    that harness's lock. The Layout section's own list has always named five.)
    Each entry point now wraps its database work — from `apply_migrations`
    onward — in
    [tests/acceptance/_harness_lock.py](../../tests/acceptance/_harness_lock.py)`::harness_db_lock`.
    - **The helper and the rule that requires it live in one module**, the
      `blob_temps.py` minting-beside-matching call, and here the reason is
      sharper than usual: **nothing collects these files.** They match no
      `python_files` pattern, so no conftest fixture can arm them and the
      call has to be written into each `main()` by hand — which is precisely
      the kind of obligation that is forgotten. `harness_lock_error` walks
      each entry point's **AST** and reports any `DB_ENTRY_CALLS` member
      (`apply_migrations`, `open_pool`, `connect`) sitting outside a
      `with harness_db_lock(...)`. Entry points are enumerated from the
      filesystem, so a sixth harness is in scope the day it lands.
    - **"Somewhere in main" is not the rule; "before the first touch" is.**
      A harness that migrates and *then* locks has taken no lock at all — the
      truncate has already run — so the rule is about position, not presence.
    - **The walk follows `main` into its helpers, and that was a review fix,
      not the original shape.** Reading `main` alone left the rule blind to
      the most natural refactor there is — extract the database phase — and
      `run_chunk_insert_bench.py` **already has that shape**: `_run_mode`
      holds both the `psycopg.connect` and the `TRUNCATE`, so the only thing
      the rule checked in that file was the `apply_migrations` in `main`.
      Hoisting `_run_mode`'s call out of the `with` left every truncate
      unlocked and the rule silent — #337 admitted by the guard written to
      end it. A helper reached from *inside* the lock is not followed (it is
      covered whatever it does); one reached from outside is followed with
      its own lock-covered set computed, so a helper that takes the lock
      itself passes. Mutual recursion is bounded by a `seen` set.
    - **Module-level database work is reported separately**, because no
      `with` inside `main` can cover something that already ran at import.
    - **`_local_functions` keeps the *last* `def main`**, which is what
      Python binds; the rule used to read the first, i.e. audit a `main`
      that never runs.
    - **The lock check matches a name, so the module must import the real
      helper.** A local `harness_db_lock` that yields `None` satisfies the
      position rule while locking nothing. The import check runs *after* the
      position rule — it is the backstop for shadowing, which only matters
      once the position rule passes.
    - **Two imprecisions, both deliberate and both written down.** A callee
      *rename* (`from psycopg import connect as pg_connect`) dodges the rule,
      because following it means resolving imports rather than reading call
      names — the earlier claim that "an aliased import cannot dodge it" was
      true only of `import psycopg as pg`. And the combined
      `with harness_db_lock(dsn), psycopg.connect(dsn):` is *reported* though
      it is genuinely locked, since only the `with` body is covered — it
      fails closed, so it costs a spurious report and never a missed one.
    - **#340 — the DSN is compared too, in each lock block only.** The rule
      used to compare call positions and never arguments, so locking one
      database while working against another passed.
      `_mismatched_dsn_calls` now compares each `DB_ENTRY_CALLS` member's
      DSN *spelling* (first positional, else a `conninfo=`/`dsn=` keyword)
      against the lock's, inside each `with harness_db_lock(...)` body —
      #340's option 1. **Not caught (#459):** a mismatch inside a helper
      reached under the lock (there the database is a parameter with its own
      name — `run_chunk_insert_bench` locks `args.dsn` and connects `dsn` in
      `_run_mode` — so comparing across the call needs argument binding), and
      a name rebound inside the body (`dsn = live`). **Fails closed
      otherwise:** a rebound copy (`d = args.dsn; connect(d)`) is reported,
      and a DSN is `<unreadable>` — which never matches, **not even another
      `<unreadable>`** (review of #458: `harness_db_lock(**a)` with
      `connect(**b)` passed) — when it is not readable or the call carries
      any other keyword or `**`, since `dbname=`, `host=` or `open_pool`'s
      `connect_kwargs=` override the conninfo string. No harness passes such
      keywords today. Pinned by `tests/test_acceptance_harness_lock_dsn.py`;
      no harness changed.
    - **The AST, not the text**, for the reason `_mentions_version_option`
      gives: every harness names the helper in prose while explaining why it
      calls it, and a substring scan reads that as compliance.
    - **A contended database announces one line and exits `BUSY_EXIT_CODE`
      (3).** `SystemExit("some message")` prints the string and exits **1** —
      which is also what an eval returns when it fails its own acceptance
      gates, so a shell loop could not tell the two apart. It shipped that way
      first and the end-to-end test is what caught it; the unit test's
      `code != 0` had passed *vacuously*, because `code` was the message
      string. Message and status are separate channels on purpose.
      - **The replacement was vacuous too, and the constant is pinned against
        literals now.** Both assertions compared the observed status against
        `BUSY_EXIT_CODE` itself, so both sides moved together: `BUSY_EXIT_CODE
        = 0` left the whole file green while the real harness subprocess
        exited **0** on a contended database — the constant's own stated
        purpose, unenforced. A self-referential comparison is the same trap as
        the `!= 0` it replaced, so the value is asserted directly, the
        `DEFAULT_LOCK_TIMEOUT_S` arrangement one module over. `2` is excluded
        as well: that is argparse.
    - **The lock is re-checked, not trusted for the length of the run.**
      `_db_session_lock` states the obligation in the imperative — the lock
      rides the most idle connection in the run and dies silently with its
      backend — and `db_conn` discharges it before every `TRUNCATE`. The
      harnesses did not, while holding it across the longest work in the tree
      (a ~250 MB model download, a ~100 s docling init, a 100k-row seed) with
      destructive statements at the far end. Two halves now: `harness_db_lock`
      verifies **on the way out**, raising `SessionLockLost`, which cannot
      undo a truncate that already raced but turns "this run's numbers are
      quietly wrong" into a failed run; and `checkpoint(lock)` is called
      before the two truncates that are *far* from acquisition
      (`run_browse_explain`'s final clean-up, `run_chunk_insert_bench`'s
      per-mode truncate, which on the default `--mode both` fires after a
      complete benchmark). The exit check runs **only when the body completed**
      — rewriting every harness crash into `SessionLockLost` would bury the
      real cause.
    - **`acceptance_coverage_error` is the reverse cross-check, and it was
      missing.** `harness_entry_points` globs `run_*.py`, which is a naming
      habit rather than a rule, so a harness called `bench_*.py` or dropped in
      a subdirectory took no lock and was never asked to — coverage shrinking
      with every test still green. Every module under `tests/acceptance/` that
      names a `DB_ENTRY_CALLS` member must be an entry point or be listed in
      `COVERED_LIBRARIES`, and an allowlisted library may do no database work
      at **import** time, since that runs before the importing harness locks.
      This is `_pool_leaks.py`'s `pool_constructor_calls` arrangement, which
      exists because `missing_seam_error` asks only whether a name is present.
      It is also what finally pins the standing claim that
      `browse_explain_lib.py` is safe by virtue of being imported.
    - **The end-to-end pin runs a real harness subprocess against the database
      this very pytest session is holding**, requesting `db_session_lock` so
      the precondition is real rather than assumed. Every other test injects a
      fake `acquire`, so this is the only one proving the wiring — that the
      import resolves on the harness's own `sys.path`, that `--dsn` reaches
      the helper, and that the refusal survives as a process exit code. It
      drives `run_browse_explain.py` because that harness has **no required
      argparse arguments**: argparse runs *before* the lock, so a harness
      needing `--queries` would exit 2 first and pass the test for the wrong
      reason.
    - **`busy_message`/`waiting_message` say "test run", not "pytest
      session".** The holder may now be a harness, and naming pytest sends an
      operator hunting a process that need not exist — a confident, wrong
      diagnosis, which is the one thing those strings exist to avoid.
    - **Two mutations survived the first battery and both were test defects,
      not code defects.** `_is_lock_call` forced to `True` left every test
      green, because the only non-compliant fixture had no `with` at all and
      never reached it; and the assertion that caught the replacement,
      `"apply_migrations" in problem`, was satisfied by the *remedy* sentence
      ("from apply_migrations onward") rather than by the uncovered-call list
      — the `__version__ in output` trap, one module over. The assertions
      anchor on `"session lock: apply_migrations"` now, and there are
      fixtures for a wrong context manager of **both** AST shapes
      (`psycopg.connect(...)` is an `Attribute`, `ExitStack()` a `Name`;
      each branch survived until its own fixture existed).
    - **The `DB_ENTRY_CALLS` comment cited a pin that could not hold.** It
      named `test_the_db_entry_calls_are_the_ones_the_harnesses_actually_use`
      for the dropped-name property, but that test asserts a non-empty
      *intersection*, which `apply_migrations` satisfies for all five — so
      dropping `open_pool` or `connect` was a surviving mutation, and the rule
      then stopped seeing a pool opened before the lock. The directional
      `test_every_db_entry_call_name_is_reached_by_some_harness` is the pin;
      the per-file one keeps its narrower claim (each entry point is a DB
      harness) and now says so.
    - **The end-to-end pin bounds its own counterfactual.** It spawns a fully
      destructive harness against the database the suite is using, and its
      safety rested entirely on the lock still being held — the one thing
      that must be re-checked rather than assumed. It calls
      `verify_still_held` immediately before the spawn and passes
      `--total-rows 1`, so a wrong precondition costs one row instead of
      100,000. It does **not** pin that `--dsn` is read, which its docstring
      used to claim: the subprocess inherits `LOCALMAIL_TEST_DSN`, so the
      harness resolves the same database from its own default either way.
      The argparse rationale beside it was backwards too — a required-argument
      harness exits **2** and *fails* the assertion (which demands 3), rather
      than passing it for the wrong reason; that wording was left over from
      the draft asserting `!= 0`.
  - **The leaked-pool warning that ran alongside this is #321, now fixed** —
    see the next entry. It was never the cause of the corruption above; the
    instrumented runs showed zero contention.
- **Leaked test pools are closed by one autouse fixture, not by 38 files
  (#321).** Two seams, both real. `create_app` opens its pool eagerly
  (`open=True`) and closes it only in the FastAPI lifespan's `finally`, so a
  bare `create_app(...)` or a `TestClient(app)` used without `with` leaks it;
  and **`Daemon.stop()`/`join()` never close `self.pool`**, so 13 daemon tests
  across four files plus one `create_searcher` test leak one each through
  `db.open_pool`. The pool then holds its
  connections until the GC reaches it, and `ConnectionPool.__del__` joins the
  pool's own worker thread *from inside that thread* → `RuntimeError: cannot
  join current thread`, reported as a `PytestUnraisableExceptionWarning`
  against whichever unrelated test was running when the collection fired.
  **That is why the warning names a different set of files on every run and
  never names the leak site** — the handoff's five and this session's four
  overlap in one file. Rules:
  [tests/_pool_leaks.py](../../tests/_pool_leaks.py); fixture
  `conftest.close_leaked_pools`; 37 tests in
  [tests/test_pool_leaks.py](../../tests/test_pool_leaks.py).
  - **The `db.open_pool` half was invisible on macOS and reported on
    Linux/3.13.** The GC decides when `__del__` runs, so a platform can hide
    the whole thing: three green macOS full runs read 2 warnings while CI's
    3.13 leg read 3. **Do not conclude from a clean local run that this class
    of leak is gone** — instrument the seam instead. A temporary
    `pytest_sessionstart` plugin that wraps `localmail.db.ConnectionPool` and
    reports unclosed pools at `pytest_sessionfinish` named all 14 sites with
    their creation stacks in one run; reading the warning would never have,
    because it names the wrong file by construction.
  - **The per-file sweep #321 proposes was measured and rejected**: **41
    files, 162 call sites** — and as worded (wrap each in
    `with TestClient(...)`) it breaks the tests that exist to assert
    `create_app` alone is side-effect-free, since running the lifespan is
    exactly what binds the daemon control socket. The sweep also buys
    discipline where the seam buys construction: a new inline `create_app(...)`
    cannot reintroduce the leak.
    **Three counts, deliberately kept apart** — an earlier wording reported
    `34` for all of them, which is a number no measurement produces. `41`
    files call `create_app` (the sweep's scope, the set `162` also measures);
    `33` of those actually leak one (the other 8 close it, or stub
    `create_app` outright); `5` more leak a `db.open_pool` pool, disjoint from
    the 33 — hence `38` affected files in the heading.
  - **A seam is the `ConnectionPool` name in the module that builds the pool** —
    `localmail.serve.app` and `localmail.db`, listed in `POOL_SEAMS`. Each is
    resolved from that module's globals on every call, so patching it reaches
    every caller. Patching `create_app` itself would reach none of them: each
    test module binds it into its own namespace at import time.
  - **`missing_seam_error` reports rather than skips.** An aliased import
    (`... as Pool`) leaves the attribute absent, nothing patches, every pool
    leaks again — and no test fails, because closing a pool that was never
    recorded is a no-op. It deliberately does **not** check the seam's
    *identity*: swapping in a different pool class under the same name is a
    legitimate change the wrapper handles correctly.
  - **The fixture skips a seam whose module is not in `sys.modules`**,
    which keeps ~0.5 s of FastAPI import off every unit-only run (a bare
    `pytest tests/test_pgtext.py` is 0.27 s in-pytest, so the import would
    have doubled it). That inference — absent module ⟹ no collected test can
    call `create_app` — holds only because pytest imports every collected
    module before running any test, so it is sound for a **module-level**
    import and false for a function-local one. Seven such imports existed, in
    four files; they are hoisted, and the pure
    `function_local_serve_app_imports` scans every `.py` under `tests/` to
    keep it that way. It reads the **AST**, not the text, because
    `test_pool_leaks.py` quotes the forbidden import verbatim in the source
    strings it feeds the scanner as test cases — a substring scan flags those
    three lines. (The `_mentions_version_option` precedent is a *docstring*
    case; an earlier wording here claimed this rationale quoted the import
    too, and it does not. The reason is sound, the example was wrong.)
  - **The inference is verified at teardown, not trusted — and that is the
    load-bearing half.** A scanner cannot enumerate the ways a module arrives:
    the sibling `from localmail.serve import app`, an
    `importlib.import_module`, a `__import__`, or a lazy import inside `src/`
    — `cli.py`'s `serve_cmd` has one, so **production code** can load the
    module mid-test with no test-file import anywhere. Three such routes were
    live in the tree when this shipped, one of them inside the file that
    enforces the rule. `late_seam_error` therefore compares what is loaded at
    teardown against what was patched at setup and raises naming the test, so
    every route is caught by its outcome. The scanner stays as belt to that
    braces — it names the offending *line*, which the outcome check cannot.
  - **`POOL_SEAMS` is checked against `src/`, not just against itself.**
    `missing_seam_error` asks only whether the *name* is present, so a third
    module growing a pool, an existing one switching to a fully-qualified
    `psycopg_pool.ConnectionPool(...)` call, or a move to
    `AsyncConnectionPool` all leave the name intact, nothing patched, and no
    test failing. `pool_constructor_calls` walks every `src/localmail/**/*.py`
    for a call whose callee ends in `ConnectionPool` and the set of modules
    must equal `POOL_SEAMS` — mutation-proven in both directions (drop a seam;
    add a third constructor).
  - **The fixture owns a private `pytest.MonkeyPatch`.** Sharing the
    `monkeypatch` fixture meant a test calling `monkeypatch.undo()` reverted
    the seam patch too; five files call it, and one is two tests away from
    building a `Daemon` afterwards.
  - **A broken seam ends the run with one line** (`pytest.exit`), the call
    `db_session_lock` makes for the same reason — the condition is a property
    of the tree, identical for all ~3000 tests, and an ERROR block per test
    buries the sentence that says what to do. The *fixture's* use of
    `missing_seam_error` is pinned, not just the pure rule: replacing the
    report with a `continue` used to leave the whole suite green.
  - **`error::pytest.PytestUnraisableExceptionWarning` in `filterwarnings`
    is the regression gate.** Without it the only evidence this fixture still
    works was a human comparing warning counts between runs — and the leak is
    invisible on macOS while reported on Linux/3.13, so nobody would compare
    on the platform that shows it. The test it fails is arbitrary (the GC
    picks it); the message, `cannot join current thread`, is the diagnosis.
    It is one of **two** entries now — `PytestUnhandledThreadExceptionWarning`
    joined it for #299's worker-survival channel; the two are independent
    gates over different thread failure modes, so neither subsumes the other.
  - **`unclosed` filters before closing** so the count `close_pools` returns
    is the number of pools that genuinely leaked; `close()` is idempotent, so
    the filter is about the claim, not about safety.
  - **Measured**: `main` at `5dbaea0` runs 2988 passed with **6** warnings
    (2 pre-existing `websockets` deprecations, #25, + **4**
    `cannot join current thread`); the branch runs **2** warnings — the
    websockets pair alone — on macOS *and* on both CI legs. Only the warning
    count generalises across platforms: the pass count is `3025 passed,
    0 skipped` on macOS and `3024 passed, 1 skipped` on CI (both legs,
    verified) — the same 3025 tests, with the `1 skipped` that the #335 entry
    above records as pre-existing. macOS is the odd one out on skips, not CI.
    The instrumented run reports **0 of 131** `localmail.db` pools unclosed,
    where the first pass reported 14. Closing costs nothing measurable (a
    serve-heavy pair of files: 6.84 s with, 6.99 s without).
  - **"Safe by construction" is scoped to `create_app` and `open_pool`
    callers.** About a dozen test files build a `psycopg_pool.ConnectionPool`
    directly; those bypass both seams and are unrecorded. They all close what
    they build today, and the `filterwarnings` gate above is what now makes it
    a failure rather than a warning if one stops.
  - **`Daemon` does not close its own pool, and that is unchanged production
    behaviour** — `run_forever` owns the process, so the pool dies with it.
    The fixture is a *test* backstop; it is not a statement that `Daemon`
    should close it, and #321 is not the place to change that.
- **A busy-guard pin holds its window open; it never races a timer (#299).**
  The two tests #299 filed as flaky were flaky for a reason the issue did not
  name, and only one of them needed a change.
  - **The reported flake was a concurrent pytest session — #329/#335, closed
    by #336.** Measured rather than argued: an instrumented copy of the
    route-level pin used **6.7 ms of its 3000 ms** budget, a 450× margin, which
    cannot explain a test the issue reports failing in **3 of 3** runs. The
    mechanism was then reproduced directly, by running the pair beside a
    non-pytest process performing the per-test `TRUNCATE` a second session
    would: **8 of 8** runs failed, 2 with both tests failing — the issue's
    pattern exactly. And the failure is **not a timing one**: the interferer
    truncates `api_users`, the admin session's principal vanishes, the route
    303s to the login page, and `_poll_state` decodes HTML as JSON. Control on
    current `main`: **20 of 20** clean.
  - So **`test_route_driven_login_failures_persist_audit_rows` got no
    change.** It has no concurrency of its own and its exact-count assertion
    is correct; #336 is the fix. Do not "harden" it — there is nothing there
    to harden, and a retry or a tolerance would hide the next real #335.
  - The busy-guard pins were rewritten anyway, because **a pin that must win a
    wall-clock race is one a loaded runner eventually breaks and the next
    session then learns to ignore** — the failure mode this file already
    records for pins that "were weaker than they read".
    [tests/_gated_supervisor.py](../../tests/_gated_supervisor.py)`::GatedStopSupervisor`
    parks `stop()` on an event, so the second request is issued while the
    first is **provably** in flight. Only `stop()` is overridden;
    `request_stop` and the guard it consults are the production ones, and the
    guard reads *the thread*, not what the thread runs.
  - **The parked thread holds no lock**, which is load-bearing: it waits
    *before* delegating to `super().stop()`, the call that takes `_lock`.
    Parking under the lock would block the very `request_stop` whose refusal
    is being asserted, and the test would hang rather than fail.
  - **Both pins start the child synchronously**, not through the route: a
    routed start spawns a lifecycle thread of its own, which would still be in
    flight when the first stop lands and answer it with the very 409 the test
    attributes to the stop.
  - **`gate_timed_out` keeps the residual bound honest.** The wait cannot be
    unbounded (a test failing before its `finally` would hang the suite), but
    an expired park lets the lifecycle thread finish and the guard then
    *correctly* returns 202 — which reads as a broken guard. Asserting the flag
    reports the window instead of a verdict: the rule that a test whose subject
    is a refusal must pin *why* it was refused.
    - **The flag must be read BEFORE the verdict it explains**, which review
      caught the unit pin not doing: it sat after a `pytest.raises`, so an
      expired window aborted on `DID NOT RAISE` and the explanatory assertion
      was never reached — the misleading message the flag exists to replace,
      in the pin that introduced the flag. Both consumers now observe first
      (capture the state and the refusal), then read the flag, then judge.
  - **The settle assertion stays inside the `try`.** Both rewritten pins first
    moved it after the `finally`, where `sup.stop()` sets STOPPED from the main
    thread whatever the lifecycle thread is doing — so the poll passed with the
    accepted op wedged **forever** (measured), satisfied by the test's own
    teardown. On `main` it had been inside the `try` and was genuine. The pin
    releases the gate itself and watches the *accepted* stop settle, keeping the
    teardown as belt-and-braces.
  - **`_lifecycle_thread` is read off the supervisor, never `threading.enumerate()`.**
    A process-wide scan asserting "exactly one" thread by production name is a
    cross-test coupling — those threads are daemons and no `stop()` joins them —
    so the file that exists to remove wall-clock margins would have rested on
    one. `_spawn_lifecycle` assigns the attribute under `_lock` before
    `Thread.start()`, so it is set the moment `request_stop` returns.
  - **The double is single-use, and says so.** Both events latch and `release()`
    is permanent, so every signal means "at some point, ever". A second park on
    the same instance would return instantly from the previous cycle's signal
    and put the busy-guard assertion back on the clock with nothing failing.
  - **Two mutation results are recorded rather than smoothed over.** The
    *unit* busy-guard pin (`test_daemon_supervisor.py`) **survives** removing
    the gate — without it the window is milliseconds against a microsecond
    assertion path, so no mutation can demonstrate the gate there; it removes a
    small race, not an observable one. And
    `test_a_gated_stop_parks_instead_of_finishing` was first written asserting
    only that the state was still STOPPING, which survived that same mutation
    **by luck** — the identical lucky-win the gate exists to remove. It joins
    the thread now. Its timeout is one-sided by construction: it bounds only
    how long a *broken* gate is given to reveal itself.
  - **The three `time.sleep()` calls in `test_daemon_extract_thread.py` are
    deleted, not lengthened.** `start_workers()` calls `Thread.start()` for
    every worker synchronously, `Thread.start()` returns only once the thread
    is registered, and `threading.enumerate()` covers the active *and* limbo
    tables — so they waited for something that had already happened. Do not
    add one back; `_live_thread_names()` carries the reason.
    - **They were also proving survival, and that half had to be replaced.**
      Registration precedes the target running a line, so a name lookup passes
      for a worker that raises microseconds later: mutating `run_extract_worker`
      to raise on entry was caught **9 runs in 10** with the sleeps and **0 in
      10** without. The replacement is not a longer sleep but
      `filterwarnings = error::pytest.PytestUnhandledThreadExceptionWarning`
      (`pyproject.toml`), which fails **3 of the 4** tests on that mutation with
      no timer at all — deterministic where the sleep was probabilistic. An
      `is_alive()` at the same point would **not** work: it is True for a thread
      that has not yet been scheduled, i.e. a pin weaker than it reads.
- The `memory_keyring` fixture (autouse) intercepts every `keyring` call so
  real Keychain entries aren't written/read during tests.
- **If exactly the three `LISTEN`/`NOTIFY` tests fail** with
  `could not access status of transaction …` while everything else passes, it
  is a stale entry in Postgres' shared NOTIFY queue, **not** clog corruption
  and not a localmail bug. Cycling the sync daemon clears it — diagnosis and
  fix in
  [docs/operations/postgres-maintenance-runbook.md](../../docs/operations/postgres-maintenance-runbook.md).
- `tests/_fake_imap.py::FakeIMAPClient` is the only place to extend when sync
  or daemon code needs new IMAP verbs.
