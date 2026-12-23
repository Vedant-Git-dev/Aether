-- A routing hint only. Permission and progress live inside the sealed revision.
ALTER TABLE work_items ADD COLUMN IF NOT EXISTS delegated boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS work_ready ON work_items(updated_at, id) WHERE delegated;
