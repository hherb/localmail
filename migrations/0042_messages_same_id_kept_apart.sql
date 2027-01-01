-- 0042_messages_same_id_kept_apart.sql
-- Two different mails that carry one Message-Id are two rows (#503). The old
-- key, (account_id, message_id), made the second one impossible to store, and
-- it was dropped.
--
-- The raw bytes join the key. Whether two mails with different bytes are one
-- message is decided by message_identity.py before the insert; the index only
-- stops two threads from storing the same bytes twice.
--
-- Its first two columns serve every lookup the old index served. The new one
-- is built before the old one goes, so no failure leaves neither. Building it
-- blocks writes to messages for as long as it takes (0.1 s for 40,000 rows).

BEGIN;

CREATE UNIQUE INDEX IF NOT EXISTS messages_acct_msgid_rawsha_uniq
    ON messages (account_id, message_id, raw_sha256)
 WHERE message_id IS NOT NULL;

DROP INDEX IF EXISTS messages_acct_msgid_uniq;

COMMIT;
