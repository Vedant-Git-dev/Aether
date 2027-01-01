-- Only consecutive profile edits may retain earlier owner uploads. NULL
-- means the current revision only, including on upgrade.
ALTER TABLE memory_access ADD COLUMN IF NOT EXISTS upload_revision bigint;
