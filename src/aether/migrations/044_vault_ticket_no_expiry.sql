-- The first-phone enrollment ticket is burned on use, never aged out. It is a
-- one-use bearer credential whose only clock was a five-minute bound, and that
-- bound is gone, so the column that held it goes too.
DROP INDEX IF EXISTS vault_ticket_open_idx;
ALTER TABLE vault_ticket DROP COLUMN IF EXISTS expires_at;
