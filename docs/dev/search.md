# Search subsystem

Developer notes for Claude Code sessions and contributors. Moved out of
[CLAUDE.md](../../CLAUDE.md) word for word (only the link targets changed);
CLAUDE.md says when to read this file.

## Search subsystem (Phases 1 + 2 shipped)

Hybrid lexical (tsvector) + vector (pgvector) search over messages and
attachment text. See
[docs/superpowers/specs/2026-05-16-hybrid-search-design.md](../../docs/superpowers/specs/2026-05-16-hybrid-search-design.md)
for the full design,
[docs/superpowers/plans/2026-05-16-hybrid-search-phase1.md](../../docs/superpowers/plans/2026-05-16-hybrid-search-phase1.md)
for the Phase 1 plan, and
[docs/superpowers/specs/2026-05-16-hybrid-search-phase2-design.md](../../docs/superpowers/specs/2026-05-16-hybrid-search-phase2-design.md) /
[docs/superpowers/plans/2026-05-16-hybrid-search-phase2.md](../../docs/superpowers/plans/2026-05-16-hybrid-search-phase2.md)
for the Phase 2 plan.

- Code lives under `src/localmail/search/` — `chunking.py`, `embeddings.py`,
  `reranker.py`, `query.py`, `rewriter.py`, `searcher.py`, `arms.py`,
  `page_cache.py`, `embed_worker.py`, `sweep_pacing.py`, `failure_pacing.py`,
  `extractor.py`, `extract_worker.py`.
  Public API: `localmail.search.create_searcher`.
- All numeric tunables in `LocalmailConfig.search` (`SearchConfig`).
  **No magic numbers elsewhere in search code.**
- Lexical retrieval via PostgreSQL built-in `tsvector` + `ts_rank_cd` with
  `setweight()` — no third-party extension required. Arms 1 and 2 (whole-message
  and chunk-level FTS) use `websearch_to_tsquery('simple', ...)` for
  language-neutral tokenisation (`plainto_tsquery` until #419; smart
  expansion terms still use it). The docstrings in `arms.py` still use
  "BM25" as shorthand; the actual implementation is `tsvector`/`ts_rank_cd`
  throughout.
- **The free text carries web-search syntax (#419, `api_minor` 4)**: `OR`
  (any case — Postgres reads `or` too, so `cats or dogs` now means either),
  `"phrase"`, `-excluded`. `plainto_tsquery` made every word required, so a
  planner's `invoice OR bill` needed the word "or". The rules all live in
  `search/query.py`:
  - `query._tokenize` keeps `"` delimiters in a free-text token (filter
    values still lose them), because the parser dropping quotes is what made
    a phrase two words. `'` is not a quote at all since #373 (see the
    #367 entry's #373 bullet).
  - A bare `-` token is dropped: `websearch_to_tsquery` reads `Order
    confirmation - Qantas` as `!'qantas'`, so a pasted subject excluded its
    own last word.
  - `semantic_text` (quotes gone, `OR` and `-word` removed) is what the
    embedding, reranker and snippet terms read, and what **rankability**
    reads: `sort_axes.is_rankable` needs a positive term. Every row scores
    0 against a pure negation, so on the rank path each arm's `ORDER BY
    score LIMIT` kept an arbitrary tie-set of the archive. `-acme` is
    therefore served by the date walk (still a *text* walk, so its FTS
    predicate holds), and a stated `sort=rank` for it is the #324 400.
  - `excluded_text` is applied to the **message** by `arms._message_where`,
    on every arm (five since #475) and the date walk. The lexical `!word` alone excluded
    nothing on the rank path: the vector arms match no words, arm 2 negates
    per chunk, and an OR-ed `--smart` synonym matches past it. Two shapes are
    left out of it: an exclusion beside an `OR` (`a -b OR c` is `(a & !b) |
    c`), and one with no word (`-"`, whose empty tsquery would exclude
    everything). It reads `fts_v2` and, since #426, the attachment file
    names (which match a positive word too), and since #475 the
    attachments' extracted text.
  - A phrase or plain word is **not** a hard filter on the rank path: the
    vector arms still add semantic neighbours, as they always did for plain
    words. `sort=date` is the exact-match ordering.
  - Measured warm on the 130k Mac archive: `invoice OR bill` ~100 ms on
    arm 1 (the old smart OR form costs the same), a phrase 26 ms. Pure
    negation on the date walk is 1 ms (it was ~0.5 s per lexical arm as a
    seq scan on the rank path, which it no longer takes). Measured before
    #426 added the file-name expression to the walk's filter and to the
    exclusion; not re-measured.
  - Splits that keep no compound lexeme (`ab_cd`) now parse as adjacency
    (`<->`) where `plainto` ANDed the parts, so a message holding the parts
    only far apart no longer matches. `e-ticket` is unchanged: both forms
    require the `e-ticket` lexeme itself.
  - **The GUI re-joins a typed query** when absorbing operators and on a
    popover Apply (`filter_parse.joinTokens`). Since #421 its tokenizer
    keeps each token's typed spelling beside the text (`tokenizeRaw`'s
    `raw`, with closed `"…"` pairs kept, like the server's `_tokenize`; an
    unclosed `"` is dropped, where the server keeps it), and a token typed
    with quotes is re-emitted as typed: `"OR"` stays a word and `"-acme"` a
    required term. The one exception is a raw spelling with an apostrophe
    *outside* its quotes, which a pre-#373 server reads as a quote opener; it
    falls back to wrapping the whole text, as an unquoted token with `'` or
    whitespace is. That fallback still keeps a leading `-` outside the
    added quotes (`"-a b"` would require the phrase it was asked to
    exclude).
- Vector retrieval via pgvector HNSW + `halfvec(768)`. Default embedder:
  EmbeddingGemma-300M via fastembed (Gemma Terms — runtime download).
- One embed_worker thread per process (account-agnostic; backend-bound).
  Lazily chunks messages it sees without chunks. Failure model mirrors
  `sync.py`:
    - **Per-message SAVEPOINT** around chunking — poison messages land in
      `failed_chunkings` (keyed on `message_id`) and are skipped on
      subsequent sweeps once `retry_count >= embed_worker_max_chunk_retries`.
    - **Per-chunk SAVEPOINT** around the embedding UPDATE — poison chunks
      land in `failed_embeddings` and are skipped likewise.
    - **Both failure-recording paths use a nested SAVEPOINT** so a logging
      failure can't abort the outer transaction.
    - **Batch-level backend errors do NOT mark chunks as failed.** Transient
      errors (network blips, model load failures) just roll back and back
      off; chunks get re-claimed next sweep. Permanently-broken backends
      surface via repeated WARNINGs rather than silently poisoning the
      entire queue.
- Phase 2 (attachment search) — **shipped**, see
  [docs/superpowers/specs/2026-05-16-hybrid-search-phase2-design.md] and
  [docs/superpowers/plans/2026-05-16-hybrid-search-phase2.md].
  Phase 5 (polish) — separate design + plans.

