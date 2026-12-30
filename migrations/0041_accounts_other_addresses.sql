-- 0041_accounts_other_addresses.sql
-- Addresses other than email_address that an account's owner sends from.
-- They count as "me" for from_me. email_address cannot hold them: it is also
-- the IMAP login name. NULL or [] = none.
--
-- The CHECK keeps a scalar out: jsonb_array_elements_text would raise on it,
-- and that lookup is part of every search and listing.

BEGIN;

ALTER TABLE accounts ADD COLUMN IF NOT EXISTS other_addresses JSONB
  CONSTRAINT accounts_other_addresses_is_array
  CHECK (jsonb_typeof(other_addresses) = 'array');

COMMIT;
