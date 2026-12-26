# Keyword search over attachment text (#475)

**Status:** approved by the operator on 2026-12-26 (session 105), with five
rulings (below). The implementation plan is
`docs/superpowers/plans/2026-12-26-attachment-keyword-search.md`.

## Problem

The extracted text of an attachment can be found by meaning but not by
keyword. `attachment_chunks` has `text` and `embedding_v1` and no `tsvector`,
and `search/arms.py` has no lexical arm over it. So:

- `sort=date` (the exact-match ordering) finds no message by a word that
  occurs only in its PDF;
- under the default ranked sort an exact code from a PDF reaches its message
  only through the embedding, and the message ranked third in the issue's
  test;
- `-word` does not exclude a message whose attachment holds the word
  (`arms._message_where` says so in its docstring).

The identifier a person searches for (an invoice number, a booking code, a
serial number) is often in the attached document and nowhere else.

## Rulings (operator, 2026-12-26)

1. **A keyword query matches an attachment per document, not per chunk**, with
   **no size cap**; combine per-chunk results at query time ("map-reduce")
   if that is what it takes. A backfill is needed.
2. **A match that exists only in attachment text gets two lexical votes in
   the ranked fusion**, the same as a body match.
3. **The chunker's 1,000,000 character cut goes by default; the setting
   stays.** Documents already cut are re-chunked through the migration
   (section 4). This also means such a document is embedded whole.
4. **Per document stays.** Words split between the body and an attachment,
   or between two attachments of one mail, do not match.
5. **A date-sorted hit found only by an attachment's text carries a
   snippet** from its matching chunk (section 3a). This was "out of scope"
   in the draft.

## What was measured

On a scratch copy of the DGX archive (40,210 messages, 7,679 with
attachments; 32,620 attachment chunks over 4,333 documents, 56 MB of text;
Postgres 18, warm, `jit` off). The scratch database was dropped afterwards.
**Not measured on the Mac**, which holds about three times as much.

**Migration cost.** `ALTER TABLE … ADD COLUMN fts tsvector GENERATED ALWAYS
AS (to_tsvector('simple', text)) STORED` takes 6.5 s with the HNSW index
present (the rewrite rebuilds every index; the HNSW build alone is 2.4 s),
and the GIN index 1.2 s more. The index is 38 MB. The largest chunk tsvector
is 4.4 KB (chunks are at most 513 tokens), so the 1 MiB tsvector limit
cannot be reached.

**How the date-ordered search can read attachment text.** One page of 51,
newest first, for a rare word (`trimaran`, 8 documents), two common ones
(`invoice`, 1,500 documents; `qantas`, 538) and an absent one:

| Form of the attachment predicate | rare | `invoice` | `qantas` | absent |
|---|---|---|---|---|
| today (body and file names only) | 0.03 ms | 7.9 ms | 4.6 ms | 0.01 ms |
| `OR EXISTS (… chunk matches AND m.attachments @> …)` | 562 ms | 1,517 ms | > 8 s | 326 ms |
| `OR m.id IN (SELECT … chunks JOIN messages …)` | 288 ms | 27.8 s | 105 s | 289 ms |
| **`OR m.id = ANY(ARRAY(SELECT … documents, then messages))`** | **0.2 ms** | **33 ms** | **16 ms** | **0.04 ms** |
| the same through a `message_id, sha256` link table, as `IN` | 288 ms | 9 ms | 9 ms | 285 ms |
| a per-message tsvector side table, as `EXISTS` or `IN` | 289 ms | 16 ms | 5 ms | 288 ms |

Only the `= ANY(ARRAY(…))` form is fast at both ends. The array is computed
once, before the walk, so the planner can still pick a bitmap scan for a
rare word and the date index for a common one. Every other form makes the
attachment test a per-row filter, which walks the whole archive for a rare
or absent word (288 ms here, about three times that on the Mac). The storage
behind the predicate matters much less than its form.

**Per document against per chunk.** Documents matched by a two-word query:

