-- Where a provider sign-in returns: the panel page or the packaged shell.
ALTER TABLE provider_oauth_states
  ADD COLUMN IF NOT EXISTS return_mode text NOT NULL DEFAULT 'panel';

ALTER TABLE provider_oauth_states
  ADD COLUMN IF NOT EXISTS vault_epoch bigint,
  ADD COLUMN IF NOT EXISTS exchange_started_at timestamptz,
  ADD COLUMN IF NOT EXISTS return_result text CHECK (return_result IN ('connected', 'cancelled'));