**The sweep result names both queues, and the loop's backoff reads both
(#259).** `run_embed_worker_once` returned a bare count of embedded chunks,
which `run_embed_worker` read as "did this sweep do work". But the sweep also
runs one `body_lang_detect_batch_size` slice of language detection, so a sweep
that laboured through 200 rows reported `0`, the loop concluded the queue was
empty, and it slept the full backoff — **~340 rows/min**, against the far
higher rate `localmail lang-backfill` achieves on the same queue. Harmless in
steady state (new mail arrives far below one lang batch per sweep, so the
backoff is correct), but on the 100k-row backlog #251 unwedged it was the
difference between ~5 hours and ~25 minutes.

- The rule is the pure
  [src/localmail/search/sweep_pacing.py](../../src/localmail/search/sweep_pacing.py),
  which owns **both** halves — `SweepOutcome.made_progress` (what counts as
  work) and `next_idle_streak` / `sweep_sleep_seconds` (how long to sleep on
  it). Co-located for the same reason as `blob_temps.py`'s minting-beside-
  matching and `shutdown_budget.py`'s two budgets: writing them apart is what
  produced the defect.
- **`SweepOutcome.__bool__` raises `TypeError`.** `LangDetectPass` merely
  declines to define one, which leaves `if not result:` silently always-False;
  raising makes the implicit read that caused #251 *and* #259 impossible rather
  than just discouraged. `lang_visited` counts rows **visited**, not labelled —
  a declined batch still leaves the queue for good.
- The backoff ceiling is `search.embed_worker_idle_backoff_max_steps`
  (default 6 → 35 s at a 5 s interval), not the hardcoded `6` it used to be;
  `next_idle_streak` takes `max_steps` keyword-only **with no default** so the
  config stays the one authority. `0` disables the backoff.
- **`embed-backfill` still breaks its first loop on `sweep.embedded`**, not on
  `made_progress`: it has a second tight loop that drains the language queue
  and reports `visited`/`labelled` separately. The three acceptance harnesses
  *do* break on `made_progress` — they want a fully-populated corpus, and the
  loop cannot spin because every visited row is stamped attempted.
- **The sweep's third pass — lazy chunking — is deliberately not counted.** It
  feeds the embedding queue rather than draining one of its own, so under a
  working backend its output is already reported as `embedded` in the same
  sweep — counting it would double-report. And both chunking passes return rows
  *selected*, not rows drained, which is what made them untrustworthy as a
  progress signal while a zero-chunk row could be re-selected on every sweep
  (#266 — see the blank-text bullet below).
- **A broken embedding backend no longer paces the loop while a language
  backlog drains.** `_embed_table` catches batch-level backend errors itself
  and returns 0 rather than raising, so `run_embed_worker`'s `except` never
  sees them; with `lang_visited > 0` the streak resets and the backend is
  retried once per base poll interval instead of once per ceiling. Deliberate
  (the sweep really is doing work), but it is why the loop's docstring no
  longer claims the backoff throttles a broken backend.

**The log volume that retry pace implies is bounded separately (#267).** A
traceback for each of the two chunk tables every ~5 s — ~24/min, for as long as
the backlog lasts — is what that pace costs unthrottled. The rule is the pure
[src/localmail/search/failure_pacing.py](../../src/localmail/search/failure_pacing.py):
**report a failure, with its traceback, when it is the first on record for that
table, when the exception type changes, or when
`search.embed_worker_failure_report_interval_s` (default 300, `0` disables) has
elapsed since the last report; otherwise stay silent and count.** The next
report names how many it swallowed, so nothing is lost, only deferred.

- **This is not the shape #153 and #239 settled on, and should not be aligned
  with it.** Those log one *terminal* "giving up" line, bounded by a cap and
  backed by a queryable row (`transient_extractions` / `transient_fetches`) with
  a `retry-…` command to clear it. Nothing here is terminal — the backend is
  retried forever and nothing is written to the database on that path, so the
  log is the whole record and it has to keep re-arming.
- **The record holds the exception type, not just a count.** A count alone
  cannot tell a continuing failure from a *different* one arriving mid-incident;
  the second would be suppressed and, worse, reported as a continuation of the
  first, leaving the one traceback on record naming the wrong problem.
- **Success does not clear the record**, which is why the rule is a duration
  rather than a consecutive-failure streak. A backend alternating 200/503 — the
  "network blip" the batch-level handler exists for — makes every failure the
  first of a fresh streak under reset-on-success, so every one carries a
  traceback and the throttle buys nothing. Recovery is expressed by the interval
  instead. An empty-claim sweep likewise touches nothing: only the failure
  branch writes, since the log records what has been *said*, not what the
  backend is doing.
- **Every report carries the traceback**, including the periodic ones. Logging
  it only once per process leaves a long incident undiagnosable from a rotated
  log or the supervisor's `deque(maxlen)` ring buffer, with no way back short of
  restarting the daemon — which also destroys the failing state.
- **The mapping is process state (`embed_worker._FAILURE_LOG`), and
  `run_embed_worker_once`'s `failure_log=` defaults to it.** Throttling log
  output is a process concern, and making the *default* correct is what removes
  the footgun rather than merely making it loud: the four looping callers (the
  daemon loop, `embed-backfill`, three acceptance harnesses) pass nothing and
  are throttled anyway. #234's keyword-only-no-default shape is for a parameter
  whose safe value cannot be the default; here it can. `reset_failure_log()` +
  an autouse conftest fixture keep one test's broken backend from silencing the
  next test's WARNING, the same shape as `secrets.reset_to_default()`.
- **The line names `type(exc).__name__`** and does not leave it to the
  traceback: `str(exc)` is empty for `ConnectionError()`, `MemoryError()` and
  much of what a backend raises, and the message line is what a log grep shows.
  (`version_report` cites this reasoning but renders more — see #296 there: the
  exceptions it *reproduces* come from the OS and the codec machinery, which
  populate `errno`/`filename`/`reason`, so the premise that `str(exc)` adds
  nothing does not hold for them. Not "always", though — that site's own
  docstring names `MemoryError` and `RecursionError` as reachable through the
  same branch, and `format_exception_only(MemoryError())` is the bare type name.
  The type name leading is what covers both cases.)

**Phase 4 (`--smart` query rewriter) — shipped**, see
[docs/superpowers/specs/2026-06-07-smart-query-rewriter-design.md](../../docs/superpowers/specs/2026-06-07-smart-query-rewriter-design.md)
and [docs/superpowers/plans/2026-06-07-smart-query-rewriter.md](../../docs/superpowers/plans/2026-06-07-smart-query-rewriter.md).
Opt-in (`search.rewriter_enabled_by_default` + the per-call `--smart`/`smart=`
flag). [search/rewriter.py](../../src/localmail/search/rewriter.py) is pure helpers
(`build_rewrite_prompt`, `parse_rewrite_response`, `apply_rewrite`); the IO
backends live in [search/rewriter_backends.py](../../src/localmail/search/rewriter_backends.py)
— a template-method base `_HttpJsonRewriter` (does prompt-build + parse;
subclasses implement only `_request`) plus three `httpx`-only backends selected
by `search.rewriter_backend` (`ollama` default | `openai` | `anthropic`) via the
`build_rewriter(cfg)` factory. `OllamaLLMRewriter` → Ollama `/api/generate`
(`format`-constrained JSON); `OpenAICompatRewriter` → any OpenAI-compatible
`/chat/completions` (`response_format` json_object); `AnthropicRewriter` →
Anthropic `/v1/messages` (assistant `"{"` prefill forces JSON, no tool-use). All
use `temperature=0`. The cloud backends read their API key at construction from
the env var named by `rewriter_openai_api_key_env` / `rewriter_anthropic_api_key_env`
(never config/DB); a missing key raises `MissingApiKey`, which `create_searcher`'s
guard turns into graceful "no `--smart`". `rewriter.py` keeps the old deep import
path working via a PEP 562 `__getattr__`.

**The base URL is validated at construction, beside the API key (#235).** A
malformed `ollama_host` / `rewriter_openai_base_url` / `rewriter_anthropic_base_url`
used to surface *per request* as `rewrite_note_code: unreachable`, "could not
reach the rewriter service" — a permanent `config.toml` typo reported in
transient wording, on every search forever, sending the operator to the network.
`InvalidRewriterUrl` is a sibling of `MissingApiKey` (same `RewriteParseError`
base, same guard, same degradation), so the wire says `not_configured` and
`smart_available` is correctly `False`. **No wire contract changed** — the
alternative, a new `invalid_config` note code, would have added a value to an
enum documented across CLAUDE.md, the MCP tool docstrings, and the HTTP schema.

- The rule is the pure
  [src/localmail/search/rewriter_url.py](../../src/localmail/search/rewriter_url.py)`::base_url_error`,
  shaped like `account_names.py::account_name_error` — a message, or `None`.
- **`httpx.URL` alone is not a validator.** It is permissive: only an
  unparseable port raises `InvalidURL`. The far more common mistake —
  omitting the scheme — parses happily as `scheme='localhost'`, and the request
  then fails as an `HTTPError`, i.e. the same misleading "unreachable". The
  check is therefore scheme-in-`{http,https}` **and** non-empty host, *plus*
  the httpx parse so nothing that passes here can still raise at request time.
- Each backend declares `base_url_setting`, the `SearchConfig` attribute name.
  Stringly-typed on purpose: the name is what lets the error tell the operator
  which key to edit, and a subclass that omits it makes
  `_HttpJsonRewriter.__init__` raise a named `TypeError` rather than silently
  skipping the check (a `raise`, not an `assert` — asserts vanish under
  `python -O`, the same reasoning as `upsert_message`'s named `RuntimeError`).
- **Keep the `httpx.InvalidURL` catch in `Searcher.search`** (added by #229).
  It is the backstop for a rewriter constructed some other way, and costs
  nothing.

No new uv extra (`httpx` is already a dep). The rewriter produces
`rewritten_text` (vector arm +
reranker), `expansion_terms` (OR-ed into the lexical arms — see below), and
`extracted_filters` (NL → structured). **`apply_rewrite` merge precedence:
explicit operators win** — the LLM fills only the scalar filter slots
(`after`/`before`/`from`/`to`/`subject`/`has_attachment`) the user left `None`;
it never sets account/folder/lang. **Failure policy lives in the Searcher, not
the rewriter**: the backends raise typed exceptions
(`httpx.HTTPError` subclasses, `RewriteParseError` — incl. a 200-with-missing-
`response`-key); `Searcher.search` catches `(httpx.HTTPError, RewriteParseError)`,
keeps the un-rewritten query, logs `smart rewrite skipped: …`, and surfaces it
on **`SearchPage.rewrite_skipped`** (the CLI prints a `note:`). Relative dates
are resolved LLM-side via an injected `today` (deterministic prompt; testable).
Expansion terms OR into the lexical arms through
`arms.build_lexical_tsquery(free_text, expansion_terms)` →
`websearch_to_tsquery('simple', free) [ || plainto_tsquery('simple', term) … ]`
(free text via websearch since #419; the synonyms stay plain words); **with no
expansion terms it returns the bare free-text tsquery alone**. The callers
re-apply the free text's `-word` exclusions to the message
(`arms._message_where`), so a synonym cannot bring an excluded word back. The multi-term fragment is **parenthesised** because `@@` binds
tighter than `||` in Postgres. `rewriter_max_expansion_terms` (default 8) caps
the OR fan-out. No new migration, **no new uv extra** (`httpx` is already a dep;
Ollama is an external HTTP service). `continue_page`/`grow_pool` reuse the
cached enriched `parsed` and do not re-rewrite (`rewrite_skipped` is a page-1
signal).

**`--smart` over the wire (HTTP + MCP):** the rewriter is also exposed on the
network read surfaces — `POST /v1/search` accepts a `smart` body field and the
MCP `search` tool a `smart` param; both responses carry `rewrite_skipped`
(always present, default `false`). `api.search.run_search` gates it via the
public **`Searcher.smart_available`** property (`self._rewriter is not None`) —
never reaching into `searcher._rewriter` (#71). It computes `effective_smart =
smart and searcher.smart_available` so the Searcher's "no rewriter configured"
`RuntimeError` is never triggered: when `smart` is requested but unavailable,
the un-rewritten query runs and `rewrite_skipped` is `true` (**graceful
degradation** — unlike the CLI, which hard-errors, being interactive). `smart`
applies on the page-1 branch only (`cursor is None`); continuation/keyset pages
report `rewrite_skipped=false`. See
[docs/superpowers/specs/2026-06-08-smart-over-mcp-http-design.md](../../docs/superpowers/specs/2026-06-08-smart-over-mcp-http-design.md).

**Structured rewrite outcome (#176, #175):** every search response also carries
`rewrite_status` — a 5-value enum (`applied` / `unavailable` / `failed` /
`not_attempted` / `not_requested`) — and an optional curated `rewrite_note`
(actionable detail, e.g. `rewriter model '…' is not available; pull it with:
ollama pull …`). `rewrite_skipped` is **kept but now derived**
(`rewrite_skipped_for_status(status) == status in {unavailable, failed}`). The
pure module [search/rewrite_status.py](../../src/localmail/search/rewrite_status.py)
holds the constants, the `classify_rewrite_failure(exc, *, model)` classifier
(curated messages only — no raw exception text on the wire; model name is the
sole interpolated value), and `rewrite_skipped_for_status`. `Searcher.search`
classifies its own page-1 outcome onto `SearchPage.rewrite_status` /
`.rewrite_note` (the `rewrite_skipped` *field* is gone from `SearchPage`);
`api.search.run_search` owns the layer-specific statuses — `unavailable` (smart
requested, no rewriter), `not_attempted` (continuation page — **the #176 fix**
for the silent-no-op), and `not_requested` (smart off, or the empty-ACL
short-circuit). The empty-ACL short-circuit also reports `total_estimate: None`
(uniform with the normal path — **#175**; never `0`). See
[docs/superpowers/specs/2026-06-08-rewrite-outcome-status-design.md](../../docs/superpowers/specs/2026-06-08-rewrite-outcome-status-design.md).
Every response also carries a machine-readable **`rewrite_note_code`** (1:1 with
the curated note, `null` when the note is `null`): `missing_model` / `unreachable`
/ `unparseable` (the three `failed` causes), `not_configured` (`unavailable`),
`continuation_page` (`not_attempted`). The **code is canonical** —
`rewrite_status.classify_rewrite_failure(exc)` returns the code (no `model` arg)
and the pure `note_for_code(code, *, model=None)` renders the human note from it,
so the two cannot drift. See
[docs/superpowers/specs/2026-06-15-rewrite-note-code-design.md](../../docs/superpowers/specs/2026-06-15-rewrite-note-code-design.md).

**Phase 2 notes**:
- `LightweightExtractor` handles 11 formats (PDF, DOCX, XLSX, PPTX, ODT, RTF,
  TXT, Markdown, HTML, CSV, ICS). `DoclingExtractor` is optional, enabled via the
  `[extraction]` uv extra.
- **The extension half of the allowlist reads the *original filename*, never
  `attachment_blobs.path` (#216).** That path is content-addressable
  (`blobs/<aa>/<bb>/<sha256hex>`) and has **no extension by construction**, so
  every `Path(path).suffix` comparison was against `""` — silently reducing
  "MIME *or* extension" to "MIME only" and leaving mis-typed attachments
  (`application/octet-stream` from mobile clients) permanently unindexed. The
  rule is the pure
  [src/localmail/search/attachment_kind.py](../../src/localmail/search/attachment_kind.py)
  (`extension_of`, `is_allowlisted`, `preferred_filename`, `is_pdf`), shared by
  the worker gate, the docling-fallback decision, and both extractors'
  `extract`/`supports`. `extract` takes a keyword-only `filename=`; filenames
  come from `messages.attachments` via `extract_worker._blob_filenames`, whose
  containment predicate is served by `messages_attachments_gin`. A blob is
  content-addressable and global, so it can carry several original names —
  **any** one with an allowlisted extension admits it.
- **A turned-away blob gets a `type-skipped` sentinel row, and that is
  load-bearing (#216).** The gate used to `continue` with no row and no log.
  Two consequences, the second severe. The skip was invisible — no
  `failed_extractions`, nothing queryable. And the blob never gained an
  `attachment_text` row, so it stayed eligible and was re-claimed every sweep:
  since `_claim_batch` is `ORDER BY first_seen_at LIMIT
  extract_worker_batch_size` (default 20), **one full batch of images ahead of
  everything else made every sweep return `touched=0`**, which the CLI backfill
  loop and the daemon worker both read as "queue drained". Extraction then
  stopped for the whole archive. This was live on the Mac deployment: 16,542
  unprocessed blobs, 19 extracted, 0/20 allowlisted in the next claim. The
  sentinel makes the blob ineligible, so the queue advances. It also means
  widening an allowlist does **not** re-open skipped blobs — clear them with
  `DELETE FROM attachment_text WHERE extractor = 'type-skipped'`
  (`retry-failed-extractions` deliberately does not, it is about *failures*).
- `extract_worker` uses `conn_factory` (not pool) so each sweep gets a fresh
  connection — prevents server-side idle timeouts on long extractions.
- `extract_worker` spawn is gated by `cfg.search.run_extract_worker`.
- There is no `failed_attachment_chunkings` table (intentional Phase 2 scope
  decision); persistent attachment-chunk failures surface as repeated WARNING logs.
- `_extract_xlsx` blob-path workaround: openpyxl detects format by file extension,
  so the worker passes `io.BytesIO(path.read_bytes())` instead of the
  extension-free blob path. No other Office extractor has this issue.
- **The OCR engine is configurable and defaults to `auto` (#248).**
  `DoclingExtractor` used to hardcode `ocr_options=EasyOcrOptions(...)`. EasyOCR
  is **not** a docling dependency, so on any install without it every scanned PDF
  raised `ImportError` out of `convert()` — on the **poison-pill** path, burning
  `retry_count` until the blob was given up on. Scanned PDFs are precisely what
  the docling fallback exists for; 743 such rows accumulated on the live Mac
  archive within hours of #216 making the path reachable. The hardcoding also
  **overrode a better default**: docling's own `PdfPipelineOptions.ocr_options`
  is `OcrAutoOptions`, which probes ocrmac → rapidocr → easyocr and, when none
  is installed, passes pages through **without raising** — an honest
  `lightweight-empty` sentinel instead of a failure.
  - The pure [src/localmail/ocr_policy.py](../../src/localmail/ocr_policy.py)
    (`plan_ocr`, `unknown_engine_message`, `OCR_AUTO`, `OCR_DISABLED`) maps
    `search.extractor_ocr_engine` to `(do_ocr, engine_kind)`. It sits at the
    **top level, not under `search/`**, because `config.py` imports `OCR_AUTO`
    as the field default and `localmail.search`'s `__init__` imports `config` —
    same reason `account_names.py` and `fetch_retry.py` live there.
  - The config value **is docling's own registry kind**, resolved through
    `factory.create_options(kind=…)`, so there is no mapping table to drift
    against a docling upgrade. Validation is against the **live**
    `factory.registered_kind` rather than a `Literal` in our config — engines get
    added and renamed (this build registers `tesserocr`, not `tesseract_cli`).
    The one value we own is `"none"` (disable OCR; docling has no such kind).
  - **A missing/unknown engine is an `ExtractorConfigurationError`, which
    subclasses `TransientExtractorError`.** That subclassing is the load-bearing
    part: `_is_transient` already recognises it, so `retry_count` is never burned
    and the bound becomes the #153 transient budget — which exists for exactly
    this shape (not-the-blob's-fault, possibly permanent). Detection is
    `_exc_chain_has_import_error` — matching the **type**, never the message
    text, since each engine words its own. It catches *any* missing docling
    dependency, not only an engine, which is why the WARNING since #405 says
    "a module docling needs". A dedicated `attachment_text` sentinel
    was rejected: it would make the blob ineligible for re-claim, so fixing the
    config would silently *not* re-open the documents it was fixed for (the
    one-way door `type-skipped` documents). Recovery is
    `localmail retry-failed-extractions`.
  - `pyproject.toml`'s `[extraction]` extra installs **`ocrmac ; sys_platform ==
    'darwin'`** — a thin Apple Vision wrapper, no torch and no model downloads.
    On Linux `auto` finds rapidocr instead, which docling pulls in
    transitively (and which the October 2026 round had to cap, see below).
    Measured on the live Mac archive: cold pipeline init ~100 s,
    then **~1.7 s/page warm** — docling caches the pipeline internally, so the
    per-blob `DocumentConverter()` construction is not worth caching ourselves.
- **`ExtractedText` strips NUL bytes on construction, and that is a fix not a
  nicety (#249).** Postgres `TEXT` rejects `\x00` and `attachment_text.extracted_text`
  is the type's only consumer, so a NUL surviving to the INSERT aborted it,
  escaped `_process_blob` into the worker's outer safety net, and was recorded as
  a poison pill under the extractor name **`'unexpected'`** — permanently, since
  the same bytes always re-extract to the same NUL. 128 blobs on the live Mac
  archive (112 PDFs, 10 `text/plain`, 5 `octet-stream`, 1 html) had been given up
  on this way. Normalising in `__post_init__` rather than in each of the eleven
  `_extract_*` methods means a twelfth cannot forget (same by-construction
  reasoning as #67's unconditional ACL check). The rule itself is the pure
  [src/localmail/pgtext.py](../../src/localmail/pgtext.py)`::strip_nuls`, now the single
  implementation shared by `parser.py`, `extract_worker.py`'s failure logging, and
  this boundary — it had been copy-pasted into the first two and simply missing
  from the third.
- **`ExtractedText` also collapses whitespace-only text to the `''` sentinel
  (#266).** `_chunk_attachments_lazily` claims `extracted_text <> ''`, but
  `chunk_attachment_text` returns `[]` for text whose `normalize_whitespace` is
  empty — so a stored whitespace-only row (a scanned page of nothing, layout
  that extracted to spaces) passed the claim, produced no chunk, and was
  **re-claimed on every sweep forever**. Enough of them sorting low in the
  `ORDER BY sha256` claim fill the batch and attachment ingestion stops
  archive-wide: the #216 shape, with the same invisibility (blob chunking has
  no failure table, by design). Placed in `__post_init__` beside the #249 NUL
  strip, and for the same by-construction reason.
  - The rule is the pure
    [src/localmail/search/text_empty.py](../../src/localmail/search/text_empty.py)`::is_blank`,
    shared with the worker's backstop below. It is `not text or text.isspace()`
    — allocation-free and short-circuiting, where `not text.strip()` copies a
    possibly-megabyte string whenever there is leading/trailing whitespace.
    `tests/test_text_empty.py` pins `is_blank(t) == (normalize_whitespace(t) ==
    '')` over every character Python calls whitespace, including the
    `str.splitlines()` boundaries (`\x0b`, `\x1c`–`\x1e`, `\x85`, U+2028).
  - **The backstop is gated on `is_blank`, NOT on the chunker's bare `[]`.**
    `_chunk_attachments_lazily` heals a claimed row that is blank by stamping
    `extracted_text = ''` in place (one INFO line), which is how rows stored
    before the boundary drain out — on first claim, with no migration. Healing
    on `[]` alone would be shorter and today means the same thing, but the
    UPDATE is destructive and **one-way** (`_claim_batch` skips any blob that
    already has an `attachment_text` row, so nothing re-extracts it): a future
    chunker rule that returned `[]` for text with substance would silently
    delete real extracted text archive-wide. Gated this way that case logs a
    WARNING and stays claimable — a loud wedge, which is recoverable, over a
    quiet one-way door, the same call as `type-skipped` and the rejected `'und'`
    sentinel. Healed rows are `extracted_text = '' AND extractor NOT IN
    ('size-skipped', 'type-skipped', 'lightweight-empty')`.
  - **It changes what `_process_blob` sees**, deliberately: step 3's gate is
    `if lw_text.text`, so a whitespace-only lightweight result now falls to step
    4 — the docling/OCR fallback for PDFs (usually right: a lightweight
    extraction of pure space is a scanned page, exactly what the fallback exists
    for, at the cost of an OCR pass on those blobs — see #248 for the timings),
    and the `lightweight-empty` sentinel for everything else.
  - Consequence for `search-status`, **fixed by #277** (see the extraction
    queue bullet below): a healed row used to move into `blobs_pending`, which
    never drained. Pre-existing for every other sentinel; healing added to that
    bucket rather than creating it.
- **The extraction queue has one authority, and `search-status` composes it
  (#277).** `search-status` derived `blobs_pending = blobs_eligible -
  blobs_extracted`, where *extracted* meant `attachment_text.extracted_text <>
  ''`. But `_claim_batch` skips a blob the moment **any** `attachment_text` row
  exists, so every empty-text sentinel — `type-skipped` (#216),
  `lightweight-empty`, `size-skipped`, a #266-healed row — counted as
  outstanding work **forever**, as did every blob parked at a retry cap (#153,
  which writes no `attachment_text` row at all). On the live Mac archive that
  was `blobs_pending 288` against a genuinely empty queue: 106 sentinels + 182
  capped-out failures, none of which any worker would ever claim. Exactly the
  drift #251 found on the language half of the same command.
  - The rule is [src/localmail/search/extract_queue.py](../../src/localmail/search/extract_queue.py),
    which owns the claim predicate (`CLAIMABLE_WHERE_SQL`), the join shape it
    reads (`QUEUE_FROM_SQL`), the SQL mirror of the allowlist
    (`ALLOWLISTED_WHERE_SQL`), and the one thin read `fetch_queue_counts` —
    co-located for the same reason as `blob_temps.py`'s minting-beside-matching.
    **`_claim_batch` composes the same constants**, so the report cannot again
    describe a queue the worker disagrees with.
  - **Four buckets partition `blobs_eligible`**: `blobs_extracted` (a row with
    text), `blobs_no_text` (a row with `''` — every sentinel flavour),
    `blobs_gave_up` (no row, a retry budget exhausted), `blobs_pending` (no row,
    still claimable). `QueueCounts.__post_init__` **raises** when they fail to
    sum, since a gap can only come from a predicate bug and the number an
    operator reads is the command's whole product. `attachment_text.extracted_text`
    is `NOT NULL`, which is what makes the rowed pair exhaustive; `retry_count`
    and `transient_count` are too, which is what keeps `NOT (…)` from going
    three-valued and dropping a row out of *every* bucket. All three joined
    tables key on `sha256 PRIMARY KEY`, so no join can multiply a blob.
  - **`blobs_pending` is not the worker's queue depth — `blobs_claimable` is
    (review follow-up).** The four buckets are allowlist-scoped and
    `CLAIMABLE_WHERE_SQL` deliberately is not (#216 applies the allowlist in
    Python, after the claim), so a non-allowlisted un-rowed blob is real work
    the worker will claim and appears in **no** bucket. Shipping only the four
    would have left `blobs_pending 0` reading as "queue empty" on exactly the
    archive #216 was filed about — 16,542 blobs, 0/20 allowlisted in the next
    claim — i.e. #277's defect inverted, and the under-report is the quieter
    half. `CLAIMABLE_TOTAL_SQL` is its **own statement**, because the honest
    number must not inherit the allowlist, and it composes `QUEUE_FROM_SQL`
    rather than `QUEUE_COUNTS_FROM_SQL` so it never touches `messages` at all.
    It is therefore a different snapshot and is **excluded from the partition
    check** — a worker committing between the two statements can briefly put
    `claimable` below `pending`, and crashing over a race that resolves itself
    would be worse than reporting it.
  - **`ALLOWLISTED_WHERE_SQL` is a hand-maintained restatement of
    `attachment_kind.is_allowlisted`, and the two had drifted.** Pinned now by a
    differential test over the same inputs. Two divergences, both found in
    review: the SQL compared MIME **case-sensitively** and never lowered the
    *configured* values, so a `config.toml` carrying `"Application/PDF"` or
    `".PDF"` matched in the worker and in no counter — which makes SQL
    *under*-count uniformly, so the partition still sums and nothing raises,
    #277's failure mode wearing a different hat. And `'\.[^.]+$'` matched the
    whole of a bare dotfile (`.txt`) where `Path(".txt").suffix` is `""`; the
    regex is `'.(\.[^.]+)$'` now, requiring a character ahead of the final dot.
    Both operands are lowered — the config half in `allowlist_params`, so the
    fragment can assume it. **#280 moved the extension half of both details onto
    `EXTENSION_MATCH_JOIN_SQL`**; `ALLOWLISTED_WHERE_SQL` keeps only the MIME
    comparison's `lower()`, so grepping the named constant for the regex now
    finds nothing.
  - **`blobs_extracted` is now scoped to allowlisted blobs**, where it used to
    be a global `attachment_text` count. That is what lets the four sum; the two
    agreed on the live archive (9202) chiefly because only an allowlist
    *narrowed* after extraction separates them — the case-folding divergence
    above and a blob whose referencing messages were all deleted do too. (#280
    quotes 9203 for the same counter: a later snapshot, one more extraction, not
    a contradiction.)
  - **`blobs_gave_up` is recoverable and `blobs_no_text` is not.** The former
    clears with `localmail retry-failed-extractions`; the latter is terminal by
    design — no `retry-…` command reopens it, the deliberate escape hatch being
    the `DELETE` documented under `SKIPPED_EXTRACTOR` — so a steady non-zero
    reading is **normal**, the same shape as `body_lang_declined`. Break it down
    with `SELECT extractor, count(*) FROM attachment_text WHERE extracted_text =
    '' GROUP BY extractor`; a flat int payload was kept over a nested
    per-extractor map so `--format text` stays one number per line.
    **Only half of `blobs_gave_up` is listable**: the transient budget (#153)
    writes no `failed_extractions` row, so `list-failed-extractions` shows the
    poison-pill half only and a misconfigured OCR engine reads as "nothing
    wrong". Query `transient_extractions` directly for the rest.
  - **The invariant failure is operator-legible, and does not take the report
    with it.** `QueueCountsInconsistent` is a named `ValueError` so
    `search_status` can catch exactly it; the blob read is deliberately the
    **last** one the command makes, so an attachment-side gap still prints the
    embedding and `body_lang_*` counters (nulled blob keys, then a
    `ClickException`) rather than discarding eleven healthy numbers and a raw
    psycopg traceback. `QueueCounts.status_field_names()` / `.status_fields()`
    derive the payload keys from the dataclass fields, so a bucket added to the
    type cannot go missing from the command that exists to report it — the
    hand-copied projection was the last place this drift could hide, apart from
    `misfiled` — see #284 below, which is excluded on purpose. `__bool__`
    raises, like `SweepOutcome`'s (#259).
  - **The partition is one aggregate pass, not five queries.** **Do not split
    it**: one statement is one snapshot under READ COMMITTED, which is the only
    reason `__post_init__` can treat a gap as a predicate bug rather than as a
    worker committing mid-read — split, it becomes an intermittent crash on a
    live archive.
  - **The eligibility lookup is decorrelated, and that is #280's whole fix.**
    `search-status` measured **13:28.45** on the 127k-message Mac archive and
    now measures **0.97 s**, with every counter byte-identical (9491 / 9203 /
    106 / 182 / 0). That 0.97 s covers `CLAIMABLE_TOTAL_SQL` too, closing the
    measurement #277 left open. (Session 21 separately clocked the pre-fix
    eligibility counter *alone* at **13:04** and the four-bucket pass at
    **14:07**; those are components of the same 13:28, not rival totals.) The
    extension half reads original filenames out of `messages.attachments`
    (#216); written as a correlated `EXISTS` it was a `SubPlan` re-executed
    once per blob, because `messages_attachments_gin` needs a **constant**
    operand and correlating on `b.sha256` costs a `Seq Scan on messages`
    instead.
    - `EXTENSION_MATCH_JOIN_SQL` resolves it once for the whole archive as a
      `LEFT JOIN` over `SELECT DISTINCT`, and hangs off `QUEUE_COUNTS_FROM_SQL`
      rather than `QUEUE_FROM_SQL` — the latter is shared with `_claim_batch`,
      whose join keys must stay three primary keys. The shipped form does
      **not** restore the index plan: it is one `Seq Scan on messages` +
      `HashAggregate` for the whole archive, i.e. the scan paid once rather
      than once per blob. `messages_attachments_gin`'s remaining user is
      `extract_worker._blob_filenames`, which does pass a constant.
    - **A `LEFT JOIN`, not an uncorrelated `IN (SELECT …)`.** The subquery form
      reads better and plans the same way until the planner *estimates* the
      hashed subplan will not fit `work_mem`, at which point it plans the
      per-row form and the fix is undone on precisely the archives it was
      written for. The estimate is made at plan time from statistics — Postgres
      does not detect overflow at runtime and switch — so bad statistics can
      choose that form on an archive that would have fit. A hash join spills to
      disk instead.
    - **`jsonb_typeof(m.attachments) = 'array'` guards the expansion.** The
      correlated form carried `m.attachments @> …`, a single-relation qual the
      planner pushed below the lateral, so `jsonb_array_elements` only ever saw
      arrays; decorrelated there is no restriction on `messages` and every row
      is expanded. `jsonb_array_elements` raises `22023` on an object or scalar
      and the column is `JSONB NOT NULL DEFAULT '[]'` with no `CHECK`, so one
      malformed row — a restore, a hand `UPDATE` — would abort the statement,
      escape `search_status`'s narrow catch, and take the eleven healthy
      counters with it. No writer produces one today; the guard keeps the
      failure mode where the read ordering put it.
    - **`DISTINCT` is load-bearing, and no runtime guard covers it.** A blob is
      content-addressable and global, so every message carrying those bytes
      names it independently; without it a blob several messages named
      admissibly fans out into one row per message, inflating every counter.
      The partition check does **not** catch this — the fan-out multiplies
      `eligible` and the buckets equally, so each duplicated row still matches
      exactly one bucket, the sum holds and `misfiled` stays `0`. The only
      symptom that reaches an operator is `pending` diverging from `claimable`,
      i.e. #277's failure mode returning.
      `test_a_blob_two_messages_both_named_admissibly_is_counted_once` is the
      sole pin; it is load-bearing, not redundant.
    - The regression pin is a **plan** assertion, because nothing about the
      answers changes, and it is two assertions because either alone has a
      hole. `test_extract_queue_sql.py` walks `EXPLAIN (FORMAT JSON)` and
      requires that no scan of `messages` sit under a `SubPlan` — structural,
      so it holds at any scale, but blind to a `LEFT JOIN LATERAL`
      re-correlation, which keeps the join and merely makes it per-blob. So it
      also walks `EXPLAIN (ANALYZE)` and requires `Actual Loops == 1` on a
      **seeded** fixture; on the empty tables `db_conn` yields every form
      reports `0` loops and that assertion would be vacuous. Both keep the
      pre-#280 predicate verbatim as a negative control — the same role
      `--predicate-form pre75` plays in `run_browse_explain.py`.
  - **The buckets have one authority: `BUCKET_WHERE_SQL` (#284).** The SELECT's
    aggregates, `__post_init__`'s sum, and the `misfiled` guard are all derived
    from that mapping, so a fifth disposition cannot reach one and miss
    another. `misfiled_count_sql` closes the gap the sum check leaves — a sum
    is *implied by* a partition but does not *imply* one, so a blob counted
    twice plus a blob counted not at all adds up correctly. It casts each
    predicate to `int` and demands exactly `1`; `IS DISTINCT FROM` rather than
    `<>` because the total goes SQL `NULL` as soon as any predicate does, which
    is what relaxing one of the `NOT NULL` columns the predicates pivot on
    would produce, and a `NULL` filter condition counts nothing and reports the
    archive healthy. It takes its buckets as a **parameter** so the detector can
    be tested against contrived predicates — the production four are
    structurally incapable of overlapping, which is why nothing tested this.
    `misfiled` is the one field `status_field_names()` excludes: its only
    non-zero value raises, so reporting it would put a permanently-`0` line in
    front of an operator. **Its scope is one blob against the four buckets** —
    it cannot see a blob duplicated by a join fan-out (see `DISTINCT` above),
    because each duplicate still lands in exactly one bucket. Because the field
    defaults to `0`, an aggregate that stopped arriving — deleted, or degraded
    to a constant — would leave `class_row` filling that default and the guard
    silently off, reporting every archive healthy. The pin therefore asserts on
    `QUEUE_COUNTS_SQL` **without calling `misfiled_count_sql`**: each bucket
    predicate must appear exactly twice (its own `FILTER`, and the misfiled
    sum). Comparing the function's output against the SQL built from it is a
    tautology that survives replacing the whole expression with
    `0 AS misfiled` — as does the substring `"AS misfiled"`.
- **Transient classification of third-party docling failures (#47)**:
  `extract_worker._is_transient` recognises only the narrow builtin
  `_TRANSIENT_EXC_TYPES` (`ConnectionError`/`TimeoutError`/`MemoryError`) plus
  `TransientExtractorError` — broadening it (e.g. `OSError`) would mis-classify
  permanent `ENOENT`/`EACCES`. docling's network errors are *third-party*
  classes (`requests`/`httpx`/`urllib3`/`huggingface_hub`/`aiohttp`) outside
  that hierarchy, so `DoclingExtractor.extract` opts them in **at the wrapper**:
  a `convert()` failure whose cause/context chain contains a package in
  `extractor._TRANSIENT_THIRD_PARTY_MODULES` is re-raised as
  `TransientExtractorError` (retried next sweep, not poison-pilled). The
  chain walk is the shared pure `extractor.iter_exc_chain` generator, reused
  by both `_is_transient` and `_exc_chain_has_transient_module`. To add a
  newly-observed transient package, extend the frozenset — never widen the
  builtin `_TRANSIENT_EXC_TYPES`. **Transient retry cap (#153, resolved)**: the
  transient path deliberately never touches `retry_count` (reserved for
  poison-pill semantics), so a *permanently* failing third-party network error
  (`huggingface_hub` 401/403 from a misconfigured token, 404 for a removed
  model) used to re-attempt every sweep forever. The fix adds a **separate**
  counter table `transient_extractions` (migration `0025`, keyed on `sha256`,
  independent of `failed_extractions`): `extract_worker` bumps
  `transient_count` on each transient classification via
  `_record_transient_safely` (nested SAVEPOINT, like `_record_failure_safely`),
  the `_claim_batch` query excludes a blob once `transient_count >=
  cfg.extract_worker_max_transient_retries` (default 5 — larger than the
  poison-pill cap of 3 because transients are often genuinely recoverable, but
  now bounded), and a successful extraction calls `_clear_transient` so the cap
  measures **consecutive** failures only (the claim returns the prior
  `transient_count` as a 5th column so the reset DELETE is skipped on the common
  no-history path). At the cap the worker logs one distinct *"giving up"*
  WARNING instead of repeating the per-sweep retry line. Recovery: `localmail
  retry-failed-extractions` now clears **both** `failed_extractions` and
  `transient_extractions` rows (per-blob with `--sha256`, else all). The pure
  boundary `transient_budget_exhausted(count, cap)` (`count >= cap`) matches the
  SQL `transient_count < cap` filter.

**Language detection: a declined row leaves the queue (#251).** `body_lang`
detection had stopped **archive-wide on both deployments** — the Mac frozen at
7744 labelled against 100020 pending, for weeks. `run_lang_detect_pass` claimed
`body_lang IS NULL AND body_text IS NOT NULL ORDER BY id LIMIT N`, and a row the
detector *declined* stayed NULL, so it kept satisfying the predicate and, under
a stable ordering, was re-claimed **in the same position forever**. Once the
first `body_lang_detect_batch_size` rows were all unlabelable — separator
blocks, bare URLs, bodies under the 20-char floor — nothing behind them was ever
reached. Same shape as #216's un-rowed blob.

- **The record lives in its own column, not in `body_lang`.** Migration `0035`
  adds `messages.body_lang_attempted_at`; the claim gains
  `AND body_lang_attempted_at IS NULL`. `body_lang` keeps meaning exactly
  "detected language, else unknown", so **no reader changes**. A sentinel value
  (`'und'`) was rejected: it would have needed four readers to learn to exclude
  it (`arms.py`'s `lang:` filter, `searcher._maybe_warn_unpopulated_body_lang`,
  `search-status`, migration 0015's index) and would have repeated the
  **one-way door** CLAUDE.md already documents for `type-skipped` — lowering
  `body_lang_min_confidence` would silently not re-open the rows it was lowered
  for. `localmail lang-backfill --retry-declined` (→ `lang_detect.retry_declined`)
  is the escape hatch the sentinel cannot have.
- **`CLAIMABLE_WHERE_SQL` / `DECLINED_WHERE_SQL` are the one authority**, shared
  by the claim, `search-status`'s two counters, and (by hand, with a test)
  migration 0035's index predicate. The drift they prevent is what hid the bug:
  `search-status` reported 100020 rows "pending" that the worker would never
  claim. A test pins that the two predicates are disjoint and jointly exhaustive.
- **`0035` replaces 0017's index under a NEW name** (`messages_body_lang_pending_idx`
  → `messages_body_lang_claimable_idx`). `CREATE INDEX IF NOT EXISTS` matches on
  **name only**, so recreating the old name with the new predicate would have
  silently no-opped on every host that already had it, leaving the worker on an
  index that no longer matches its claim.
- **The return type carries both counts** — `LangDetectPass(visited, labelled)`.
  This is the second half of the bug, and it is load-bearing: the function used
  to return *labelled*, and both drain loops broke on 0, so skipping declined
  rows alone would still have stopped them on the first unlabelable batch.
  Loops terminate on `visited == 0`. There is deliberately **no `__bool__`** —
  an implicit reading of this exact value is the defect.
- **Poison rows are stamped too.** The exception branch rolls back to its
  savepoint, discarding the stamp, so `_mark_attempted_safely` rewrites it under
  a *second* nested savepoint — `SAVEPOINT` outside the `try`, like
  `record_failed_message` and `record_attempt`. Without it a body that reliably
  crashes the detector starves the queue exactly as a declined one did.
- **`body_lang_pending` was redefined** to mean claimable work only; the
  turned-away remainder is the new `body_lang_declined`. Rows labelled before
  0035 keep a NULL `attempted_at` — legal, and never consulted, since the claim
  excludes `body_lang IS NOT NULL` first.

**The detector sees the body with URLs stripped (#255).** Unwedging detection
in #251 immediately exposed the next defect: **17% of all labels** on the live
Mac archive (17129 of 100922) named a language with no plausible presence in
it — Yoruba the second most common at 7593 rows, plus `fi`, `eo`, `et`, `cy`,
`la`, `az`. The mail is English marketing/newsletter traffic whose bodies are
mostly tracking URLs with high-entropy path segments; lingua scores that soup
above `body_lang_min_confidence` and lands on a low-resource language. The
errors are **correlated**, so `lang:en` was excluding ~7600 English newsletters
— the inverse of the filter's purpose.

- **The rule is the pure
  [src/localmail/search/lang_text.py](../../src/localmail/search/lang_text.py)`::normalize_for_detection`**,
  applied *only* inside `LinguaDetector.detect`. `messages.body_text`, the FTS
  tsvector, chunking and embeddings all still see the original body — this
  changes what the detector reads, never what the archive stores.
- **The length floor measures the normalised text**, and that ordering is
  load-bearing. A body of pure tracking URLs clears the 20-char floor when
  measured raw and earns a confident wrong label; normalised it is empty and
  correctly declines.
- **Two changes were needed, not one.** URL-stripping alone resolved 69% of the
  bad rows, full-accuracy mode alone 48%, together **99%**. The issue framed
  them as alternatives. `body_lang_low_accuracy` now defaults **False**, and
  `LinguaDetector.__init__`'s own default was aligned to match so the two
  cannot drift.
- **Three assumptions measured false, all recorded so they are not re-tried.**
  Full accuracy is **227 MB peak RSS, not ~1 GB** (low is 239 MB — full is
  *cheaper* and 2.3× faster; lingua loads per-language models lazily either
  way), so the old config comment was simply wrong. Raising
  `body_lang_min_confidence` 0.65 → 0.90 moved implausible labels 64 → 62 of
  500 — low-accuracy lingua is *confidently* wrong, so a confidence floor
  cannot discriminate. And the U+034F preheader padding the issue highlights
  contributes **nothing**: an ablation shows invisible-character, email,
  HTML-tag and separator-rule stripping each add **zero** once URLs are gone.
  **Do not add normalisation steps here without a measurement.**
- **`reopen_all` / `lang-backfill --relabel` is the escape hatch
  `retry_declined` cannot be.** A row carrying a wrong label is neither
  claimable nor declined, so `--retry-declined` cannot reach it; only a policy
  change needs this and it discards every label, hence the confirmation prompt.
  `RELABELABLE_WHERE_SQL` joins the other two as one authority per predicate —
  claimable and declined are disjoint subsets of it.
- **A "detected but implausible" sentinel was rejected**, for the reason #251
  rejected `'und'` and #216's `type-skipped` documents: it is a one-way door.

**`bm25_field_boosts` weight normalization**: `arms.py` normalises the raw
boost values by `max(raw)` to satisfy `ts_rank_cd`'s `[0, 1]` weight
requirement. Config values above 1.0 are therefore treated as *relative*
weights, not absolute — e.g. `{"subject": 3.0, "from": 2.0, "body": 1.0,
"to": 0.5}` is equivalent to `{"subject": 1.0, "from": 0.67, "body": 0.33,
"to": 0.17}` after normalization.

**`body_html` in FTS (migration 0006)**: the generated column `fts_v2` on
`messages` includes `body_html` concatenated with `body_text` at weight C.
This deviates slightly from the plan (which had only `body_text`). HTML
markup tokens (tags, attribute names) may dilute ranking slightly for
heavily-marked-up messages; this can be revisited in a later migration if
needed. The current approach is fine for plain-text–heavy archives.

**`_split_statements` in `db.py`**: the migration runner delegates to
`sqlparse.split` so dollar-quoted bodies (`$$ ... $$` / `$tag$ ... $tag$`),
single-quoted string literals, and `--` / `/* */` comments don't trip the
splitter on embedded semicolons. Pure-comment fragments after the final
statement are dropped; comments attached to a real statement are preserved.

`pyproject.toml` floors `sqlparse>=0.6`, and that floor is **security-driven**
rather than functional: three HIGH advisories (dollar-quote ReDoS,
`TokenList.__init__` CPU DoS, quadratic `group_comments`) and one medium
string-breakout advisory all land on `<= 0.5.5`. Nothing attacker-controlled
reaches the parser — this function is its only consumer and it reads our own
numbered migration files — so the bump is hygiene, not incident response,
which is why it was **verified rather than assumed**: splitting every
migration on disk yields byte-identical statement lists under 0.5.5 and 0.6.0.

**`pypdf>=6.16.1` and `icalendar>=7.1.3` are the security floors where the
input IS attacker-controlled**, which is the case the sqlparse note above
contrasts against. Both are parsed straight out of email attachments —
`extractor._extract_pdf` calls `PdfReader`/`page.extract_text()`, and
`_extract_ics` calls `Calendar.from_ical` — so the four DoS advisories they
carry (Dependabot #66–#69: an infinite loop in pypdf's
`TreeObject.insert_child`, unbounded runtime/memory retrieving outlines and
extracting XForm objects, and algorithmic complexity in icalendar's
`Component.__eq__`) are reachable by anyone who can email the archive.

- **They are still floors and not an incident**, because the blast radius was
  already bounded: a hostile attachment costs one extraction slot and then
  poison-pills under #153's transient budget. What it cannot do is stall the
  archive, which is what makes this a bump rather than a rollback.
- **The icalendar floor is the fix, not a formality.** Its vulnerable range is
  `>= 7.1.0, < 7.1.3` — *above* the old `>=6.0` floor — so the declaration
  read as unaffected while the resolver, picking the newest compatible
  release, landed squarely inside the window (the lock held 7.1.0). A floor
  that a vulnerable version satisfies is not a floor. Do not read a
  `vulnerable_version_range` against the declared floor; read it against
  `uv.lock`.
- **Verified rather than assumed**, the same way sqlparse was: extraction over
  six PDF/ICS shapes (native, multipage, outlined, scanned, a two-event
  calendar, an empty one) is **byte-identical** across the bump, and the 99
  extraction tests pass. The script is not kept — it builds its fixtures with
  reportlab/PIL exactly as `test_extractor.py` does, which is where a
  permanent regression gate for this already lives.

**`transformers>=5.10.0` is the third security floor, and the one that is
*not* on an attacker-controlled path** (Dependabot #70, HIGH, CVE-2026-9856,
range `< 5.10.0`). It arrives via docling under the `[extraction]` extra,
`grep -rn transformers src/` is empty, and the advisory is a path traversal in
`save_pretrained` via chat-template names — a **write** path localmail never
calls. So this is the sqlparse case (hygiene), not the pypdf/icalendar one.

- **It is declared even though nothing imports it**, which is the corollary of
  the lesson `icalendar` taught: the lock is the state, the floor is the
  constraint, and a lock-only fix says nothing about what a re-resolution may
  pick. Listing a package we do not import follows `ocrmac` beside it — that
  one is there for the same reason, to shape what docling does.
- **The advisory was reachable in the lock and invisible in the manifest**:
  `transformers` appeared in neither `[project.dependencies]` nor any extra,
  so there was no floor to read against at all. Read
  `vulnerable_version_range` against `uv.lock`.
- **Verified end to end, not by the test suite**, because the suite cannot see
  this: every docling test mocks the converter, so nothing in it loads the
  layout models a transformers bump moves. A one-off probe built an image-only
  PDF (PIL + reportlab, as `test_extractor.py` does), confirmed
  `LightweightExtractor` finds no text in it, and ran a **real** OCR pass
  through `DoclingExtractor` before and after. The extracted string is
  byte-identical (`"Invoice 4711 total 250 EUR"`), and the run reports
  `Loading weights: 770`, which is what proves the bumped package is on the
  path rather than merely installed. The probe is not kept, for the reason the
  pypdf/icalendar one was not.
- **The bump was larger than the pre-measurement**: `uv lock --dry-run` had
  reported 5.8.1 → 5.15.1 plus one `safetensors` bump and "nothing else". The
  real re-lock moved **three** packages — `transformers 5.16.1`,
  `safetensors 0.8.0`, `tokenizers 0.23.1` — partly because the declared floor
  changes the resolution and partly because a release landed in between. A
  dry-run measures the resolution at the moment it runs; it is not a promise
  about the one that ships.

**`httpx2>=2.12.0` (dev group) and `vitest ^4.1.11` (`gui/`) are dev-only
floors** (Dependabot #72–#77, closed with #367's PR). Neither is reachable by
mail: `httpx2` exists only for Starlette's `TestClient` (#192), and `vitest`
never ships.

- **`httpx2>=2.12.0` also floors `httpcore2`** without naming it, because each
  `httpx2` release pins `httpcore2` exactly (`==2.12.0` for 2.12.0). That pin is
  a constraint, so the declared floor governs what any re-resolution may pick.
  That makes this unlike the `transformers` case above, which had no floor to
  read against at all.
- **`httpx2-jsfetch` entered the lock under an emscripten-only marker** and is
  installed on neither host.
- **`npm audit fix` moved `nanoid` 3.3.16 → 3.3.19** in the same PR (vite →
  postcss, build-time, a lock-only patch bump). Dependabot had not raised it
  yet; `npm audit` did, so read `npm audit` as well as the Dependabot list
  when touching `gui/`.
- **Dependabot #71 (`accelerate <= 1.14.0`) is left open on purpose.** No fixed
  release exists. It arrives via `docling-slim[standard]` (ibm-models 4 no
  longer depends on it), under the `[extraction]` extra, and the path traversal needs a malicious
  sharded checkpoint index. The layout models come from the HF hub, never
  from mail. Revisit when a fixed release lands.

**The October 2026 round (Dependabot #81–#114) raised five floors, added two
caps and one npm lock, and only pypdf is on an attacker-controlled path.** 32
alerts were open: the range holds 34 numbers, and #100 and #102 (devalue) were
auto-dismissed by Dependabot. Each floor's and cap's reasoning sits beside it
in `pyproject.toml`.

- **`pypdf>=6.19.0`**: eight HIGH DoS advisories (#105–#112), the same family
  as #67–#69 and the same reach, `_extract_pdf` over an emailed PDF.
- **`urllib3>=2.8.0`, `oauthlib>=4.0.0` and `pyjwt>=2.15.0` (in `[mcp]`)** are
  hygiene, and each is **newly declared** because none was. They arrived
  transitively with no floor to read the range against, the `transformers`
  lesson.
  - urllib3's only reverse dependency is `requests`. Its peers are Google, the
    HF hub and rapidocr's model host (`modelscope.cn`); nothing mail-borne
    reaches it.
  - oauthlib's two advisories are in its *server* endpoints. localmail is only
    ever the OAuth client (`InstalledAppFlow` and the admin `Flow`).
  - `mcp` itself requires `pyjwt[crypto]`. In the MCP SDK only the *client*
    credentials extension imports it, and the mounted server never loads that.
    oauthlib's signed-token helpers and google-auth's `id_token` also import
    it lazily, but `src/` calls none of them. So #90 is CRITICAL in name only
    here.
- **`docling>=2.118.1` was a raised floor, not a new one** (it was `>=2.94.0`).
  #113 is filed against `docling-slim` and #114 against `docling`. docling
  2.118.1 pins `docling-slim==2.118.1`, so one floor clears both. The
  advisory is in HTML browser-rendering, and `DoclingExtractor` is PDF-only.
- **docling was locked at 2.118.1, not the newest release** (superseded:
  it is on 2.141.0 since the deferred bump, below). A plain
  `--upgrade-package docling` lands on 2.138, which moves `docling-ibm-models`
  3 → 4 (new layout models) for no security gain. The lock was made with
  `-P 'docling==2.118.1' -P 'docling-slim==2.118.1'`. A later bare
  `uv lock --upgrade` will take that major; treat it as its own change, with
  its own OCR probe.
  - **The pin did not hold the rest of the extraction stack still**, and an
    earlier wording here implied it did. docling-slim 2.118.1 requires
    `docling-parse>=7`, so the native PDF parser moved 6.2.0 → 7.22.3 (a
    major, released the day before the lock). docling-core moved 2.78 →
    2.101.1, and `doclang` 0.7.3 arrived as a new dependency.
- **Two caps were needed, and the review found both** (`rapidocr<3.10`,
  `opencv-python<5`, in `[extraction]`).
  - **rapidocr 3.10.0 broke OCR outright.** docling 2.118.1's
    `rapid_ocr_model` imports `COMMON_LANG_ALIASES` and `PP_OCRV6_LANGS` from
    `rapidocr.utils.model_resolver`. 3.10.0 (released 2026-10-08) removed
    both, but docling's declared range (`>=3.9.1,<4`) admits it, so the
    resolver took it. Every rapidocr pass raised `ImportError`, which surfaces
    as an `ExtractorConfigurationError` (#248). rapidocr is the engine `auto`
    finds on Linux, so every scanned PDF on the DGX would have spent its
    transient budget and been given up on.
  - **The Mac never showed it**, because `auto` picks ocrmac there, and the
    first probe ran only `auto`. Probe the engine each host actually uses.
  - **The rapidocr re-resolution then put OpenCV 5 in the lock**: 3.10 swapped
    to `opencv-python-headless`, uncapped, and the lock took 5.0.0.93. But
    `docling-ibm-models` 3.13.2 (TableFormer) imports cv2 and declares
    `<5.0.0.0`. docling requests neither of its OpenCV extras, so nothing
    enforced that cap. It is enforced now, and the lock holds
    `opencv-python` 4.14.0.94.
- **docling 2.118 changed how it chooses what to OCR, and that changed
  output.** The new default `OcrMode.DEFAULT` (= `PDF_AWARE_LAYOUT_REGIONS`)
  OCRs each layout region; 2.97 OCRed the bitmap-covered page. Under ocrmac,
  a scanned three-row table came back as loose lines with the table
  structure gone and one cell (`3`) dropped. rapidocr was unaffected.
  `extractor._ocr_the_whole_page` sets `OcrMode.FULL_PAGE` for every engine.
  That is the right reading here anyway: `DoclingExtractor` only sees PDFs
  the lightweight path found no text in, so its pages are images. It is
  pinned by `test_pdf_pipeline_options_ocr_the_whole_page`, which skips in CI
  because CI does not install `[extraction]`.
- **Verified by a before/after probe, not by the suite**, for the reason
  `transformers` was: every docling test mocks the converter, and the OAuth
  tests mock the flow.
  - **First pass:** `LightweightExtractor` over seven PDF shapes (outlines,
    page labels, embedded files, FlateDecode, multipage, scanned), the consent
    URL and token-exchange request **both** production flows build
    (`InstalledAppFlow`, admin `Flow`, HTTP transport mocked), and one real
    `DoclingExtractor` pass under `auto` over a one-line scanned PDF and a
    native one. All byte-identical. That docling evidence was **too narrow to
    see either defect above**.
  - **Second pass, after the review:** `main` ran in its own worktree venv, so
    `main` was compared with the branch. It ran a real `DoclingExtractor` over
    three PDFs (a scanned invoice, a scanned table, a native table) under
    **both** `rapidocr` and `auto` (= ocrmac on the Mac). All six outputs are
    byte-identical to `main` with the caps and `FULL_PAGE` in place; before
    them, three rapidocr outputs were `ImportError`s and two ocrmac outputs
    differed. The probes were not kept, like their predecessors (one is
    kept since the 2.141 bump: `tests/acceptance/probe_docling_ocr.py`).
  - **Not covered:** aarch64. The DGX's rapidocr and OpenCV run the same
    Python with different native wheels, so a scanned PDF there is the
    post-deploy check.
- **docling 2.118 `torch.compile`s its layout model by default**, so the first
  extraction in a process now logs a block of `torch._dynamo` graph-break
  warnings (~35 lines, once per process) into `daemon.err.log`. The output is
  unchanged; this is noise, not a fault. Do not "fix" it without a reason.
  (Gone on 2.141: the same probe logs 35 `_dynamo` lines on 2.118.1 and none
  on 2.141.0, on the Mac.)
- **`npm audit fix` in `gui/` moved `devalue` 5.8.1 → 5.9.4** (#99, #101, #103,
  #104) and `source-map-js` 1.2.1 → 1.2.2 (build-time, not yet raised by
  Dependabot), lock-only. All four are hygiene for one reason that covers the
  parse-side #99 as well as the `stringify`/`uneval` ones: devalue is
  `"dev": true`, pulled in only by svelte. The GUI is plain Vite + Svelte with
  no SvelteKit server, so devalue never touches a request.
- **#398: on 2.118.1, setting `extractor_ocr_engine = "ocrmac"`
  explicitly fails every pass**, because ocrmac wants `en-US` rather than
  `en`, while `auto` did not forward the language list. Fixed with the 2.141
  bump by the `iso:en` default (see the bump's bullets below).

**docling converts PDFs and nothing else, and before this it converted
anything (the October 2026 second round, Dependabot #115–#132).** The round
added 15 docling advisories (#116, #118–#131), every one in a non-PDF backend
(HTML, JATS, ODF, ODS, LaTeX, BoxNote, `DoclingDocument` JSON) or in remote
fetching. #116 is fixed in 2.120.3, the rest in 2.131/2.132, and every
release from there needs
`docling-ibm-models>=4.0.2`, i.e. new layout models. Checking whether
"`DoclingExtractor` is PDF-only" made them unreachable found it did not.

- **The hole:** `DocumentConverter` admits every `InputFormat` unless given
  `allowed_formats`, and it picks a backend by **sniffing the bytes** of our
  extension-less blob path. Meanwhile `is_pdf` routed the blob there on a MIME
  type and filename the sender wrote. Reproduced on the live install: HTML
  bytes sent as `application/pdf` / `invoice.pdf` fail pypdf, fall back to
  docling, and come back as extracted text from the **HTML backend**. That
  put #122 (the unbounded `rowspan` DoS) on a mail-borne path.
- **The ODT variant failed only because `odfdo` is not installed**, and it
  failed in the wrong class. The `ImportError` read as a missing OCR engine,
  so a hostile file was held on the transient budget and logged as `OCR
  engine 'auto' (search.extractor_ocr_engine) is not usable`. A future docling that pulls `odfdo` in would
  have made #116 (local file read, contents embedded in the output, which we
  store and serve) live.
- **The fix is `extractor._pdf_only_converter_kwargs`** (renamed
  `_converter_kwargs` by #400, which also moved the pipeline options into it
  and deleted the second, bare construction path — see below). It
  closes the class for every docling version rather than chasing it per
  advisory, and a disguised file is now refused as a plain `ExtractorError`,
  a poison pill.
- **It fails closed** (review of #399). It first returned `{}` when
  `InputFormat` could not be imported, on the theory that docling was then
  absent. But it is only called after `DocumentConverter` imported, so that
  branch is reachable in production only from a docling that *moved*
  `InputFormat` — exactly the upgrade deferred below — and it would have
  reopened every backend with nothing logged and CI green. It raises
  `ExtractorConfigurationError` now: the install's fault, held on the #153
  transient budget, cleared by `retry-failed-extractions`. The 8 tests that
  fake `_try_import_docling` stub this function too (9 since #400, the
  wiring tests excepted, which install fake docling modules); measured on
  #399's function, without the stub 3 fail
  and **5 keep passing while testing nothing**, because
  `ExtractorConfigurationError` is a `TransientExtractorError` and satisfies
  their assertions before the fake `convert()` runs.
- **Filed, not fixed, from the same review:** #400 (the pre-existing
  `except Exception: converter = None` drops the OCR configuration silently,
  and a construction failure in the bare fallback is poison-pilled — under
  `'docling'`, not `'unexpected'` as filed: `_process_blob` records a
  docling raise under `dl.name`) and #401 (the opaque-bearer `/mcp` path never checks a
  token's RFC 8707 binding). **Both are fixed now** (#401: see the RFC 8707
  bullet under the MCP server section).
- **#400: there is one converter, configured, or none.** The fallback is
  deleted rather than logged, by operator decision. It existed for docling
  builds without the option classes, which the `docling>=2.132` floor no
  longer admits, so the only way left to reach it was a broken install. And
  what it produced there was an extraction made with docling's default OCR
  engine, languages and mode, stored as an `attachment_text` row that
  nothing ever re-extracts: the one-way door `type-skipped` documents.
  - `_converter_kwargs(cfg)` returns `allowed_formats` and `format_options`
    together and fails closed on an unimportable `InputFormat` or
    `PdfFormatOption`; `_build_pdf_pipeline_options` raises on an
    unimportable `PdfPipelineOptions` rather than returning `None`. A
    `DocumentConverter(...)` that raises is wrapped too, and the options
    are built *inside* that guard, so a non-import failure there (a
    pydantic `ValidationError` on a bad language list) is wrapped as well.
    Each is an `ExtractorConfigurationError`: held on the #153 transient
    budget, cleared by `retry-failed-extractions`, never a `'docling'`
    poison pill. Construction never sees the blob, so none of it is the
    blob's fault. (The two import sites convert `ImportError` only; any
    other exception raised *while importing* reaches the guard instead.)
  - **The same silent default sat one call deeper (review of #404).**
    `_try_import_ocr_factory` caught `Exception` and returned `None`, so
    `ocr_options` was left unset — on docling 2.141 that is `auto`,
    `lang=[]` and region mode, i.e. every setting this bullet protects,
    dropped with no log line. And `_ocr_the_whole_page` skipped a missing
    `OcrMode`, storing a region-mode extraction. Both were "older docling"
    tolerances the floor no longer admits. `_import_ocr_factory` (renamed:
    it no longer returns `None`) and `_ocr_the_whole_page` raise
    `ExtractorConfigurationError` now. `PdfFormatOption` was inside the
    guarded `try` before #400 and briefly was not; it is again.
  - **No new log line.** The worker already logs every transient or
    configuration error as a per-blob WARNING carrying the exception text,
    which is what the issue asked for.
  - The fakes that stubbed `_pdf_only_converter_kwargs` stub
    `_converter_kwargs` now. Each new pin was mutation-checked: restoring
    the fallback, returning `None` for missing pipeline options, and
    dropping `format_options` each fail exactly the test written for it.
    The review round added six more, each caught by its own test: the
    factory or `OcrMode` silent again, the options built outside the guard,
    the guard narrowed to `TypeError`, and `cfg` replaced by `SearchConfig()`
    in either `_converter_kwargs` or `extract` — the last **survived every
    test** until the wiring test asserted the extractor's own config reaches
    the pipeline (its stub had ignored its argument).
  - **#405: a docling that is present but will not import is held, not
    "not installed".** `_try_import_docling` caught every `ImportError` and
    returned `None`, so a partial `uv sync` stored `lightweight-empty` for
    every scanned PDF: the same one-way door, one step earlier. It now asks
    `importlib.util.find_spec("docling")` first, never the exception text:
    `None` is the only "absent"; any failure after that, **including a
    non-`ImportError`** (a native `.so` raising `OSError`, which used to
    escape as an `'unexpected'` poison pill) and a `find_spec` that itself
    raises, is an `ExtractorConfigurationError`. The worker calls it **only
    for PDFs** now, since nothing else reaches docling and a broken docling
    must not hold a text file. The failed import is retried per PDF, so a
    repaired install is *usually* picked up without a restart — but only
    the modules that failed leave `sys.modules`, so after repairing a
    half-*upgraded* venv the retry loads new files beside old in-memory
    ones (the mixing the 2.141 bullet warns about): restart then. Pinned in
    `tests/test_docling_import_state.py`, which fakes presence (patched
    `find_spec`) and failure (`sys.modules["docling.document_converter"]`)
    so it means the same with or without `[extraction]`; three mutations
    (restore `except ImportError: return None`, drop the PDF gate, hoist
    `find_spec` out of the `try`) each fail their own test. The same issue's
    second half was wording: any `ImportError` out of `convert()` was logged
    as "OCR engine … is not usable", so the line now says "a module docling
    needs", names the engine as the likely one, and names the `uv sync`
    repair — with `--extra mcp`, per the uv footgun under Commands, as every
    remedy string in `extractor.py` now does. **No log line was added**: a
    broken import gets the worker's per-blob `transient extractor error`
    WARNING only, not the one-shot engine WARNING, since it never reaches
    `convert()`.
- **Pinned three ways** in `tests/test_docling_input_formats.py`:
  - real docling refuses HTML and ODT labelled `.pdf`, asserting the
    *class* (neither configuration nor transient) and docling's own
    "not allowed" wording, so an unrelated parse failure cannot pass;
  - a positive control proves a real PDF still converts, so a converter
    refusing everything cannot pass the refusals;
  - a CI-runnable wiring test fakes `docling.datamodel.base_models` and
    asserts the converter gets `allowed_formats=[PDF]` (since #400 there is
    one path, and the test also asserts its `format_options`);
  - an unimportable `InputFormat` (or, since #400, `PdfFormatOption`)
    raises rather than returning `{}`.

  Mutation-proven: returning `{}` fails five tests, and the positive control
  alone survives.
- **The docling bump was deferred, by operator decision**, because the fix
  makes those advisories unreachable while the bump changes extraction
  output. The 15 alerts were dismissed as "vulnerable code not used" once
  #399 was on `main`. The bump followed as its own PR (next bullet).
- **docling `>=2.132.0`, locked at 2.141.0, with `docling-ibm-models` 4.0.3
  (the bump deferred from the second October round).** (Superseded: locked
  at 2.142.1 / ibm-models 4.0.4 since the fourth round, below.) The floor is the
  highest first-patched version across #116 and #118–#131. 2.141.0 was the
  newest release on 2026-10-21, a day old; the next docling release moves a
  bare `uv lock --upgrade`, so re-run the probe when it does.
  - **What else moved:** docling-core, docling-parse, rapidocr, OpenCV and
    torch are unchanged. The lock gains `langcodes` (docling-slim) and
    `python-oxmsg` + `olefile` (`docling-slim[standard]`), and drops
    `jsonlines`. `python-oxmsg` is an Outlook `.msg` reader, i.e. a new
    non-PDF backend, so `_pdf_only_converter_kwargs` (#399; `_converter_kwargs`
    since #400) is now the only
    thing between it and mail. The re-lock also re-scoped many dependency
    markers (`sys_platform != 'emscripten'` and the like); not investigated,
    and `--locked` passes in CI.
  - **The OCR language default is `["iso:en"]` now, and that is the part
    that changes production.** docling >= 2.132 maps an `iso:` value to each
    engine's own code (ocrmac `en-US`, rapidocr `en`) and passes a bare value
    to the engine untouched. Under the old `["en"]`, 2.141's `auto` *skipped
    ocrmac* on the Mac (`OcrLanguageNotSupportedError`, caught, logged at
    INFO) and picked rapidocr — so the deploy would have moved the Mac's
    scanned-PDF OCR from Apple Vision to rapidocr with nothing reporting it.
    The bump's first probe ran under that default and labelled its `auto`
    cells "ocrmac"; they were rapidocr. Closes #398 too: an explicit ocrmac
    accepts `iso:en`. The 2.132, 2.135 and 2.138 docling-slim wheels carry the
    same resolver, so the floor holds. Pinned against real docling
    by `tests/test_ocr_language_default.py` (skips without `[extraction]`, so
    not on CI). **A `config.toml` that sets a bare `extractor_ocr_languages`
    keeps the old behaviour**; the Mac's does not set it, the DGX's is
    unchecked.
  - **Verified by `tests/acceptance/probe_docling_ocr.py`, which is kept in
    the tree now**, because the #397 and #399 probes lived in a scratchpad
    and were gone a session later. It runs a real `DoclingExtractor` over a
    scanned invoice, a scanned table and a native table, under each engine
    named, and prints JSON to diff between a venv on `main` and one on the
    branch. It is deliberately not a `run_*.py`: those are database harnesses
    and must take the session lock (#337).
    - It records what makes two outputs attributable: package versions
      (fixture builders included), platform, which `localmail` tree ran, the
      OCR options production built per engine, and docling's own
      engine-selection log lines (`ocr_selection`) — the line that would have
      shown the ocrmac skip. Versions are read *before* the slow run.
    - **It exits 1 when any cell errored or lacks a token its fixture holds**,
      matched as whole tokens (a dropped `1` is a substring of `12.50`). Two
      venvs failing the same way used to diff clean and exit 0.
    - `tests/test_docling_ocr_probe.py` pins that the scanned fixtures have no
      text layer, that every engine runs every fixture under its own name,
      the exit status, the missing-text check and the versions block, each
      mutation-proven.
  - **Result, `main` (2.118.1) vs branch (2.141.0), on the Mac**, engines
    `auto`, `rapidocr`, `ocrmac`. `ocr_selection` is `Auto OCR model selected
    ocrmac.` on both. All three `auto` cells and both scanned `rapidocr` cells
    are byte-identical. On `main`, every explicit `ocrmac` cell fails (#398)
    and `native_table` under rapidocr loses the Qty column; the branch passes
    all nine. Still unverified on aarch64.
  - **The branch was built in its own worktree and venv, not in the
    deployment tree.** docling is imported lazily per extraction, so syncing
    a new docling into the venv the daemon runs from changes what a *running*
    daemon imports at its next scanned PDF, with no restart — and one that
    already imported docling can end up mixing old modules in memory with
    new submodules from disk.
  - **The rapidocr cap is now conservative, not required.** docling 2.132+
    reads `list_supported_langs` and tolerates rapidocr 3.10, according to
    its own source. It stays: lifting it swaps OpenCV for
    `opencv-python-headless`, which is its own probe. The OpenCV `<5` cap is
    still required: ibm-models 4.0.3's TableFormer still imports cv2, and the
    package declares `<5` only inside its opencv extras, which docling does
    not request.
  - **`_pdf_only_converter_kwargs` (`_converter_kwargs` since #400) is
    untouched**, and its tests pass against
    2.141, both the real-docling refusals and the wiring fakes.
- **`mcp>=1.30.0` (#132) and `fsspec>=2026.6.0` (#117, newly declared) are
  hygiene.**
  - #132 is unbounded session accumulation in *stateful* Streamable HTTP;
    localmail mounts with `stateless_http=True`, which the advisory exempts.
    The lock is held on 1.x deliberately (`-P 'mcp==1.30.0'`): a plain
    upgrade lands on **2.3**.
  - fsspec's template injection needs `ReferenceFileSystem`, which nothing
    here opens.
- **mcp 1.30 announced a default flip that would have locked out every
  bearer agent, and `validate_token_resource=False` is set now.** Unset, it
  behaves as `False` and warns that 3.0 makes it `True` whenever
  `resource_server_url` is set, which localmail always sets. The SDK check
  refuses any token whose `AccessToken.resource` is not the server's, and
  **neither verifier populates it** — not `LocalmailTokenVerifier`, and not
  `access.load_access` even for a resource-bound OAuth token — so `True`
  would refuse every agent, OAuth clients included. Do not set it `True` on
  an AS-only deployment. Explicit `False` is the honest value: on the AS path
  `access.load_access` enforces the RFC 8707 binding itself, NULL meaning
  unrestricted. Since #401 the opaque path goes through it too (it still mints
  no bound tokens, but honours the ones an earlier AS-on run minted). Pinned by `test_build_leaves_token_resource_checks_to_our_verifier`,
  which also asserts the warning stays out. Against `main` (mcp 1.28.1) it
  *prevents* ~90 warnings the bump would add, one per built app; it removes
  none.
- **`rustls >= 0.23.45` in `gui/src-tauri/Cargo.toml`** (#115, TLS 1.3
  handshake messages accepted across encryption levels). It is a **direct**
  dependency of the GUI, the client every `serve` connection uses, so the
  floor is declared in both its `[dependencies]` and `[dev-dependencies]`
  entries; the lock took 0.23.46.
- **`npm audit fix` moved vite 8.0.16 → 8.3.4** and its build-time toolchain.
  It is lock-only, and the launch-editor advisories are dev-server only.
  Dependabot had not raised them, `npm audit` did, so read both.

**The third October 2026 round (Dependabot #136–#167) bumped three and left
Pillow open, by operator decision.** Nothing in it is mail-reachable, measured
rather than argued.

- **Pillow 13.0.0 (29 alerts, 3 CRITICAL) is blocked by fastembed** —
  **resolved by the fourth round, below.** Every
  fastembed release up to 0.9.0, and its `main`, declares `pillow<13`; the fix
  is upstream PR qdrant/fastembed#830. "Nothing else caps it" was **wrong**:
  docling 2.141's whole stack (docling-slim, -core, -parse, -ibm-models) also
  declared `pillow<13`. It went unnoticed because a uv
  `override-dependencies = ["pillow>=13.0.0"]` replaces those requirements
  too, so it resolved cleanly. The override was **rejected**: Pillow 13 is a
  major (with API removals) under docling, torchvision and rapidocr, and the
  exposure did not justify it. When #830 ships, bump fastembed's git `rev`
  and Pillow together, then run the OCR probe on both hosts.
  - **Why waiting is safe:** a scanned PDF is mostly embedded JPEG, and
    docling-parse's default config *does* hand embedded JPEG/JP2 bytes to
    `PIL.Image.open`. So this was measured: a spy on `Image.open` around a real
    `DoclingExtractor` pass over a PDF with a `/DCTDecode` image, under `auto`
    (ocrmac) and `rapidocr`. The embedded JPEG never reached it. pdfium
    decodes it, and the one call is docling re-reading its own temp file of
    the rendered page. A docling upgrade can change that, so re-measure
    before relying on it. The script was not kept.
- **`pypdf>=6.21.1`** (#148, LOW): needs `page.images`, which `_extract_pdf`
  never calls. Verified on **300 real archive PDFs**: `LightweightExtractor`
  output is byte-identical under 6.20.1 and 6.21.2, and the 17 that raise
  raise the same type in both.
- **`certifi>=2026.10.19`** (#138, CRITICAL, newly declared): compromised
  emSign intermediates. The bump removes **one** root, `emSign ECC Root CA -
  G3` (C1, C3 and G1 remain in the bundle; compared old against new). certifi
  is the trust store for httpx and requests only: Google OAuth, model
  downloads, the cloud rewriters.
  - **IMAP is not covered, and it is the connection that carries the
    credentials.** `imap_client.open_connection` passes no `ssl_context`, so
    imapclient calls `ssl.create_default_context()`, which reads the **OS**
    store. Both hosts' stores still hold G3 on 2026-10-22: the Mac's
    `/etc/ssl/cert.pem` names it, and the DGX has
    `/etc/ssl/certs/emSign_ECC_Root_CA_-_G3.pem`. Dependabot cannot see
    that half; it closes with an OS / `ca-certificates` update, not here.
    Re-check both stores after the next OS update.
- **`vitest ^4.1.12`** (#136, #137): dev-only. The lock also moved its
  transitive `chai` 6.2.2 → 6.3.0 and `tinyrainbow` 3.1.1 → 3.2.0. `npm audit`
  is clean after it.
- **The re-lock rewrote nvidia/cuda markers again** (dropping
  `sys_platform == 'linux'`). `uv export --all-extras --all-groups` from the
  two locks differs only in certifi and pypdf, so the rewrite is equivalent.

**The fourth October 2026 round (Dependabot #139–#184) closed Pillow, by moving
fastembed to PyPI and docling to 2.142.1.** fastembed#830 merged on 2026-10-24
and shipped in fastembed 0.9.1.

- **fastembed comes from PyPI again (`>=0.9.1`).** The `[tool.uv.sources]` git
  rev existed only for EmbeddingGemma support (fastembed PR #592), which 0.9.1
  carries. A one-off probe embedded four multilingual documents and a query,
  and reranked them, under both. The full vectors' hashes and the rerank
  scores are **bit-identical** across 0.8.0 (the git rev) and 0.9.1. That is
  what matters here: the stored `halfvec`s are only comparable to new query
  vectors if the model output did not move.
- **`pillow>=13.0.0` is declared in the core dependencies** (#139–#181: 41
  alerts, 5 CRITICAL), for the `transformers` reason. The dev group's floor
  was raised to match.
- **docling had to move, because the 2.141 stack caps Pillow below 13.** The
  first docling to lift that is 2.142, which `pillow>=13.0.0` makes the
  effective floor. The lock holds **2.142.1**
  (`-P 'docling==2.142.1' -P 'docling-slim==2.142.1'`), and `pyproject.toml`
  caps `docling<2.143`:
  - **2.143.x and 2.144.0 regress the OCR probe.** `native_table` under
    rapidocr comes back with the Qty column empty (`3` and `1` missing),
    deterministically. Bisected: Pillow 12 vs 13, docling-parse 7.22 vs 7.24
    and ibm-models 4.0.3 vs 4.0.4 make no difference; docling 2.142.x passes
    and 2.143.1 fails with everything else held. The cap is what stops a
    bare `uv lock --upgrade` landing there; a `-P` pin alone does not survive
    one. Lift it only with a passing probe on both hosts.
  - **It is not a production path today.** `DoclingExtractor` only sees PDFs
    the lightweight path found no text in, and `native_table` has a text
    layer. The scanned fixtures pass on every version. It is still the probe
    failing, under the engine the DGX uses, so it decides the lock.
  - **Result on the Mac, `main` vs branch:** all nine cells (three fixtures ×
    `auto`, `rapidocr`, `ocrmac`) byte-identical, `ocr_selection` unchanged
    (`ocrmac`), exit 0.
  - **Result on the DGX (aarch64), `main` vs branch:** all six cells (`auto`,
    which selects rapidocr there, and `rapidocr`) byte-identical, exit 0;
    the embedding probe and the JPEG spy agree with the Mac. Run from a
    throwaway worktree with its own venv, so the daemon's venv never saw it.
- **The embedded-JPEG measurement was re-run, as the third round required.**
  A spy on `PIL.Image.open` around a real `DoclingExtractor` pass over a PDF
  with a bare `/DCTDecode` image (asserted, so a fixture that lost its JPEG
  fails instead of passing vacuously): **0** calls with JPEG bytes on
  2.141.0 and on 2.142.1, under `auto` and `rapidocr`, on both hosts.
  2.142.1 also stopped re-reading its own rendered PNG, the one call 2.141
  made. Not kept.
- **`filelock>=4.2.1`** (#182 HIGH, #183/#184 LOW, newly declared; locked
  4.2.4) and **`setuptools>=84.1.0`** (#179 LOW, in `[extraction]` beside
  torch, which pulls it in) are hygiene: `ReadWriteLock`/`SoftFileLock` and
  Windows-only paths respectively.
- **Dependabot #115 (rustls) is stale, not open.** It still reports
  `= 0.23.40`, while `gui/src-tauri/Cargo.lock` has held 0.23.46 since the
  second round. Dismiss it; do not chase it.

**The November 2026 round (Dependabot #186–#196, 11 HIGH) raised pypdf and
declared pyasn1.** The re-lock moved exactly those two packages.

- **`pypdf>=6.21.4`** (#186, #191–#196): page tree, dictionary cloning, page
  labels, strict-mode exceptions, encrypted files, cross-reference streams and
  the xref trailer search. Mail-reachable, the #66–#69 family. Verified the
  third round's way: `LightweightExtractor` over **300 archive PDFs** is
  byte-identical under 6.21.2 and 6.21.4 (284 extract, the same 16 raise
  `ExtractorError`), each venv in its own worktree.
- **`pyasn1>=0.6.5`** (#187–#190, newly declared): hygiene, and more so than
  argued. It arrives via google-auth → pyasn1-modules, and its only importer,
  `google/auth/crypt/_python_rsa.py`, cannot import here because `rsa` is not
  in the lock. Loading the OAuth flow modules leaves `pyasn1` out of
  `sys.modules`.

**The second November round (Dependabot #197–#200) raised two floors, both
hygiene.**

- **`oauthlib>=4.0.1`** (#197, HIGH): the device-flow bearer leak is in the
  *server* endpoints, and localmail is only an OAuth client. The re-lock moved
  oauthlib alone. The `InstalledAppFlow` consent URL is byte-identical under
  4.0.0 and 4.0.1, and the 196 OAuth tests pass.
- **`rustls >= 0.23.46`** in `gui/src-tauri/Cargo.toml` (#198–#200). The lock
  already held 0.23.46, so the floor only records it; the alerts are stale
  like #115. None is reachable anyway: the GUI enables `ring`/`std`/`tls12`
  only (no `brotli`, no post-quantum key exchange), and its code never
  Debug-formats a TLS session.
- **The four rustls alerts (#115, #198–#200) were dismissed** during the
  third November round (below) as stale (`inaccurate`), naming the lock's
  0.23.46.

**The third November round (Dependabot #201–#209, four HIGH) declared
`mail-parser>=4.6.3` and `soupsieve>=4.0.0` in `[extraction]`, both
hygiene.** The re-lock moved exactly those two (4.3.0 → 4.11.0, 2.9.1 →
4.1.3, two soupsieve majors).

- **Both arrive only through `docling-slim[standard]`**: mail-parser is its
  EML backend, soupsieve sits under beautifulsoup4 for its HTML backends
  (`uv tree --frozen --invert`). `src/` imports neither, and
  `_converter_kwargs` refuses every non-PDF format (#399), so no mail reaches
  either. Declared for the `transformers` reason: no floor, and the lock sat
  inside every range.
- **Verified**: docling's `html_backend` and `email_backend` still import, a
  bs4 `.select()` works under soupsieve 4, the 85 extraction/docling tests
  pass, and the OCR probe (`auto`, `rapidocr`, `ocrmac`, on the Mac) is
  byte-identical to `main` in all nine cells, exit 0, `ocr_selection`
  `ocrmac` on both. The DGX was not probed: neither package is on the PDF
  path, so there is nothing aarch64-specific to see.

**The December 2026 round (Dependabot #210–#247) raised three floors and one
crate; pypdf is the mail-reachable one, and it is a major.** The re-lock moved
exactly `pypdf` 6.21.4 → 7.4.2, `filelock` 4.2.4 → 4.7.0 and `sqlparse`
0.6.0 → 0.6.1. Run on the DGX, so every measurement below is aarch64.

- **`pypdf>=7.2.0`** (#246, HIGH, memory exhaustion through crafted CMap
  entries). Text extraction loads a font's CMap, so an emailed PDF reaches it.
  **Not byte-identical this time**, measured over every PDF in the DGX
  archive, 6.21.4 against 7.4.2. The set is 4,003 blobs: the 3,514 typed
  `application/pdf` and the 489 others that carry a page count (420 of them
  PDFs under another type):
  - 2,030 byte-identical, 207 raise the same error under both.
  - 1,759 differ **only in whitespace**: the non-whitespace characters are the
    same, in the same order. On a 230-PDF sample the moves are repairs:
    `word ,` → `word,`, `non -refundable` → `non-refundable`, split words
    rejoined, `SupportSoftware` → `Support Software`. The change arrives
    between 7.0.0 and 7.2.0 (on a 40-PDF sample 4 differ at 7.0.0, 39 at
    7.2.0), so no release fixes #246 without it.
  - 1 differs in characters: control bytes (`\x10`, `\x11`) now decode as
    the parentheses they stood for.
  - **6 that extracted now raise**: `The filter name /Fl is deprecated and has
    been removed in pypdf 7.0.0`. All six are one sender's invoices. They fall
    to the docling fallback (`_process_blob` step 4a), which extracts each
    (3.5–18.6 s, run for real). Without `[extraction]` they would be
    `failed_extractions` rows under `lightweight`.
  - **Stored text is not re-extracted**, so nothing already in
    `attachment_text` changes; only PDFs extracted after the deploy get the
    new spacing. The hyphen repair matters for keyword search (#475): a code
    split as `QX7 -KLM` does not match `QX7-KLM`.
  - The `fontTools is required` log line is not new (164 PDFs logged it under
    6.21.4, 42 under 7.4.2); nothing was added for it.
  - The probe was a scratch script and is not kept: it needs a real archive.
- **`filelock>=4.3.0`** (#211–#240, 30 alerts) and **`sqlparse>=0.6.1`**
  (#247, PHP output filter) are hygiene. `_split_statements` over all 37
  migrations is byte-identical under 0.6.1. The OCR probe (`auto`, which
  selects rapidocr here, and `rapidocr`) is byte-identical in all six cells.
- **`cookie` 0.18.1 → 0.18.3** in `gui/src-tauri/Cargo.lock` (#210). It
  arrives through tauri, so there is no floor to declare. The advisory needs
  private cookies in a process that forks; the GUI uses neither. **Not built
  here**: the DGX has no webkit/gtk dev libraries, so CI's cargo jobs are the
  check.
- **`uv.lock` was written by uv 0.14.0, run as `uv tool run uv@latest
  lock`.** The DGX's uv 0.11.32 rewrites the lock's `revision = 5` as `3`;
  nothing else differed, but do not let an older uv restamp it.
- **Left open, each for a reason:**
  - **#243 (transformers < 5.25.0, HIGH) is blocked by the docling cap.**
    transformers 5.25 needs `huggingface-hub>=2.4`; docling up to 2.142.1
    requires `<2`. Lifting the cap was probed in a throwaway venv: docling
    2.159.2 (with ibm-models 4.0.6, docling-parse 7.29.1, transformers 5.27.1,
    hub 2.8.0, fastembed 0.10.0) **still drops the Qty cell** of
    `native_table`, under `auto` and `rapidocr`. The scanned fixtures pass.
    The cap stays. Embeddings under that stack are bit-identical to today's.
    The advisory is in `transformers serve`, which nothing here runs.
  - **#71 (accelerate) is not fixed by a newer release.** 1.15.0 and 1.16.0
    exist and are outside the advisory's `<= 1.14.0`, but 1.16.0's
    `load_checkpoint_in_model` still joins `weight_map` entries onto the
    checkpoint folder unchecked (read in the installed source). Bumping it
    would close the alert and fix nothing, so it was tried and taken back out.
  - **#245 (Pillow <= 13.0.0)** has no fixed release. It needs `ImageMath`
    division on a crafted TIFF; `grep -rn ImageMath src/` is empty.
  - **#242 (vite, dev server)** needs `npm audit fix`; the DGX has no Node.
    (**Done in #486**, see the npm round below; the DGX has Node since.)
  - **#115 and #198–#200 (rustls) are open again** although the lock still
    holds 0.23.46 and they were dismissed in November. Stale; not chased.

**The npm round in #486 (Dependabot #242) cleared `npm audit` in `gui/`, and
one of its three bumps is a major.**

- **`npm audit fix`, lock only:** vite 8.3.4 → 8.4.6 (the network-exposed dev
  server, rated critical; dev-server only) with rolldown 1.2.14 → 1.6.0, and
  ws 8.21.0 → 8.23.4.
- **`jsdom ^31.3.0`** (was `^25`), for parse5 8.1.1. `npm audit fix` will not
  cross a major, so this one is declared. It is the vitest environment and
  never ships.
  - **jsdom 31 has its own `URL.createObjectURL`, and it refuses the Blob the
    components build.** Under vitest the `Blob` global is Node's, and jsdom's
    function accepts only its own (`Cannot read properties of undefined
    (reading '_buffer')`). `AttachmentPreviewModal.test.ts` stubbed it only
    when missing, so four tests failed; it stubs it always now.
  - **It needs Node `^22.22.2`, `^24.15.0` or `>=26`.** CI installs 22; check
    the Mac's Node before running the GUI tests there.
- **The DGX can run every GUI check since this round:** Node 22.24.0 under
  `~/.local`, and the webkit/gtk development libraries. `npm run check`,
  `npm test`, `cargo test --locked` and `cargo clippy --all-targets` all run
  there.

**Acceptance eval harness**: `tests/acceptance/run_recall_eval.py` seeds the
synthetic multilingual corpus, runs the embed worker, and reports recall@K +
MRR@K per language. Phase-1 gates: recall@20 >= 80% and MRR@20 >= 0.5 for
de/en/es/ja. Norwegian is reported but not gated. Requires the fastembed model
`google/embeddinggemma-300m` to be in the local fastembed cache (downloaded
on first invocation, ~250 MB).

**RRF sweep harness**: `tests/acceptance/run_rrf_k_sweep.py` (added for #35)
seeds the chosen corpus + drains the workers exactly once, then re-runs the
query suite for each candidate `rrf_k` against the same chunk pool — only
fusion varies between sweeps. Use `--corpus {multilingual,attachment}`,
`--rrf-ks`, `--candidates-per-arm`. The #35 measurement showed that both
synthetic corpora are insensitive to `rrf_k` across [1, 1000] — fusion is
dominated by a single arm — so the default `rrf_k=60` is fine until
production data or an adversarial corpus exposes the bias hypothesised in
#35.

**Chunk-insert benchmark (#5, closed not-fixed)**:
`tests/acceptance/run_chunk_insert_bench.py` seeds N multi-chunk messages and
times the chunking loop's per-chunk `cur.execute` (production) against a batched
`cur.executemany` candidate, both inside the same per-message SAVEPOINT. #5
hypothesised that row-by-row chunk INSERTs were a backfill bottleneck. The
measurement (localhost Postgres, 1500 msgs × ~12 chunks) showed the loop is
**tokenization-bound** — ~880 chunks/s regardless of INSERT strategy, because
`chunk_message` spends its time in tiktoken `encode`, not INSERT round-trips. On
localhost `executemany` is ~4% *slower* (per-call batching overhead with no
round-trip latency to amortise). localmail is **single-host**, so Postgres is
always local — the remote-DB scenario where `executemany` would win never
applies. The production loop **stays row-by-row**; #5 is closed on this evidence.
Per-message poison isolation at the INSERT layer is pinned by
`test_embed_worker.py::test_insert_failure_isolates_poison_message_per_savepoint`
(NUL-byte chunk text → INSERT rejected → only that message rolls back).