| Query | per document | per chunk | reduce time | date page |
|---|---|---|---|---|
| `trimaran kendrick` | 6 | 6 | 0.1 ms | 0.4 ms |
| `qantas invoice` | 447 | 277 | 66 ms | 74 ms |
| `invoice total` | 1,236 | 1,204 | 64 ms | 83 ms |
| `the invoice` | 1,006 | 988 | 110 ms | 132 ms |
| `"tax invoice" gst` | 1,016 | 956 | 13 ms | 29 ms |

**A ranked arm over chunks** (top 150 chunks, fanned out to messages as the
vector attachment arm does): 0.2 ms rare, 6 ms `invoice`, 13 ms `qantas`,
91 ms for `the` (25,580 chunks to rank). Joining through a link table
instead of `m.attachments @>` changed none of these by more than 2 ms.

**Without a stored column** (an expression index, ranking on
`to_tsvector('simple', text)` computed per row): about 31 µs per chunk
ranked, so 0.8 s for `the`.

**`-word` exclusion**, reading attachment text: 54 ms for `-qantas` over the
whole archive (0.16 ms today), 88 ms for `qantas -invoice` (2.6 ms today).

**Chunking today cuts a document at 1,000,000 characters**
(`search.extractor_max_extracted_chars`). Three DGX documents are over it;
the longest extraction is 1.73 M characters.

## Approaches

1. **Per chunk only.** The generated column, one lexical arm, and the date
   walk asking "does any chunk match". Simplest. Required words must share a
   chunk, which loses 170 of 447 documents on `qantas invoice`. Ruled out by
   ruling 1.
2. **A second tsvector over each whole document.** Matches per document, but
   one tsvector cannot exceed 1 MiB, so it needs a cut. Ruled out by "no
   size cap".
3. **A per-message tsvector side table.** Words may sit in different
   attachments of one mail. Has the same 1 MiB limit, needs upkeep from two
   directions (a new mail carrying a known document; a document extracted
   after its mail), and gains nothing on speed. Not chosen.
4. **Chunks as the stored unit, combined per document at query time.**
   **Chosen.** One generated column and one GIN index. The query asks which
   chunks hold each required term, then keeps the documents where every
   required term was found in some chunk. No stored value can outgrow a
   limit, so there is no cap to choose, and there is nothing to keep in
   step.

## Design

### 1. Schema: migration `0040`

```sql
ALTER TABLE attachment_chunks
    ADD COLUMN IF NOT EXISTS fts tsvector
    GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED;
CREATE INDEX IF NOT EXISTS attachment_chunks_fts_idx
    ON attachment_chunks USING GIN (fts);
```

The same shape as `message_chunks.fts` (migration `0006`). A generated
column means the extract and embed workers change nothing: every chunk they
insert is indexed by the database.

**The migration is the backfill for existing chunks**, and it cannot be
pending: when `init-db` returns, every chunk has its tsvector. It takes an
`ACCESS EXCLUSIVE` lock on `attachment_chunks` for the rewrite, so stop the
daemon first, as for any migration. Add it to `estimate-upgrade`.

A stored column is used, not an expression index, because ranking would
otherwise recompute the tsvector for every matching chunk.

### 2. One rule for "which documents match": `search/attachment_text_match.py`

A new pure module (no IO), in the shape of `attachment_names.py`. It owns:

- **The query as groups of terms.** `websearch_to_tsquery` reads the free
  text as an OR of AND-groups (`a b OR c -d` is `(a & b) | (c & !d)`;
  checked on Postgres 18). `query.py` already tokenizes the free text and
  knows which tokens are `OR` and which are exclusions. A new pure function
  there returns the groups: each group a list of required terms and a list
  of excluded terms, each term the token as typed (a word, a `"phrase"`).
  A term with no letter or digit is dropped, as `excluded_text` does. Each
  `--smart` expansion term is one more single-term group, and stays plain
  words: it carries no syntax, as in `arms.build_lexical_tsquery` today.
