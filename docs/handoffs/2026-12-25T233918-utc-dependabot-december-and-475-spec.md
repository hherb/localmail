# NEXT_SESSION.md — localmail handoff

> **Status as of 2026-12-26 (session 104).** `main` is **`6076289`** (#473
> merged: GUI JSON body caps).
>
> **Two open PRs.** **#476** on `fix/dependabot-december`, based on `main` at
> `6076289`: the December Dependabot round, the #475 design spec, **and this
> handoff**. **#474** is a draft docs PR from another session
> (`claude/ecstatic-gates-h2virn`, 2026-12-18); it also edits `CLAUDE.md` and
> `README.md`, so whichever merges second will need a rebase.
>
> **Session 104 ran on the DGX**, not the Mac. Work was done in a worktree
> with its own venv (`~/src/localmail-wt/dependabot-dec`); the deployment
> tree `~/src/localmail` was not touched and is still at `24636e5`, which is
> what both hosts run. `main` since then is GUI-only (#473).
>
> **#476 needs a deploy on both hosts** after merge (no migration). pypdf 7
> changes the spacing of newly extracted PDF text; see below.
>
> **Open issues: 21** (#475 is new). **Open Dependabot alerts: 41**; #476
> closes 33 of them on merge. Left open: #243, #71, #245, #242, and the
> stale rustls four (#115, #198–#200).
>
> **`hherb-dmc`'s Gmail refresh token is expired on the Mac** (carried, not
> re-checked). Fix (yours, needs a browser): `localmail oauth-login
> hherb-dmc`, then `launchctl kickstart -k gui/$(id -u)/com.localmail.daemon`.
>
> **Leftover worktrees:** `.claude/worktrees/bottie-bearer-token-dbc203` on
> the Mac (carried; ask before removing), and
> `~/src/localmail-wt/dependabot-dec` on the DGX (this session's; remove it
> once #476 is merged: `git worktree remove ~/src/localmail-wt/dependabot-dec`).

## Project context (1-minute version)

`localmail` mirrors IMAP accounts (Gmail OAuth or password) into Postgres, and
is **strictly read-only w.r.t. IMAP**. The database is canonical for accounts.

- **Daemon** (IDLE + poll per account), **web admin UI** (HTMX).
- **Hybrid search**, the HTTPS `/v1` server, a remote **MCP server**, and the
  opt-in `--smart` rewriter.
- **Tauri 2 + Svelte 5 GUI** under `gui/`.
- **kastellan** consumes `/v1` over REST with an API key.

## What we shipped this session

### PR #476 on `fix/dependabot-december`

| SHA | What |
|---|---|
| `79f5251` | `pypdf>=7.2.0` (lock 7.4.2, #246 HIGH), `filelock>=4.3.0` (lock 4.7.0, #211–#240), `sqlparse>=0.6.1` (#247), `cookie` 0.18.3 in `Cargo.lock` (#210). README + CLAUDE.md notes |
| `316ae7c` | `docs/superpowers/specs/2026-12-26-attachment-keyword-search-design.md`: the #475 design, no code |
| next | this handoff |

- **pypdf 7 is not byte-identical.** Over all 4,003 PDF blobs of the DGX
  archive, 6.21.4 against 7.4.2: 2,030 identical, 207 raise the same error,
  1,759 differ only in whitespace (repairs: `non -refundable` →
  `non-refundable`), 1 differs in characters, and **6 now raise** (`/Fl`
  filter abbreviation) and are extracted by the docling fallback instead
  (3.5–18.6 s each, run for real). Stored text is not re-extracted.
- **Verification (DGX, aarch64):** full suite `4782 passed, 2 skipped` (the
  two macOS-only ocrmac tests; 5:12); migration split byte-identical under
  sqlparse 0.6.1; OCR probe (`auto` = rapidocr, and `rapidocr`)
  byte-identical in all six cells.
- **Not run:** anything on the Mac; the GUI build (`cookie`; the DGX has no
  webkit/gtk dev libraries, so #476's cargo jobs are the check); vitest.
- **Tried and taken back out:** `accelerate` 1.13.0 → 1.16.0. It would have
  closed #71, but 1.16.0's `load_checkpoint_in_model` is unchanged.
- **Probed, not shipped:** docling 2.159.2 (with transformers 5.27.1,
  huggingface-hub 2.8.0, fastembed 0.10.0) in a throwaway venv. The OCR
  probe still fails: `native_table` loses its Qty `3` under `auto` and
  `rapidocr`. Embeddings under that stack are bit-identical to today's. So
  the `<2.143` cap stays and #243 stays blocked.

### The #475 design (spec only)

Measured on a scratch copy of the DGX archive (dropped afterwards). Your
three rulings are recorded in it:

1. A keyword query matches an attachment **per document**, with no size
   cap, by combining per-chunk matches at query time.
2. An attachment-only match gets **two lexical votes**, like a body match.
3. The chunker's 1,000,000-character cut **goes by default**; the setting
   stays; documents already cut are re-chunked through migration `0040`.

## What's next

### 1. **Merge #476** (yours), once CI is green, then deploy both hosts
- **Acceptance:** `gh pr checks 476` all pass (the cargo jobs are the only
  check the `cookie` bump has had); merged.
- **Deploy:** the usual commands below; no migration. After the restart, a
  newly arrived PDF is extracted with pypdf 7.4.2
  (`uv run python -c "import pypdf; print(pypdf.__version__)"`).
- **Mac:** run the OCR probe there before or after
  (`uv run --extra extraction python tests/acceptance/probe_docling_ocr.py
  --engine auto --engine ocrmac`, exit 0). filelock is on docling's path and
  the Mac was not probed.
- Then dismiss or leave the stale rustls alerts (#115, #198–#200): the lock
  holds 0.23.46. They were dismissed in November and are open again.

### 2. **Rule on the two open questions in the #475 spec**, then build it
- Open: (1) words split between the body and an attachment, or between two
  attachments, do not match (per document, not per message); (2) the
  date-sorted search shows no snippet for an attachment-only hit.
- **Build acceptance** (from the issue and the spec): with the issue's
  data, `blackbutt` with `sort=date` returns the one message whose PDF holds
  it, and `QX7-KLM` under the default sort ranks its message first; two
  required words in different chunks of one document match; a shared blob
  matches every message carrying it; `-word` excludes on every arm and the
  walk; the plan pins in the spec's section 5 pass; arm 1 and arm 5 are
  measured on a scratch copy (neither shape was) and on the Mac archive.
- It takes migration **`0040`**. Start with `superpowers:writing-plans`
  once the spec is approved.

### 3. **Re-authorise `hherb-dmc`** (yours, browser; carried)
- **Acceptance:** no new `crashed for hherb-dmc` in `daemon.err.log` after
  the kickstart; its `max(date_received)` moves past 2026-11-03.
- Note: `horst-gmail` also logs ~30 poll crashes a day since 2026-11-22.
  Not looked at; check the traceback before assuming it is the same cause.

### 3a. **On the Mac: `npm audit fix` in `gui/`** for #242 (vite dev server)
- **Acceptance:** `npm audit` clean, `npm test -- --run` and `npm run check`
  pass, lock-only diff.

### 3b. **Other candidates**
- **#285** (ruff in CI?), **#368**, **#369**, #365, #363, #459.
- `HttpError::from_reqwest` still uses bare `is_timeout()` (carried).
- `mypy` reports one error **on Linux only**:
  `imap_client.py:40`, `socket.TCP_KEEPALIVE` (a macOS-only name in
  typeshed). It runs correctly; `main` has it too. One `getattr` fixes it.
- **Tell kastellan** (yours; carried): problem+json 400s on `/v1/search`,
  `filters.lang` as a list, #419 syntax, #415 dates, `api_minor` 5 and 6
  features, #373 (`'` is literal), #378.

### 4. **Carried**
- **Migrations:** `0039` is taken. #475 is planned as `0040`; #318 and #320
  take the next free one after it.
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
- **Issues:** #369, #368, #365; #375; #357; #363, #285;
  robustness #226, #225/#227, #200/#211, #206, #204, #25.

## Rulings made this session

1. **This session: the Dependabot round, then a design spec for #475** (no
   code).
2. **vite (#242) waits for a Mac session** (no Node on the DGX).
3. **#475: per document, no size cap, map-reduce over chunks, backfill.**
4. **#475: two lexical votes for an attachment-only match.**
5. **#475: remove the chunking limit by default, keep the setting.**

## Open decisions & risks

0000. **PDF text extracted after #476 is spaced differently from text
      extracted before it** (pypdf 7). Old rows are not re-extracted, so
      one archive holds both. A code that pypdf 6 split (`QX7 -KLM`) stays
      split in rows already stored; only `DELETE`-and-re-extract would
      repair those, and nothing does that today. Worth deciding before #475
      ships, since keyword search is where it shows.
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
10. **Load on the Mac was ~42 in sessions 100–101 and ~97 in 102, ~19 in 103; the DGX was ~2 in 104**
    (drugref and consensus pytest runs, not localmail). Check `uptime` before trusting any timing.

## Exact commands to resume

```bash
cd /Users/hherb/src/localmail            # Mac. On the DGX: see below.
git fetch --prune origin                 # ALWAYS first
git switch main && git pull --ff-only
git log --oneline -1 origin/main         # THE authority
gh pr list --state all --limit 4
gh pr checks 476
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
# The DGX has no Node and no webkit/gtk dev libraries: no npm, no GUI build.
# The test database is localmail_test in the localmail-pg container (port 5532).

# Load before trusting any timing; no other LOCALMAIL pytest may be running.
uptime; pgrep -fl pytest

# Suites.
unset VIRTUAL_ENV && uv run pytest -q              # Mac 4784 (session 102); DGX 4782 + 2 skipped (session 104, 5:12)
uvx mypy --python-executable .venv/bin/python src/localmail   # Mac: Success, 169 files. Linux: 1 error (imap_client.py:40)
cd gui && npm test -- --run && npm run check   # 540, session 99
cd gui/src-tauri && cargo test --lib && cargo clippy --all-targets -- -D warnings   # 159, session 103
```

The latest migration is **`0039_drop_messages_headers_gin.sql`** (#471);
the next free slot is `0040_*.sql`, planned for #475.
