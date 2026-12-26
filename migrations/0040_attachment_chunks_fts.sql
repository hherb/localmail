-- 0040: keyword search over attachment text (#475).
--
-- attachment_chunks had text and an embedding but no tsvector, so a word
-- that occurs only inside an attachment could be found by meaning and not
-- by keyword. Same shape as message_chunks.fts (0006): a stored generated
-- column, so every chunk the workers insert is indexed by the database.
--
-- Takes ACCESS EXCLUSIVE on attachment_chunks for the rewrite, which also
-- rebuilds its HNSW index. Stop the daemon first (see
-- docs/operations/upgrade-runbook.md; `localmail estimate-upgrade` sizes it).

-- Documents cut at the old 1,000,000-character chunking limit carry the
-- chunker's marker at the end of their last chunk. Their chunks are deleted
-- here, first, so the rewrite below has fewer rows to copy; the embed
-- worker's lazy chunker claims any extracted text with no chunks and
-- rebuilds them whole (`localmail embed-backfill` drains it on demand,
-- `search-status` reports it as attachment_texts_unchunked). Until then
-- those documents are found by neither keyword nor meaning. A document
-- whose own text happens to end in the marker is re-chunked too, to the
-- same chunks.
DELETE FROM attachment_chunks
 WHERE sha256 IN (SELECT sha256 FROM attachment_chunks
                   WHERE right(text, 11) = '[truncated]');

ALTER TABLE attachment_chunks
    ADD COLUMN IF NOT EXISTS fts tsvector
    GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED;

CREATE INDEX IF NOT EXISTS attachment_chunks_fts_idx
    ON attachment_chunks USING GIN (fts);
