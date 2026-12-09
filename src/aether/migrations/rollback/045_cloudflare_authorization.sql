DROP TABLE IF EXISTS vault_access_notice;
DROP TABLE IF EXISTS vault_job;
DROP TABLE IF EXISTS vault_delegate;
ALTER TABLE deliveries DROP COLUMN IF EXISTS vault_job_id;
ALTER TABLE alerts DROP COLUMN IF EXISTS reminder_bucket;
ALTER TABLE scheduled_actions DROP COLUMN IF EXISTS dispatch_bucket;
DROP TABLE IF EXISTS vault_schedule_wake;