- **The per-document match**, as SQL over those groups. For one group with
  required terms `t1 … tn` and excluded terms `x1 … xk`:

  ```sql
  SELECT c.sha256
  FROM attachment_chunks c
  WHERE c.fts @@ (q(t1) || … || q(tn) || q(x1) || … || q(xk))
  GROUP BY c.sha256
  HAVING bool_or(c.fts @@ q(t1)) AND … AND bool_or(c.fts @@ q(tn))
     AND NOT bool_or(c.fts @@ q(x1)) AND …
  ```

  where `q(t)` is `websearch_to_tsquery('simple', %s)` for that one term, so
  Postgres still parses every term (a hyphenated code such as `QX7-KLM`
  stays the compound it is today). An expansion term's `q(t)` is
  `plainto_tsquery('simple', %s)`, so a synonym holding `-`, `or` or a
  quote means the same here as in arms 1 and 2. Several groups are OR-ed
  in the `HAVING`.
  A group with no required term is skipped: it would match every document
  that lacks a word, which is the case `names_match_sql` also turns off.
- **The messages carrying those documents**, in the measured form:

  ```sql
  m.id = ANY(ARRAY(
      SELECT m2.id FROM (<per-document match>) d
      JOIN messages m2 ON m2.attachments @> jsonb_build_array(
          jsonb_build_object('sha256', encode(d.sha256, 'hex')))))
  ```

  This is the join the vector attachment arm uses, served by
  `messages_attachments_gin`. A document attached to several messages
  matches each of them. The outer query's own filters (the account ACL
  included) still apply to `m`.
- **The exclusion**: a message is excluded when any chunk of any of its
  attachments matches an excluded term. `!!websearch_to_tsquery('simple',
  excluded_text)` turns `!a & !b` into "a or b" (checked), so the existing
  `excluded_text` string is reused and no group logic is needed here.

Every consumer below composes these, so the date walk, the two arms and the
exclusion cannot disagree about what a match is.

> **As built, the three SQL shapes above changed** (same matches; see
> "Measured as built" below for why). The per-document match is one index
> scan per term, combined with `INTERSECT` (required), `EXCEPT` (excluded)
> and `UNION` (alternatives). The join to messages is
> `CROSS JOIN LATERAL (SELECT … FROM messages WHERE attachments @> … OFFSET 0)`.
> The exclusion asks for the chunks holding any excluded term, as a
> positive tsquery, and not through `!!`.

**A phrase or a word is never lost at a chunk edge.** Chunks are 512 tokens
with 64 overlapping (`split_by_tokens`), so any run of up to 65 tokens lies
whole inside some chunk. A cut can leave a word fragment at a chunk's edge
(`invo`), which is then a searchable lexeme; accepted.

### 3. Consumers

- **Date walk** (`Searcher._date_keyset_search`): the text match becomes
  `fts_v2 @@ q OR names OR <messages carrying a matching document>`.
- **Exclusion** (`arms._message_where`): gains `AND NOT <messages carrying a
  document with an excluded term>`. It applies to every arm and the walk.
- **Arm 1** (`arm_bm25_messages`), the first vote: also returns a message
  whose attachment matches per document. Its score for that message adds the
  best chunk's `ts_rank_cd` against the OR of the required terms, at the
  body's weight. The body-and-names half and the attachment half are scored
  separately and summed per message (`UNION ALL`, then `GROUP BY`), so each
  half keeps its index. An attachment-only hit reports its best chunk
  (`chunk_table = "attachment_chunks"`), so its snippet shows the attachment
  text and not an unrelated body.
- **Arm 5** (`arm_bm25_attachment_chunks`, new), the second vote: the chunk
  itself matches the whole query, ranked by `ts_rank_cd`. This mirrors arm 2
  for bodies. `rrf_fuse` takes five arms.
  - **The message filters apply before the arm's limit** (my call, from the
    review of this document). Arm 4 takes its top chunks archive-wide and
    filters afterwards, so under a narrow ACL, a date range or `from:` the
    top chunks can all belong to messages the caller may not see, and the
    arm returns nothing. A vector arm has no cheaper order; a lexical one
    does, and arm 2 already filters first. So arm 5 resolves the matching
    documents to messages, applies `_message_where`, and only then ranks and
    cuts, keeping arm 4's per-chunk fan-out cap. **This shape was not
    measured.** Arm 4 keeps its behaviour; that is a separate issue.
  - **Words in different chunks of one document get one vote, not two**: arm
    1 finds the document, arm 5 finds no chunk. A body match split across
    chunks is treated the same way today (arm 1 yes, arm 2 no), so this is
    what "the same as a body match" gives.

  - **One hit per message, its best chunk** (my call, made while planning).
    Arms 2 and 4 return one hit per chunk, and `rrf_fuse` adds every hit's
    contribution, so a long document with fifty matching chunks would cast
    fifty votes and fill the arm's budget by itself. Ruling 2 asks for two
    votes, so arm 5 casts one.

