# NEXT_SESSION.md — localmail handoff

> **Status as of 2026-12-28 (session 111, a short one: the final check of
> #489, its deploy on the DGX, this handoff).** `main` is **`8aa6b5e`** (#489
> merged). The only open PR is this handoff's own, on
> `docs/handoff-111-489-deployed`.
>
> **The DGX runs `8aa6b5e`** (`api_minor` 8), deployed this session. Both
> one-off backfills have run there, and `backfill-embedded-attachments` can
> be run there again: its dry run reports 0 to change. **The Mac runs none
> of it**: it still needs #476, #477, #478, #481, #483, #486 and #489
> together, and it is not reachable from the DGX.
>
> **Sessions 110 and 111 ran on the DGX.** Session 111 changed nothing in
> the live archive beyond the deploy: `init-db` found the schema up to date,
> and the backfill was a dry run.
>
> **Open issues: 21** (#487 closed with #489). **Open Dependabot alerts: 3**
> (#71, #243, #245), each left open for a reason recorded in CLAUDE.md's
> December round.
>
> **`hherb-dmc`'s Gmail refresh token is expired on the Mac** (carried, not
> re-checked). Fix (yours, needs a browser): `localmail oauth-login
> hherb-dmc`, then `launchctl kickstart -k gui/$(id -u)/com.localmail.daemon`.
>
> **Leftover worktrees:** `.claude/worktrees/bottie-bearer-token-dbc203` on
> the Mac (carried; ask before removing), and `~/src/localmail-wt/handoff-111`
> on the DGX (this handoff's; remove it once its PR is merged:
> `git worktree remove ~/src/localmail-wt/handoff-111`). The `fix-487`
> worktree and its local branch are removed.

## Project context (1-minute version)

`localmail` mirrors IMAP accounts (Gmail OAuth or password) into Postgres, and
is **strictly read-only w.r.t. IMAP**. The database is canonical for accounts.

- **Daemon** (IDLE + poll per account), **web admin UI** (HTMX).
- **Hybrid search**, the HTTPS `/v1` server, a remote **MCP server**, and the
  opt-in `--smart` rewriter.
- **Tauri 2 + Svelte 5 GUI** under `gui/`.
- **kastellan** consumes `/v1` over REST with an API key.

## What we shipped this session

### PR #489 (merged as `8aa6b5e`, deployed on the DGX): #487, the embedded-image backfill read the wrong MIME type

| SHA | What |
|---|---|
| `4f9511e` | the fix and its tests |
| `a40673a` | the slow test shard (below); README and CLAUDE.md for #487 |
| `e8e9531` | README: the suite keeps its lock-probe database |
| `e613118` | what the review found, below |
| `5fc7c2b` | the final review's one finding (the slow test shard, below) |
| others | this handoff |

- **What was wrong:** `backfill-embedded-attachments` decided "is this shown
  part an image" from the `attachment_blobs` row, which keeps the MIME type
  of whichever mail brought those bytes first. The writer and
  `backfill-nested-attachments` read the part's own type.
- **What changed:** where only a MIME type can decide a mark (the body shows
  the part, it is at most 1 MB, and its file name does not say it is an
  image), the backfill re-reads the stored mail for the part's own type.
  Every other message is handled as before, from the database alone.
- **Where the mail cannot say** (it no longer parses, or does not hold the
  part), the message is logged, counted in the command's output and left as
  stored.
- **Measured on the live DGX archive, read-only:** 369 of 8,498 messages with
  stored parts need the re-read (2.3 s). The dry run takes about 10 s in all
  and reports **0 messages to change**, where the deployed code reports 15.
  No message was left undecided. It counts 3,296 messages with nothing but
  embedded images, which leaves the 5,202 with attachments that session 109
  counted.
- **The reverse case is real too** (reproduced in a test, not found on the
  DGX): a document whose bytes first arrived as `image/…` was marked by the
  backfill and not by the writer.
- **An independent review found no wrong result on the main path** (it
  compared the backfill with the writer over 900 random mails with scrambled
  blob-row types). It did find, all fixed in `e613118`:
  - a dry run crashed if a message was deleted while it ran; the nested
    backfill had the same fault;
  - a stored entry the re-read mail does not hold was still judged by its
    blob row, which is #487's own mistake; such a message is now left alone;
  - three properties no test would have caught a regression in.
- **Verification (DGX):** full suite 5,275 passed, 2 skipped; mypy no issues
  in 178 files; CI green on both Pythons at `a32757b`, the PR's last
  commit; 34 mutations of the change, 33 caught. The survivor cannot change
  a result (CLAUDE.md says why).
- **Deployed on the DGX (session 111):** pull, sync, `init-db` (schema
  already up to date), both services restarted. `/v1/version` reports
  `build_hash` `8aa6b5e`. The dry run of `backfill-embedded-attachments`
  reports `0 of 8498` in 9.9 s with no "left as they were" line. Neither
  journal has a WARNING or ERROR since the restart, bar onnxruntime's
  GPU-device line, which was there before. The daemon stopped cleanly and
  its five heartbeats are current.
- **Not done:** the real (non-dry) run on the live archive. It would change
  nothing there, by the dry run.

### Also in #489: the slow test shard

- **Cause:** the tests of the session lock made a scratch database per run
  and dropped it when the run ended. `DROP DATABASE` waits for a Postgres
  checkpoint that syncs every file the test run created. The Postgres log
  shows it: 321,168 files and 90.6 s after an 8-shard suite, 40,403 files
  and 10.8 s for that shard alone. It was charged to whichever test ran
  last, which is why the slow test kept changing.
- **Fix:** the scratch database is named after the test database
  (`localmail_test_lockprobe` by default), created once and kept. A
  connection an earlier run left in it is closed at setup.
- **The final review (session 111) found one fault in that setup** (fixed
  in `5fc7c2b`):
  it also tried to terminate an autovacuum worker that happened to be in
  the scratch database, which a role that is not a superuser may not do.
  The lock tests would then all have failed at setup. It closes clients'
  connections only now. Not reproduced (the DGX and CI roles are
  superusers); pinned with a parallel worker standing in. On CI the new
  test ran on both Pythons (5,267 passed, was 5,266; 8 skipped as before).
- **Result on the DGX:** the 8-shard suite takes **0:47**, was 2:16. A
  single-process run takes 3:55; it was not timed before the change.
- **CI did not get faster** (pytest step 272 s and 295 s, against 198 s and
  256 s on `main`'s last run). The drop is cheap on a fresh CI container.
- **Verification:** 11 mutations of the fixture, each caught.

## What's next

### 0. **Merge this handoff's PR** (yours, 1 minute)
- Docs only: this file, its snapshot under `docs/handoffs/`, and two lines
  in CLAUDE.md. Then `git -C ~/src/localmail pull --ff-only` on the DGX (no
  restart needed) and remove the `handoff-111` worktree.

### 1. **Deploy the Mac** (#476, #477, #478, #481, #483, #486 and #489)
- **Stop the daemon first**: `0040` rewrites `attachment_chunks` and rebuilds
  its vector index under an exclusive lock. `launchctl bootout` (or stop)
  `com.localmail.daemon`, pull, sync, `estimate-upgrade` (it under-projects
  this one), `init-db`, start the daemon, restart serve, then
  `backfill-embedded-attachments` (#365's issue counted 3,356 of 16,819 with
  no other attachment, before the 1 MB limit; a very different number needs
  explaining) and `backfill-nested-attachments` (expect roughly three times
  the DGX's 7,122 parts on 2,122 messages, and 8 minutes). Dry-run each
  first and run them in that order. The first can be re-run afterwards and
  should then change 0 (#489; before it, a re-run was wrong, #487). A second
  `backfill-nested-attachments` should store 0. The first re-reads some
  stored mail (369 of 8,498 messages on the DGX, 2 s), so allow it a minute
  there.
- **Acceptance:** `/v1/version` reports `api_minor` 8; `search-status` shows
  `attachment_texts_unchunked` falling to 0.
- **Time it:** the date page and a ranked search for `invoice` and `invoice
  total`. Nothing was measured there.
- **OCR probe:** `uv run --extra extraction python
  tests/acceptance/probe_docling_ocr.py --engine auto --engine ocrmac` exits
  0. Also run `tests/acceptance/run_attachment_eval.py --queries
  tests/fixtures/attachment_queries.json` (ocrmac has not read its new scanned
  fixture).
- **Check the Mac's Node before `npm test`:** jsdom 31 needs Node 22.22.2+,
  24.15+ or 26+ (`node --version`). `npm ci` first; the lock changed.
- **Was mail lost to the renumbering bug #481 fixed?** `grep "uidvalidity
  changed"` in the Mac's daemon logs. The DGX journal has none. For a folder it
  names, set `mailboxes.uidnext` to 1 with the daemon stopped and sync.

### 2. **Look at the embedded-images toggle in the running GUI** (Mac, 5 minutes)
- Open a mail with a logo in its body and a real attachment (step 10 of the
  manual QA script in `gui/README.md`).
- **Acceptance:** only the attachment is listed; "Show 1 embedded image"
  reveals the logo with working Preview and Download; "Hide" removes it;
  another message opens collapsed; a mail with only logos shows just the
  button. Against the DGX, a newsletter that used to show broken images
  shows them.

### 3. **Re-authorise `hherb-dmc`** (yours, browser; carried)
- **Acceptance:** no new `crashed for hherb-dmc` in `daemon.err.log` after
  the kickstart; its `max(date_received)` moves past 2026-11-03.
- `horst-gmail` also logs ~30 poll crashes a day there since 2026-11-22. Not
  looked at; check the traceback before assuming it is the same cause.

### 4. **Other candidates**
- **#485** (attached mails and nested `mixed` parts are stored empty; needs a
  decision on entry order, then a re-parse like #484's).
- **#369** (refuse conflicting filters; decide first), **#368**, **#285** (ruff
  in CI?), #363, #459, #482.
- `HttpError::from_reqwest` still uses bare `is_timeout()` (carried).
- **A mutation harness or shard runner that drops its scratch databases
  waits for the same checkpoint the slow shard did** (up to 90 s). Drop them
  after the results are printed, in the background.
- **Tell kastellan** (yours; carried): problem+json 400s on `/v1/search`,
  `filters.lang` as a list, #419 syntax, #415 dates, `api_minor` 5 to 8
  features (8: `has_attachment` skips embedded images, #365), #373 (`'` is
  literal), #378. After #486's backfill a message's `attachments` list grows
  at the end; existing indexes do not move.
- **From #475** (none filed): the `-word` exclusion's array is computed once
  per arm; the Postgres container runs at defaults (`shared_buffers` 128 MB,
  `jit` on, 64 MB `/dev/shm`), yours to decide; docling-parse 7.24.1 raises
  `AttributeError: take_load_error` on a PDF it cannot load;
  `tests/_attachment_corpus.py` is 511 lines.

### 5. **Carried**
- **Migrations:** the next free slot is `0041`. #318 and #320 take the next
  free one.
- **#414 watchdog:** waits for a stack dump (SIGUSR1 works on the DGX).
- **#459:** harness-lock DSN residual (helpers, rebinding).
- **`ApiKeyNotFound` still derives from bare `Exception`** (latent).
- **Dependabot #71 (accelerate):** still unfixed at 1.16.0 (read in the
  source). Check the source again before bumping; the alert's range is not
  evidence.
- **Dependabot #243 (transformers) and #245 (Pillow):** blocked; see
  CLAUDE.md's December round.
- **docling > 2.159.2:** probe the next release when it lands. 2.143 through
  2.159.2 fail `native_table` under rapidocr. Worth reporting upstream.
- **emSign G3:** re-check the trust stores after OS updates.
- **kastellan slice C:** ask whether it is still wanted.
- **Mac `failed_messages`:** one `iso2022_jp` decode failure from
  2026-07-25 (`hherb-dmc/[Gmail]/Important` uid 5263). Not investigated.
- **docling deprecations in the suite:** `force_full_page_ocr` is
  deprecated (pydantic warning, docling 2.142); check whether our
  `_ocr_the_whole_page` or docling itself sets it before the next bump.
- **Issues:** #369, #368; #375; #357; #363, #285;
  robustness #226, #225/#227, #200/#211, #206, #204, #25.

## Rulings made this session

Yours (session 111): you merged #489, then asked for its deploy on the DGX,
the removal of the `fix-487` worktree and this handoff. Session 110: none.

Mine, made while building (say if you want any of them changed):
1. **#487 was the issue to build.** The first three items of the last
   handoff need the Mac or a browser.
2. **Option 1 of #487's three**, narrowed: the backfill re-reads a stored
   mail for its parts' own types, but only where a type can decide. Option 2
   (store the type on the entry) changes the wire and needs its own
   backfill; option 3 keeps marks a changed size limit should remove.
3. **A message whose mail cannot name a deciding part's type is left as
   stored**, not judged by its blob row: the row's type is the thing #487
   shows to be unreliable. That covers a mail that no longer parses and a
   stored entry the re-read mail does not hold.
4. **A part of the mail with no blob row stays "of unknown size"** (so it
   counts as an attachment), as it does for a message that is not re-read.
5. **The lock tests' scratch database is kept between runs** instead of
   dropped. It leaves one small database per test database in the cluster
   (`localmail_test_lockprobe` on the DGX, next to the live archive).
6. **(Session 111) `/finalcheck`'s review ran as the built-in `code-review`
   at high effort.** The skill names `pr-review-toolkit:review-pr`, which is
   not installed on the DGX.
7. **(Session 111) The final review's finding was fixed in the PR**, not
   filed: one predicate and one test.

Carried from session 109 (mine): nested parts are stored after the mail's
other parts; only a `multipart/related` on the way to the HTML body is read
(#485 is the rest); both backfills lock the rows they rewrite; embedded
images sit behind a toggle in the GUI.

Carried from session 108 (yours): codes next to punctuation are left alone
(#482); photos in the body still count as attachments (1 MB limit).

**Deferred from #477's review** (minor; not fixed, not filed):
- Arm 5 does not skip an alternative with no required term (`invoice OR
  -zzzz` matches nearly every chunk: 307 ms and zero-score votes). Arm 2
  has the same shape for bodies.
- A common excluded word is costly (`invoice -the`: 407 ms in arm 1,
  176 ms in arm 5), because the exclusion's array is computed per arm.
- A query of fifty common words that hundreds of documents all hold costs
  1 s on the date page and 3.6 s in arm 1. Nothing caps query length.
- `0040`'s `DELETE` can leave `failed_embeddings` rows for deleted chunks
  (no FK); harmless, visible in `list-failed-embeddings`.
- Arm 5 orders a document's carriers by raw `m.date_sent` (copied from
  arm 4), not `COALESCE(internal_date, date_sent)`.
- `estimate-upgrade` under-projects `0040` (about 4.7 s for the DGX copy;
  7–9 s measured).
- `searcher.py:846` still says "four arms"; two older CLAUDE.md entries
  still say `4 * candidates_per_arm` and "one `ORDER BY m.date_sent`";
  `_TS_WEIGHT_LABELS` is defined below its use; three test files re-declare
  a fake embedding class.
- Pre-existing, seen by the reviewer: `-²` (and `invoice -²`) returns
  nothing; `a OR c -b` applies `-b` to the whole message (#419's code).

## Open decisions & risks

In this list #477 is merged; on the Mac it is not deployed yet.

0000000a. **`serve` parses a hostile mail's HTML without a bound when someone
          opens it** (carried from 108, needs your decision; not filed
          because the repository is public). #483 bounded the parse that
          runs when mail arrives, not this one.
0000000b. **The GUI toggle was tested in jsdom, not in a window** (item 2).
          Its styling in particular is unseen. A GUI built before #486
          still lists every logo, more of them once the backfill has run.
0000000b2. **jsdom 31 raises the Node floor for the GUI tests** to 22.22.2
          (or 24.15, or 26). CI's Node 22 and the DGX's 22.24.0 pass. The
          Mac's version was not checked.
0000000c. **Four DGX messages newly count as having attachments through a
          PNG sent as `application/octet-stream` with no file name** (#486).
          The #365 rule reads type and name, never the bytes. Reading the
          first bytes would mark them; not done.
0000000d. **A nameless part is stored as `attachment`**, so after #486's
          backfill 313 more DGX messages match the one-word query
          `attachment` through the file-name index (184 did before).
0000000e. **On the Mac, do not re-run `backfill-embedded-attachments`
          before #489 is deployed there** (#487). It arrives with the rest
          in item 1. On the DGX the command is safe again.
0000000e2. **The DGX dry run prints `9 left as attachments: HTML body too
          large to check`**, where CLAUDE.md recorded 4 at #483. Messages
          with stored parts have grown from 7,686 to 8,498 since (#486's
          backfill, and new mail), which may be all of it. Not looked into.
0000000f. **`backfill-embedded-attachments` parses stored mail since #489**
          for the messages where a type decides (369 on the DGX). A message
          whose mail no longer parses, or does not hold the part, is left
          as stored and reported; none was on the DGX. On the Mac, which
          runs another Python build, that count is unknown until the
          command runs there. Left unmarked, such a message goes on
          counting as having attachments.
0000000g. **The test suite now leaves a database behind**
          (`<test database>_lockprobe`). Dropping it by hand is harmless;
          the next run makes it again.

000000. **A photo shrunk below 1 MB is still taken for decoration (#483).**
        On the DGX 181 messages with nothing else hold a shown image between
        200 KB and 1 MB; few of those look like photos by name. Lowering the
        limit is a one-line change plus a backfill re-run. `attachment_name:`
        finds such mail today.
00000. **#477 changes how every search statement is planned**, not only
       the new ones: none is server-prepared any more and each retrieval
       transaction runs with `jit` off. Both came from measurements on the
       DGX copy. Arms 2–4 (unchanged SQL) are covered too. If a search gets
       slower on the Mac after the deploy, look there first
       (`search/retrieval_plan.py`).
0000a. **Keyword search over attachments was not measured on the Mac.** Scaling the DGX numbers by
       three suggests ~110–140 ms there for the date page with two common
       words; that is an estimate.
0000b. **Text extracted before pypdf 7 keeps its split codes** (`QX7 -KLM`),
       and keyword search is where that shows: such a code is not found as
       `QX7-KLM`. Only delete-and-re-extract repairs it (carried from 104).
0000. **PDF text extracted after #476 is spaced differently from text
      extracted before it** (pypdf 7). Old rows are not re-extracted, so
      one archive holds both (see 0000b).
000a. **About 0.15% of PDFs now cost a docling pass** (those naming a
      filter `/Fl`), where pypdf used to read them. On a host without the
      `extraction` extra they fail extraction.
000b. **`uv.lock` must be written by a current uv.** The DGX's uv 0.11.32
      restamps `revision = 5` as `3`. Use `uv tool run uv@latest lock …`
      there; `uv sync --frozen` with 0.11.32 is fine.
000. **A GUI JSON reply over 100 MiB now fails** with `TooLarge` (#473), and
     an error reply over 64 KiB shows `<error body over 65536 bytes>`
     instead of its text (it used to be read whole). A message detail whose
     JSON reply exceeds 100 MiB can no longer be opened in the GUI.
00. **A full sync now costs one SEARCH per 50,000 UIDs** (#472) where it
    cost one. On All Mail that is a handful of round trips, each bounded by
    `imap_timeout_s`. A server whose UIDNEXT is far below its real UIDs would
    still put every UID past it in the one open window; not seen on Gmail.
0a. **A stalled GUI download waits up to 300 s** (carried, #469)
    before it says `Timeout: {"seconds":300}` (was 15 s), and a dead host
    takes the OS connect timeout (~75 s on macOS) where it took 15 s. The
    GUI has no cancel button for a download in flight. A client `connect_timeout` was
    not added: it would be reported as the 300 s budget.
0b. **`write_replacing` limits**: two marked `shortcut:` (an overwritten
    file's permissions are not carried over, a symlink at the destination
    is replaced rather than followed), plus a SIGKILL or panic mid-write
    strands a hidden `.localmail-<pid>-<nanos>.part` beside it, and a
    writable file in a read-only folder can no longer be overwritten (the
    error now names the temp).
0. **Behaviour changes still worth knowing** (carried): since #438
   `localmail import` exits 1 on a failed job; #441 a contended poison-pill
   record fails the job / aborts the sync pass; #442 a final status write that
   fails 5 times (~40 s) exits 1 and leaves the row `running` until serve
   restarts; #440 a re-imported pill bumps its existing `failed_messages` row;
   #373 `'` in a search query is literal; #374 a query operator out-votes its
   `localmail search` flag; #305 a malformed `localmail search` query exits 2,
   and a missing dependency makes `--version` exit 0 with a stderr line;
   #378 an empty fixed-shape operator or non-int id in a query is a 400 /
   exit 2; #372 a page can hold fewer hits than `pool_size`
   suggested only if a message was deleted mid-search; #319 a person's id now reads "… is a person, not an API-key principal"
   in the 404 detail of all three JSON key routes (revoke, delete, grants);
   #218 a GUI download over 100 MiB without `Content-Length` fails with a
   lower-bound `size` instead of buffering first. #462
   `revoke-api-key`/`remove-api-key` on a person's username print
   `'<name>' is a person's account, not an API key`, and the panel's refusal
   branch logs one WARNING on `localmail.serve.admin`. #208 the GUI
   daemon tab's "Request accepted." clears after 5 s. #464 GUI
   download errors carry their cause; #465 a failed save leaves the chosen
   file as it was; #469 a GUI download times out after 300 s, not 15 s.
1. **Repair the pre-#431 `-0000` rows?** Mac: 2,865 of 132,320 rows are
   stored 8 h off in `date_sent` (wire `date` is right). A repair should
   re-parse `raw_bytes`. Read-only count:
   `select count(*) from messages where exists (select 1 from jsonb_array_elements_text(case when jsonb_typeof(headers->'Date')='array' then headers->'Date' else '[]' end) d where d ~ '-0000\s*(\(.*\))?\s*$')`
2. **`attachment_name` is unindexed** (~0.2 s warm at 132k). A trigram index
   would take the next free migration slot after #475's `0040`.
3. **Should a wire widening bump `api_minor`?** Still open.
4. **3,194 rows keep a skewed `internal_date`** (Mac 2,720, DGX 474). Not
   decided.
5. **THIS FILE IS NOT THE AUTHORITY; `git` and `gh` are.** After a squash
   merge `main..origin/<branch>` is non-empty by construction; compare with
   `git diff main origin/<branch> --stat` (empty = landed; errors once the
   branch is deleted).
6. **Never run two localmail pytest sessions against one test DB** (port
   5532, the same cluster as the live archive).
7. **Restore a mutation from a file copy, never with `git checkout`.**
8. **Always sync with `--extra mcp --extra extraction`.** On the DGX use
   `~/.local/bin/uv`. `uv sync --dry-run` is not read-only.
9. **No ROADMAP.md.** That `/nextsession` step is a no-op.
10. **Load on the Mac was ~42 in sessions 100–101 and ~97 in 102, ~19 in 103; the DGX was ~2 in 104, 0.5–3 in 105, 1–2.5 in 107, 1–5 in 108 and 0.6–2 in 109**
    (drugref and consensus pytest runs, not localmail). Check `uptime` before trusting any timing.

## Exact commands to resume

```bash
cd /Users/hherb/src/localmail            # Mac. On the DGX: see below.
git fetch --prune origin                 # ALWAYS first
git switch main && git pull --ff-only
git log --oneline -1 origin/main         # THE authority
gh pr list --state all --limit 4
gh pr list                               # this handoff's PR, if still open
gh api 'repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100' --jq '.[].number'
gh issue list --limit 200 --json number --jq length

# Deploy — Mac (the repo is the install); migrate, then restart BOTH
unset VIRTUAL_ENV && uv sync --frozen --extra mcp --extra extraction
uv run localmail init-db
launchctl kickstart -k gui/$(id -u)/com.localmail.serve
launchctl kickstart -k gui/$(id -u)/com.localmail.daemon
curl -sk https://127.0.0.1:8443/v1/version     # build_hash = merge SHA

# Deploy — DGX (from the Mac; on the DGX itself drop the ssh wrapper)
ssh 10.0.0.3 'cd ~/src/localmail && git pull --ff-only && ~/.local/bin/uv sync --frozen --extra mcp --extra extraction && ~/.local/bin/uv run localmail init-db && systemctl --user restart localmail-daemon localmail-serve && systemctl --user is-active localmail-daemon localmail-serve'
ssh 10.0.0.3 'curl -sk https://10.0.0.3:8443/v1/version'

# Working ON the DGX: ~/src/localmail is the deployment tree. Never sync or
# switch branches there. Use a worktree with its own venv:
git -C ~/src/localmail fetch --prune origin
git -C ~/src/localmail worktree add ~/src/localmail-wt/<name> -b <branch> origin/main
cd ~/src/localmail-wt/<name> && unset VIRTUAL_ENV && ~/.local/bin/uv sync --frozen --extra mcp --extra extraction
~/.local/bin/uv tool run uv@latest lock -P <package>     # never lock with 0.11.32
# The DGX has Node 22.24.0 and npm 10.9.9 since session 109 (official arm64
# build under ~/.local/share/node, linked into ~/.local/bin), and the
# webkit/gtk dev libraries. In a worktree:
#   cd gui && npm ci && npm run check && npm test -- --run
#   cd gui/src-tauri && cargo test --locked && cargo clippy --locked --all-targets -- -D warnings
# The first cargo build there takes about 40 s. The app itself needs a display.
# The test database is localmail_test in the localmail-pg container (port 5532).

# Load before trusting any timing; no other LOCALMAIL pytest may be running.
uptime; pgrep -fl pytest

# Suites.
unset VIRTUAL_ENV && uv run pytest -q              # DGX: 5275 passed, 2 skipped, 3:55 (session 110, on #489); Mac 4784 (session 102)
# Faster (0:47 on the DGX with 8, on #489):
# split tests/test_*.py into 8 lists and run 8 pytest processes at once, each
# with its OWN database in LOCALMAIL_TEST_DSN (create database
# localmail_shard_N). Never two on one. Drop the databases and their
# _lockprobe siblings AFTER the results are printed, in the background: the
# first DROP DATABASE waits ~90 s for a checkpoint.
# A stuck test: add  -o faulthandler_timeout=4  to get its stack.
uvx mypy --python-executable .venv/bin/python src/localmail   # Success on both (178 files)
# The attachment eval (takes the test-DB lock; ~1.5 min; needs the extraction extra):
PYTHONPATH=src:. uv run python tests/acceptance/run_attachment_eval.py --queries tests/fixtures/attachment_queries.json --k 20
cd gui && npm ci && npm test -- --run && npm run check && npm audit   # 554 passed, 0 errors, 0 vulnerabilities (DGX, session 109)
cd gui/src-tauri && cargo test --locked && cargo clippy --locked --all-targets -- -D warnings   # 162 (DGX, session 109)
```

The latest migration on `main` is **`0040_attachment_chunks_fts.sql`**; the
next free slot is `0041_*.sql`. On the Mac `0040` is still to come: use the
stop-first order in "What's next" 1, not the one-line deploy above.
