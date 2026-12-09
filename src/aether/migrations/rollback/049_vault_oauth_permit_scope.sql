DELETE FROM vault_credential_permit WHERE use_case = 'provider.oauth_callback';
ALTER TABLE vault_credential_permit DROP CONSTRAINT vault_credential_permit_use_case_check;
ALTER TABLE vault_credential_permit ADD CONSTRAINT vault_credential_permit_use_case_check
    CHECK (use_case IN ('panel.credential_set', 'panel.credential_remove'));