Hydration, snippets, `attachment_filename` and `matched_chunk_table` already
handle an `attachment_chunks` hit (arm 4 produces them), so the wire shape
does not change.

### 3a. The date walk's snippet for an attachment-only hit (ruling 5)

The date walk returns no snippet. A hit that matched only through an
attachment (not `fts_v2`, not the file names) now carries one, so the caller
can see why it is there:

- after the page is fetched, **one more statement** takes the page's message
  ids, keeps those that do not match in body or names, and runs the ranked
  per-document match over just the documents those messages carry
  (`c.sha256 = ANY(…)`, served by `attachment_chunks_blob_idx`);
- the hit gets the best chunk of its best matching document:
  `snippet` (sized by `snippet_chars`, which until now sized nothing on this
  walk), `snippet_source = "attachment"`, `attachment_filename` (the name
  that message gives the document), `matched_chunk_id`, and
  `matched_chunk_table = "attachment_chunks"` (so the wire's `matched_arms`
  is `["attachment_chunks"]`);
- every other date-sorted hit is unchanged: an empty snippet. A message that
  matches in its body **and** in an attachment counts as a body match;
- the statement is skipped on a blank-query walk and on an empty page.

`sort_applied == "date"` therefore no longer implies an empty snippet.

**`api_minor` becomes 7** (my call; the draft said it stays 6). The wire
shape is unchanged, but an older server answers the same request 200
without the attachment matches, so the counter is the only way a client can
know a keyword search covered attachment text. That is the reason #419's
syntax change took 4.

### 4. No size cap: chunk the whole document

The only limit on what is *indexed* of a stored extraction is the chunker's
cut at `extractor_max_extracted_chars`, which ruling 3 removes by default.
Two other limits decide whether text is extracted at all and are
out of scope: `extractor_max_blob_bytes` (a blob over 50 MB is stored with
no text) and `extractor_docling_max_pages` (200 pages on the OCR path).
So:

- the default becomes "no limit"; the setting stays for an operator who
  wants one;
- the three documents already cut (their last chunk ends in `[truncated]`)
  are re-chunked: migration `0040` deletes their chunks, and the embed
  worker's lazy chunker, which claims any extracted text with no chunks,
  rebuilds and embeds them. `localmail embed-backfill` drains it on demand.
  This is the one destructive step in the design: those documents lose
  their embeddings and are found by neither keyword nor meaning until the
  worker has rebuilt them;
- `search-status` gains `attachment_texts_unchunked` (extracted text with no
  chunks yet), the one count that can be pending.

### 5. Tests and pins

- **The issue's acceptance**, end to end on a seeded archive: `blackbutt`
  with `sort=date` returns the one message whose PDF holds it; `QX7-KLM`
  under the default sort ranks its message first.
- **Per document**: two required words in different chunks of one document
  match on the date walk and through arm 1; the same words in two different
  documents do not.
- **Shared blob**: one document attached to three messages matches all
  three, each under its own account's ACL.
- **Exclusion**: `-word` drops a message whose attachment holds the word, on
  every arm and on the walk.
- **The groups against Postgres**: for text that fits one chunk, the
  per-document match must equal `to_tsvector('simple', text) @@
  websearch_to_tsquery('simple', query)` over a table of queries (`OR`,
  phrases, exclusions, `--double`, punctuation-only tokens, hyphenated
  codes). This binds the Python grouping to Postgres' own parse.
- **Plan pins**, in the style of `test_searcher_sort_order_plan.py`: the
  date walk with an attachment predicate keeps an `InitPlan` for the array
  and no per-row `SubPlan` over `attachment_chunks`, with the `EXISTS` form
  as the negative control; the migration's index is used by arm 5.
- **Eval**: `run_attachment_eval.py` gains exact-code queries (a code that
  occurs only in an attachment must rank first).

## Measured as built

