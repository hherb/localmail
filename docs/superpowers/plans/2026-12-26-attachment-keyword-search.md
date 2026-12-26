# Keyword search over attachment text (#475) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A word, code or phrase that occurs only in an attachment's extracted text finds its message by keyword, on both sorts, and `-word` excludes on it.

**Architecture:** `attachment_chunks` gains a generated `fts` tsvector with a GIN index (migration `0040`). One pure module composes "which documents match" from per-chunk matches at query time, and every consumer (the date walk, the message-level exclusion, arm 1, a new arm 5, the date walk's snippet lookup) composes that module, so they cannot disagree about what a match is.

**Tech Stack:** Python 3.12+, psycopg 3 with raw SQL, PostgreSQL 18 `tsvector` / `websearch_to_tsquery('simple', …)`, pytest against `localmail_test`.

**Spec:** `docs/superpowers/specs/2026-12-26-attachment-keyword-search-design.md`

## Global Constraints

- A keyword query matches an attachment **per document**, with **no size cap**: chunks are the stored unit, combined per document at query time (rulings 1 and 4).
- Words split between the body and an attachment, or between two attachments, do **not** match (ruling 4).
- An attachment-only match gets **two lexical votes** in the ranked fusion: arm 1 and arm 5 (ruling 2).
- `extractor_max_extracted_chars` defaults to **no limit**; the setting stays (ruling 3).
- A date-sorted hit that matched **only** through an attachment's text carries a snippet from its best matching chunk (ruling 5). Every other date-sorted hit keeps `snippet == ""`.
- The attachment predicate on the date walk is `m.id = ANY(ARRAY(SELECT …))`, never `EXISTS` or `IN` (the spec's measurement: only that form is fast for both rare and common words).
- Free-text terms go through `websearch_to_tsquery('simple', %s)`, one term per call; `--smart` expansion terms through `plainto_tsquery('simple', %s)`.
- Message filters (the ACL included) and exclusions apply to `m` in every consumer through `arms._message_where`.
- Migration is `0040_attachment_chunks_fts.sql`; never edit an applied migration.
- `api_minor` becomes **7**.
- No magic numbers: tunables live in `SearchConfig`; SQL constants are named.
- New modules stay under 500 lines; pure rules have no IO.
- Work in the worktree `~/src/localmail-wt/attachment-fts` with its own venv. Never sync, switch or write in `~/src/localmail` (the DGX deployment tree), and never write to the `localmail` database.
- Test runs: `unset VIRTUAL_ENV && ~/.local/bin/uv run pytest -q <paths>`; one pytest session at a time per test database.

## Review Focus

1. **A query with no usable positive term** (`-acme`, `²`, `...`, `"`): the attachment predicate must be absent, not "every document"; no statement may raise. Pinned in Tasks 1 and 3.
2. **A malformed `messages.attachments` column or entry on a date-walk page** (a non-array, a non-object entry, a `sha256` that is not 64 hex characters): the snippet lookup must skip it, never raise on `decode(…, 'hex')`. Pinned in Task 6.
3. **A shared document under a narrow ACL**: a document carried by a granted message and by an ungranted one must surface only the granted message, on the walk, in arm 1, in arm 5, and in the snippet lookup. Pinned in Tasks 4, 5 and 6.
4. **A `--smart` synonym carrying syntax** (`e-mail`, `x or y`, `-foo`, a quote): read as plain words by the per-document match, as arms 1 and 2 read it. Pinned in Task 3.
5. **Chunks with no embedding yet, and documents whose chunks the migration deleted**: a chunk is keyword-searchable the moment it is inserted (the lexical paths never read `embedding_v1`), and `search-status` counts extracted text that has no chunks. Pinned in Tasks 2 and 5.

---

### Task 1: `term_groups` — the free text as Postgres groups it

**Files:**
- Modify: `src/localmail/search/query.py`
- Test: `tests/test_query_term_groups.py` (new)

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class TermGroup:
      required: tuple[str, ...]   # tokens as typed, leading dashes removed, quotes kept
      excluded: tuple[str, ...]

  def term_groups(free_text: str) -> list[TermGroup]
  ```
  Groups are the OR-ed alternatives of `websearch_to_tsquery`; a group with neither list is not returned.

- [ ] **Step 1: Write the failing tests** (`tests/test_query_term_groups.py`, no database)

```python
G = TermGroup
@pytest.mark.parametrize("text, expected", [
    ("a b", [G(("a", "b"), ())]),
    ("a b OR c -d", [G(("a", "b"), ()), G(("c",), ("d",))]),
    ('"tax invoice" gst', [G(('"tax invoice"', "gst"), ())]),
    ('a -"b c" d', [G(("a", "d"), ('"b c"',))]),
    ("or a", [G(("or", "a"), ())]),            # a leading `or` is a word
    ("a or", [G(("a", "or"), ())]),            # so is a trailing one
    ("a or or b", [G(("a",), ()), G(("or", "b"), ())]),
    ("a OR b OR c", [G(("a",), ()), G(("b",), ()), G(("c",), ())]),
    ("... or a", [G(("a",), ())]),             # no-word token still ends the operand
    ("a or ... b", [G(("a",), ()), G(("b",), ())]),
    ("--a", [G(("a",), ())]),                  # double negation requires
    ("---a", [G((), ("a",))]),
    ("-acme", [G((), ("acme",))]),
    ("QX7-KLM", [G(("QX7-KLM",), ())]),
    ('"a or b"', [G(('"a or b"',), ())]),      # quoted `or` is a word
    ("", []), ("...", []), ('"', []),
])
def test_term_groups(text, expected): assert term_groups(text) == expected
```

- [ ] **Step 2: Run** `uv run pytest -q tests/test_query_term_groups.py` — expect `ImportError` on `term_groups`.

- [ ] **Step 3: Implement** in `query.py`, over `_tokenize`. State machine, as Postgres reads it (checked on 18.4): an `or` token (`_is_or(raw)`) is the operator iff an operand token precedes it since the last operator **and** it is not the last token; otherwise it is a word. Every other token is an operand, even one with no letter or digit (which then contributes no term). Leading dashes: an odd count excludes, an even count requires; the term is the raw token with them removed. A term whose stripped text has no `str.isalnum()` character is dropped.

- [ ] **Step 4: Run the tests** — expect all pass; also `uv run pytest -q tests/test_query_parser.py`.

- [ ] **Step 5: Commit** `search: term_groups reads the free text as Postgres groups it (#475)`

### Task 2: Migration `0040`, the chunk limit, and `search-status`

**Files:**
- Create: `migrations/0040_attachment_chunks_fts.sql`
- Modify: `src/localmail/config.py` (`extractor_max_extracted_chars`), `src/localmail/search/chunking.py`, `src/localmail/search/embed_worker.py`, `src/localmail/cli.py` (`search-status`), `src/localmail/upgrade_estimate.py`, `config.example.toml` (if it names the setting), `docs/operations/upgrade-runbook.md`
- Test: `tests/test_attachment_chunks_fts_migration.py` (new), `tests/test_chunking.py` or the existing attachment-chunking test file, `tests/test_upgrade_estimate.py`, the existing `search-status` CLI test file

**Interfaces:**
- Produces:
  - column `attachment_chunks.fts tsvector GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED`, index `attachment_chunks_fts_idx` (GIN);
  - `SearchConfig.extractor_max_extracted_chars: int | None = Field(default=None, ge=1)` (`None` = no limit);
  - `embed_worker.UNCHUNKED_TEXT_FROM_SQL: str` — the `FROM attachment_text t LEFT JOIN attachment_chunks c USING (sha256) WHERE t.extracted_text <> '' AND c.sha256 IS NULL` fragment, read by the lazy chunker's claim and by `search-status`;
  - `search-status` key `attachment_texts_unchunked`, printed after `attachment_chunks_embedded`;
  - `upgrade_estimate.estimate_0040`, registered in `ESTIMATORS["0040"]`.

- [ ] **Step 1: Write the failing tests**
  - Migration (DB): after `db_conn` (migrations applied), `information_schema.columns` shows `attachment_chunks.fts` with `is_generated = 'ALWAYS'`; `pg_indexes` has `attachment_chunks_fts_idx` using `gin`; inserting a chunk with text `Invoice QX7-KLM` makes `fts @@ websearch_to_tsquery('simple','qx7-klm')` true with no `embedding_v1`.
  - Migration text: the file's `DELETE` names `right(text, 11) = '[truncated]'` and precedes the `ALTER TABLE` (assert on statement order from `db._split_statements`), and `len("[truncated]") == 11` is asserted against the chunker's marker constant.
  - Re-chunk: seed a document whose last chunk ends in `[truncated]` plus an untouched one, execute the migration's `DELETE` statement, assert only the first lost its chunks and that `run_embed_worker_once` rebuilds them.
  - Chunker: with `SearchConfig()` a 1,200,000-character text chunks to its end (last chunk does not end in `[truncated]`, and the chunks' text covers the final sentence); with `extractor_max_extracted_chars=1000` the last chunk ends in `[truncated]`; `extractor_max_extracted_chars=0` is a pydantic `ValidationError`.
  - `search-status`: one extracted text with no chunks reports `attachment_texts_unchunked 1`, and `0` after `run_embed_worker_once`; a `''` sentinel row is not counted.
  - Estimator: pending → `projected_bytes` has `attachment_chunks_fts_idx`; applied → `current_bytes` has it.

- [ ] **Step 2: Run them** — expect failures (no column, no key, cut still applied).

- [ ] **Step 3: Write the migration**

```sql
-- Documents cut at the old 1,000,000-character chunking limit are re-chunked
-- whole: the embed worker's lazy chunker claims extracted text with no chunks.
DELETE FROM attachment_chunks
 WHERE sha256 IN (SELECT sha256 FROM attachment_chunks
                   WHERE right(text, 11) = '[truncated]');
ALTER TABLE attachment_chunks
    ADD COLUMN IF NOT EXISTS fts tsvector
    GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED;
CREATE INDEX IF NOT EXISTS attachment_chunks_fts_idx
    ON attachment_chunks USING GIN (fts);
```

- [ ] **Step 4: Implement the rest.** `chunking.py`: name the marker `TRUNCATION_MARKER = "[truncated]"` and cut only when the setting is not `None`. `embed_worker.py`: compose the claim from `UNCHUNKED_TEXT_FROM_SQL`. `cli.py`: `SELECT count(*) {UNCHUNKED_TEXT_FROM_SQL}`. `estimate_0040`: mirror `estimate_0006`'s pending/applied split over `pg_total_relation_size('attachment_chunks')`; add the runbook section (stop the daemon first: the rewrite takes `ACCESS EXCLUSIVE` on `attachment_chunks` and rebuilds its HNSW index).

- [ ] **Step 5: Run** the new tests plus `tests/test_embed_worker.py tests/test_search_schema.py tests/test_upgrade_estimate.py` — all pass.

- [ ] **Step 6: Commit** `migrations: 0040 full-text index on attachment chunks; chunk whole documents (#475)`

### Task 3: `attachment_text_match` — one rule for "which documents match"

**Files:**
- Create: `src/localmail/search/attachment_text_match.py`
- Modify: `src/localmail/search/arms.py` (arm 4 composes `carries_document_sql`; no behaviour change)
- Test: `tests/test_attachment_text_match.py` (new; pure tests plus a DB differential)

**Interfaces:**
- Consumes: `query.term_groups`, `ParsedQuery.free_text`, `.expansion_terms`, `.excluded_text`.
- Produces (all pure; every function returning SQL returns `(sql, params)`):
  ```python
  Sql = tuple[str, list[Any]]

  def carries_document_sql(message_alias: str, sha256_expr: str) -> str
      # "<alias>.attachments @> jsonb_build_array(jsonb_build_object('sha256', encode(<expr>, 'hex')))"

  def matching_documents_sql(parsed: ParsedQuery) -> Sql | None
      # SELECT c.sha256 FROM attachment_chunks c WHERE … GROUP BY c.sha256 HAVING …
      # None when no group has a required term.

  def ranked_documents_sql(parsed: ParsedQuery, *, weight: float,
                           among: Sequence[bytes] | None) -> Sql | None
      # the same rows plus `score` (best chunk's ts_rank_cd against the OR of
      # all required terms, every label weighted `weight`) and `chunk_id` (that
      # chunk; ties to the lowest id). A list for `among` restricts the match
      # to those documents (`AND c.sha256 = ANY(%s)`); `None` means every
      # document, and has to be written (keyword-only, no default).

  def message_match_sql(parsed: ParsedQuery) -> Sql | None
      # "m.id = ANY(ARRAY(SELECT m2.id FROM (<matching_documents_sql>) d
      #   JOIN messages m2 ON <carries_document_sql('m2','d.sha256')>))"

  def message_exclusion_sql(parsed: ParsedQuery) -> Sql | None
      # "m.id <> ALL(ARRAY(SELECT m2.id FROM (SELECT DISTINCT c.sha256 FROM
      #   attachment_chunks c WHERE c.fts @@ !!websearch_to_tsquery('simple', %s)) d
      #   JOIN messages m2 ON …))"; None when parsed.excluded_text is empty.
  ```
- Per-group `HAVING`: for required term `t`, `(numnode(q(t)) = 0 OR bool_or(c.fts @@ q(t)))`; for excluded term `x`, `NOT bool_or(c.fts @@ q(x))`; groups joined with `OR`. The `WHERE` prefilter is `c.fts @@ (q(…) || …)` over every term of every kept group. Each expansion term is one more single-term group using `plainto_tsquery`.

- [ ] **Step 1: Write the failing tests**
  - Pure: `matching_documents_sql(parse_query(q))` is `None` for `-acme`, `""`, `"..."` and `'"'`; `message_exclusion_sql(parse_query("a"))` is `None`; the number of `%s` in every returned SQL equals `len(params)`; an expansion term's placeholder is `plainto_tsquery`.
  - A term with no lexeme (DB): `²` and `a ²` do not raise; the first matches nothing, the second matches what `a` matches (Review Focus 1).
  - **DB differential** (the spec's pin): for a table of single-chunk documents and queries, the set of documents returned by `matching_documents_sql` equals the set where `to_tsvector('simple', text) @@ websearch_to_tsquery('simple', query)`. Queries: `a b`, `a OR b`, `a b OR c -d`, `"tax invoice" gst`, `a -"b c"`, `--a`, `QX7-KLM`, `e-ticket`, `a ... b`, `a or or b`, `or a`. Documents cover each term alone, pairs, the phrase in and out of order, and the hyphenated code. (Queries an empty document satisfies are excluded from the equality and asserted separately: `a OR -b` returns exactly the documents holding `a`.)
  - **Per document, not per chunk** (DB): a document with `alpha` in chunk 0 and `omega` in chunk 3 matches `alpha omega`; two documents holding one word each do not; `alpha -omega` does not match the first.
  - **Expansion terms** (Review Focus 4): `ParsedQuery(free_text="zzz", expansion_terms=["e-mail", "x or y", "-foo"])` matches a document holding `e mail`, one holding `x or y` in that order of plain words, and one holding `foo`; it does not raise.
  - `ranked_documents_sql(..., among=[sha, …])` returns only those documents, each with the chunk holding the term as `chunk_id`.
  - Arm 4's SQL text still contains `carries_document_sql("m", "rc.chunk_sha256")` and `tests/test_arms.py` passes unchanged.

- [ ] **Step 2: Run** `uv run pytest -q tests/test_attachment_text_match.py` — expect `ModuleNotFoundError`.

- [ ] **Step 3: Implement** the module (module docstring in the shape of `attachment_names.py`: why chunks are the unit, why the `= ANY(ARRAY(…))` form, the two known imprecisions — a group with no required term is skipped, and `or"b"` glued to a quote is read as a word here and an operator by Postgres).

- [ ] **Step 4: Run** the new file and `tests/test_arms.py` — pass.

- [ ] **Step 5: Commit** `search: attachment_text_match, the one rule for which documents match (#475)`

### Task 4: The date walk and the message-level exclusion read attachment text

**Files:**
- Modify: `src/localmail/search/arms.py` (`_message_where`), `src/localmail/search/searcher.py` (`_date_keyset_search` match clause)
- Test: `tests/test_attachment_keyword_search.py` (new: the shared seeded archive and the walk's tests), `tests/test_attachment_keyword_plan.py` (new: plan pins)

**Interfaces:**
- Consumes: `message_match_sql`, `message_exclusion_sql`.
- Produces: the walk's text match is `(m.fts_v2 @@ q OR <names> OR <message_match_sql>)`; `_message_where` appends `AND <message_exclusion_sql>` when there is an excluded term. A shared test helper module `tests/_attachment_text_corpus.py` with `seed_issue_archive(conn) -> Corpus` (accounts, messages, blobs, `attachment_text`, chunks; ids by name) reused by Tasks 5 and 6.

- [ ] **Step 1: Write the failing tests** (through `run_search`, `sort="date"`)
  - The issue: `blackbutt` returns exactly the one message whose PDF holds it.
  - Split words: a document with the two words in different chunks is found; the same two words in two different attachments of one message are not; one word in the body and one in the attachment is not (ruling 4).
  - Shared blob: one document carried by three messages in two accounts returns all three for an unscoped caller and only the granted account's for a scoped one (Review Focus 3).
  - Exclusion: `invoice -blackbutt` drops the message whose attachment holds `blackbutt` though its body matches `invoice`; `-blackbutt` alone (the pure-negation walk) drops it too.
  - No positive term: `-zzz` and `...` return what they return on `main` (no attachment predicate; Review Focus 1).
  - A chunk with `embedding_v1 IS NULL` is found (Review Focus 5).
  - Paging: three matching messages with `limit=1` are each served once across three pages.
  - **Plan pins**: `EXPLAIN (FORMAT JSON)` of the walk's statement with the predicate shows the attachment subquery under an `InitPlan` and no `SubPlan` whose subtree scans `attachment_chunks`; the same statement written with `EXISTS (…)` is the negative control (it shows the `SubPlan`). The exclusion statement likewise.

- [ ] **Step 2: Run** — the issue test fails with `[]`.

- [ ] **Step 3: Implement.** Parameter order follows SQL text order; keep the names half's guard. Update `_message_where`'s and `_date_keyset_search`'s docstrings (the sentence saying attachment text does not exclude is now false).

- [ ] **Step 4: Run** the two new files plus `tests/test_attachment_names.py tests/test_searcher_sort_order_walk.py tests/test_searcher_sort_order_plan.py tests/test_arms.py` — pass.

- [ ] **Step 5: Commit** `search: the date walk and -word read attachment text (#475)`

### Task 5: The two lexical votes — arm 1's attachment half and arm 5

**Files:**
- Create: `src/localmail/search/arm_attachment_text.py` (arm 5 and arm 1's attachment-half SQL)
- Modify: `src/localmail/search/arms.py` (`arm_bm25_messages`), `src/localmail/search/searcher.py` (`_retrieve_pool`, `rrf_fuse`/`_cut_pool` docstrings)
- Test: `tests/test_attachment_keyword_search.py`, `tests/test_arm_attachment_text.py` (new), `tests/test_attachment_keyword_plan.py`

**Interfaces:**
- Consumes: `ranked_documents_sql`, `carries_document_sql`, `_message_where`, `build_lexical_tsquery`, `cfg.arm4_fanout_cap`.
- Produces:
  ```python
  def arm_bm25_attachment_chunks(conn, parsed: ParsedQuery, cfg: SearchConfig,
                                 limit: int) -> list[ArmHit]
  ```
  One hit per message (its best chunk), `chunk_table="attachment_chunks"`, for chunks that match the **whole** query (`build_lexical_tsquery`), filters applied before the limit, at most `cfg.arm4_fanout_cap` carriers per document (newest first). `[]` for blank free text.
  `arm_bm25_messages` returns, in addition to today's rows, messages carrying a per-document match. Score = body-and-names score + the best matching document's `score` (weight = the body's normalised boost); both halves unlimited, summed per message, then `ORDER BY score DESC LIMIT`. A message with no body-or-names match is returned with `chunk_id=<best chunk>` and `chunk_table="attachment_chunks"`; otherwise `chunk_id=None`, `chunk_table="message"`.
  `_retrieve_pool` fuses `[a1, a2, a3, a4, a5]`.

- [ ] **Step 1: Write the failing tests**
  - The issue: `QX7-KLM` under the default sort ranks its message first, and the hit's `matched_arms == ["attachment_chunks"]` with a snippet holding the code.
  - Two votes: for a code found only in one attachment, `arm_bm25_messages` and `arm_bm25_attachment_chunks` both return that message; for two words in different chunks of one document, arm 1 returns it and arm 5 does not.
  - Arm 1 keeps ranking a body match as before: `tests/test_arms.py` and `test_attachment_names.py` unchanged; a message matching in body **and** attachment scores higher than the same body alone and reports `chunk_table="message"`.
  - Arm 5: one hit per message for a document with five matching chunks; a document carried by `arm4_fanout_cap + 2` messages yields `arm4_fanout_cap` hits, the newest; under an ACL naming one account only that account's messages come back **even when** `limit=1` and the best-ranked chunk belongs to another account's document (filters before the limit; Review Focus 3).
  - Exclusion on every arm: with `code -secret`, a message whose attachment holds `secret` is in none of the five arms' output.
  - `rrf_fuse` with five arms: a message present in arms 1 and 5 at rank 1 outscores one present in a single arm at rank 1.
  - Plan pin: arm 5's statement uses `attachment_chunks_fts_idx` (Bitmap Index Scan) at fixture scale with `enable_seqscan = off`.

- [ ] **Step 2: Run** — the ranking test fails (the message is not first / arm 5 undefined).

- [ ] **Step 3: Implement.** Arm 5's shape: matched chunks with `ts_rank_cd`, their distinct documents joined to carriers through `carries_document_sql` under `_message_where` with `ROW_NUMBER() OVER (PARTITION BY sha256 ORDER BY m.date_sent DESC NULLS LAST)`, then `DISTINCT ON (message_id)` best chunk, `ORDER BY score DESC LIMIT`.

- [ ] **Step 4: Run** the three files plus `tests/test_rrf.py tests/test_searcher.py tests/test_search_public_api.py tests/test_searcher_guards_precede_io.py` — pass.

- [ ] **Step 5: Commit** `search: two lexical votes for attachment text, arm 1 and arm 5 (#475)`

### Task 6: A date-sorted attachment-only hit says why it matched

**Files:**
- Create: `src/localmail/search/attachment_hits.py`
- Modify: `src/localmail/search/searcher.py` (`_date_keyset_search` takes `snippet_width`, keyword-only, no default; `search` passes it; docstrings), `src/localmail/serve/routes/version.py` (`API_MINOR = 7` and its comment)
- Test: `tests/test_attachment_walk_snippet.py` (new), the version route test

**Interfaces:**
- Consumes: `ranked_documents_sql(..., among=<the page's hashes>)`, `build_lexical_tsquery`, `names_match_sql`, `make_snippet`.
- Produces:
  ```python
  @dataclass(frozen=True)
  class AttachmentMatch:
      chunk_id: int
      text: str
      filename: str | None

  def fetch_attachment_only_matches(
      conn: psycopg.Connection, parsed: ParsedQuery, message_ids: list[int],
  ) -> dict[int, AttachmentMatch]
  ```
  Keyed by the messages of `message_ids` that match **only** through an attachment (not `fts_v2`, not the names); the value is the best chunk of the best matching document that message carries, and the name the message gives it. Applies no ACL (a page of already-scoped hits, as `message_attachments`). `{}` without a query for no ids or no matchable group.
  The walk sets, for such a hit: `snippet=make_snippet(text, terms, snippet_width)`, `snippet_source="attachment"`, `attachment_filename`, `matched_chunk_id`, `matched_chunk_table="attachment_chunks"`. The lookup runs only on a text walk with a non-empty page.

- [ ] **Step 1: Write the failing tests**
  - `blackbutt` with `sort="date"`: the hit's `snippet_html` contains `blackbutt`, `matched_arms == ["attachment_chunks"]`, and with `fields=["attachment_filename", "snippet"]` the file name is the message's own name for that blob.
  - A message matching in its body **and** its attachment keeps `snippet == ""` and `matched_arms == ["message"]`; so does a body-only hit on the same page.
  - `snippet_chars=20` bounds that snippet to 22 characters; the default uses `snippet_width_chars`.
  - A shared blob under two names: each message reports its own name.
  - Malformed columns on the page (Review Focus 2): a message whose `attachments` is `{"a": 1}`, one with an entry `"x"`, and one with `{"sha256": "zz"}` do not fail the page, and the well-formed hit beside them still gets its snippet.
  - Signature pin: `_date_keyset_search`'s `snippet_width` is keyword-only with no default.
  - The blank-query walk issues no lookup (spy on `fetch_attachment_only_matches`).
  - `/v1/version` reports `api_minor == 7`.

- [ ] **Step 2: Run** — the snippet assertion fails with `""`.

- [ ] **Step 3: Implement** `attachment_hits.py` (one statement: the page's entries through `jsonb_array_elements … WITH ORDINALITY` guarded by `jsonb_typeof` and a 64-hex test, restricted to messages where `NOT (fts_v2 @@ q OR names)`; `ranked_documents_sql` over their hashes; `DISTINCT ON (message)` best document, ties to the lowest entry index), then wire it into the walk.

- [ ] **Step 4: Run** the new file plus `tests/test_serve_search_route.py tests/test_api_search.py tests/test_search_snippet*.py tests/test_serve_version*.py` — pass.

- [ ] **Step 5: Commit** `search: a date-sorted attachment-only hit carries its snippet; api_minor 7 (#475)`

### Task 7: Eval, measurement, documentation, PR

**Files:**
- Modify: `tests/acceptance/run_attachment_eval.py`, `tests/fixtures/attachment_queries.json`, `tests/_attachment_corpus.py` (exact-code queries: a code that occurs only in an attachment must rank first)
- Modify: `README.md`, `CLAUDE.md`, `docs/mcp-usage.md`, `src/localmail/mcp/server.py` (the `search` tool's description, pinned against the published schema), the user manual's search page, the spec (measurements, status)

- [ ] **Step 1: Extend the eval** with exact-code queries and a gate (rank 1); run it: `uv run python tests/acceptance/run_attachment_eval.py` exits 0. (It takes the session lock; no pytest may be running.)
- [ ] **Step 2: Measure on a scratch copy of the DGX archive** (a new database in the `localmail-pg` cluster, filled by `COPY` from `localmail` with `raw_bytes` blanked; dropped afterwards). Record in the spec: migration time; the walk for a rare, two common and an absent word; arm 1 and arm 5 for the same words and for `the`; `-qantas` on the walk and on the rank path; the snippet lookup for a 50-hit page. Budget from the spec: arm 1 and arm 5 within 2x of its "reduce time" column. If a shape misses the budget, change the shape before merging and re-run its tests.
- [ ] **Step 3: Documentation.** README (search section, `api_minor` table row 7, `search-status` key, config default, the "no snippet on the date walk" sentence), CLAUDE.md (#475 entry: the rule module, the five arms, the measured forms, the costs), `docs/mcp-usage.md`, the MCP `search` description, the manual.
- [ ] **Step 4: Full verification.** `uptime; pgrep -fl pytest`; `uv run pytest -q` (expect all pass, the two macOS-only skips); `uvx mypy --python-executable .venv/bin/python src/localmail` (expect only the known `imap_client.py:40` error).
- [ ] **Step 5: Commit, push, open the PR** against `main` with the measurements in the description.
