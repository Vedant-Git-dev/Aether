ALTER TABLE vault_delegate ADD COLUMN revoke_digest BYTEA;
UPDATE vault_delegate SET revoke_digest = decode(repeat('00', 32), 'hex');
ALTER TABLE vault_delegate ALTER COLUMN revoke_digest SET NOT NULL;
ALTER TABLE vault_delegate ADD CHECK (octet_length(revoke_digest) = 32);