On a fresh scratch copy of the DGX archive (40,266 messages; 33,336
attachment chunks over 4,335 documents once the three cut documents were
re-chunked), through the code that ships, with the server's own settings
(`jit` on, `shared_buffers` 128 MB). Medians of five warm runs,
milliseconds; `main` is the same script against `main`'s code. Dropped
afterwards. **Not measured on the Mac.**

**Migration `0040`** through `init-db`: 7.0 s. It deleted the 1,790 chunks
of three cut documents, which then re-chunked whole into 2,469 in 2.6 s
(embedding them is extra). The GIN index is 34 MB.

| Query | documents | date page | `main` | arm 1 | `main` | arm 5 | snippet lookup |
|---|---|---|---|---|---|---|---|
| `trimaran` | 8 | 5.1 | 0.6 | 2.3 | 0.6 | 1.4 | 2.3 |
| `invoice` | 1,500 | 38 | 10.6 | 50 | 25 | 24 | 2.9 |
| `qantas` | 538 | 18 | 11.9 | 50 | 23 | 22 | 0.7 |
| absent word | 0 | 2.8 | 1.1 | 1.0 | 0.3 | 0.6 | 0 |
| `the` | 3,053 | 174 | 2.4 | 441 | 153 | 232 | 2.2 |
| `trimaran kendrick` | 6 | 4.9 | 0.7 | 1.5 | 0.4 | 0.9 | 2.1 |
| `qantas invoice` | 447 | 17 | 3.1 | 34 | 5.7 | 5.7 | 5.8 |
| `invoice total` | 1,236 | 28 | 3.2 | 46 | 7.3 | 20 | 5.5 |
| `the invoice` | 1,006 | 141 | 11.8 | 186 | 26 | 18 | 4.8 |
| `"tax invoice" gst` | 1,016 | 31 | 2.5 | 39 | 2.7 | 20 | 6.2 |
| `-qantas` | | 12 | 1.4 | | | | |
| `qantas -invoice` | 91 | 44 | 11 | 74 | 28 | 49 | 1.1 |
| `invoice OR qantas` | 1,591 | 36 | 5.9 | 139 | 31 | 129 | 2.8 |

The date page includes the snippet lookup and planning (about 3 ms a
statement, since none is prepared). Arm 1 is inside the budget (twice the
"reduce time" column above) for three of the four two-word queries and
13 ms over for `"tax invoice" gst` (39 against 26). A whole ranked search
(five arms and the embedding) was **not** measured: the scratch copy holds
no message chunks.

Four things the first build got wrong, each found by this measurement and
none visible in a test at fixture scale:

- **A prepared statement's generic plan.** psycopg prepares a statement
  after its fifth run on a connection and Postgres then stops planning for
  the words: the date page for `invoice total` took 150 ms for ten runs and
  7 s from the eleventh. Every retrieval statement is now sent unprepared
  (`retrieval_plan.PREPARE_RETRIEVAL`).
- **The one-scan aggregate.** It read, and re-read for every `bool_or`,
  each chunk holding any term: arm 1 took 226 ms for `invoice total` and
  483 ms for `the invoice`. Per-term index scans take 46 and 186.
- **The join to messages as `JOIN … ON`.** With the document count
  under-estimated (13 for 538), the planner scanned `messages` and tested
  every message against every document: arm 1 took 3.1 s for `qantas` and
  9 s for `invoice OR qantas`. The lateral form cannot be reordered.
- **JIT.** The planner expects 403 messages a document (1.4 is real), so
  the lateral form is costed past `jit_above_cost`: 158 ms of compilation
  ahead of 22 ms of work. A retrieval transaction runs with `jit` off.

And the exclusion through `!!` could not use the index: 105 ms for
`-qantas`, 5 ms as a positive tsquery.

**The review of #477 found a fifth**: one archive-wide scan per term cost
the sum of the words' posting lists, so latency grew with the length of the
query (411 ms for `what was the total of the qantas invoice in march`,
547 ms for a fifteen-word request, neither matching more than two
documents). The match is now a chain: the longest word is looked up
archive-wide and each later word only among the documents still matching.
Re-measured, same copy:

| Query | date page | arm 1 | arm 5 |
|---|---|---|---|
| the ten-word question | 34 | 33 | 1.9 |
| the fifteen-word request | 35 | 27 | 2.1 |
| `qantas invoice` | 37 | 51 | 6.1 |
| `invoice total` | 46 | 65 | 22 |
| `the invoice` | 53 | 94 | 19 |
| `invoice -the` | 280 | 407 | 176 |
| fifty common words (`the of and in to …`) | 1,068 | 3,566 | 25 |

Single words are unchanged. Two mid-frequency words got 20 ms slower
(the second is now read from the first one's documents and not from the
index), `the invoice` three times faster. The last two rows are the costs
that remain: a common excluded word, and a query made only of common words
that hundreds of documents all hold.

**Migration `0040` at three times the size** (the table tripled to 100,008
chunks; the vectors are copies, so the vector index is easier than a real
one of that size): 28 s through the shipped file. It now sets
`maintenance_work_mem` to 1 GB and builds serially; with the default 64 MB
pgvector reports leaving memory at 28,367 vectors, and a parallel build
with more memory fails in the DGX container (`/dev/shm` is 64 MB).

**A long query (final review of #477).** The chain nested one subquery per
required term, and Postgres' parser refuses a statement at about 720 of
them (`memory exhausted`), so a pasted page was an unhandled 500 on both
sorts where `main` answers it. The per-term `NOT EXISTS` nested the same
way and its planning time grew with the square of the count (15 s for
1,500 excluded terms on an empty database). Now:

- only the 32 longest required terms of a group are chained; the rest are
  one `bool_or` each over the chunks of the documents the chain leaves;
- a group's excluded terms are one `NOT EXISTS`;
- a term repeated in a group is looked up once;
- past 2,000 terms (`MAX_QUERY_TERMS`) attachment text is not searched,
  because the `||` and `UNION` lists are refused too (`stack depth limit
  exceeded`, between 3,000 and 8,000 terms). An exclusion of that many
  terms is still applied, negated whole and without the index, and parses
  as far as the message's own exclusion does (8,000 terms, not 20,000).

Compared on a scratch copy of the DGX's `attachment_chunks` (32,657 chunks,
4,335 documents), old against new, over the opening words of a real
36-chunk document: the two return the same documents at every length, and
the new form is as fast or faster (100 words: 24 ms and 6 ms; 600 words:
194 and 35; 3,000 words, which real text's own "or"s split into groups
short enough for the old form to parse: 1,027 and 311). Sixty of the
commonest words: 715 and 801 ms; 50 excluded words: 134 and 152 ms.

## Decided since the draft

1. Words split between the body and an attachment, or between two
   attachments of one mail, do not match (ruling 4). Each of the body, the
   file names and each document must hold all the required words by itself,
   the rule file names follow since #426.
2. The date-sorted search gives an attachment-only hit a snippet (ruling 5,
   section 3a).

## Costs to accept

- Common-word queries get slower on the date walk and with exclusions: tens
  of milliseconds on the DGX where they took under ten (tables above), and
  an estimated three times that on the Mac. Rare words and codes stay under
  a millisecond.
- Every ranked search runs one more arm (0.2–13 ms for ordinary words).
- With no chunking limit, a very large text attachment (a 50 MB CSV is
  admitted by `extractor_max_blob_bytes`) produces tens of thousands of
  chunks to embed and index. The setting is the way back.
- Arm 1's combined shape was **not measured**; its two parts were. (It
  is now: "Measured as built".)
- A word that occurs in most documents (`the`) costs 170 ms on the date
  page and 440 ms in arm 1 on the DGX, where it took 2 ms and 150 ms. A
  natural-language query holding one beside a rarer word costs far less
  (`the invoice`: 141 and 186), because only the documents holding every
  word are ranked.
- An excluded word's array is computed once per arm, so five times in a
  ranked search.

## Left to the builder

- The exact arm 1 and arm 5 SQL, and arm 1's score for an attachment-only
  hit, provided each half stays index-driven (measure both on a scratch
  copy before merging; budget: within 2x of the "reduce time" column above).
- Whether arm 5 reuses `arm4_fanout_cap` and
  `arm4_chunk_prefetch_multiplier` under their current names or the settings
  are renamed.
- Measuring all of the above on the Mac archive before deploying there.
