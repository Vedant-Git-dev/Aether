"""Fresh native consent for one exact credential action, issued by Cloudflare."""

from __future__ import annotations

from contextlib import suppress
from secrets import token_bytes
from time import time

from .delegate import fingerprint, validate_authorization
from .errors import VaultProtocolError
from .schema import b64u_decode, b64u_encode
from .signing import verify_pinned_es256

_DURATION = 90


def authorization(row, item) -> dict:
    return {
        "v": 1,
        "vault": b64u_encode(item.vault_id),
        "device": b64u_encode(item.device_id),
        "epoch": item.epoch,
        "manifest_digest": b64u_encode(item.digest),
        "grant": b64u_encode(row["permit_id"]),
        "sequence": 1,
        "exp": row["expires"],
        "use_cases": [row["use_case"]],
        "fingerprint": b64u_encode(row["fingerprint"]),
        "state": row["state"],
        "permit": True,
    }


class CredentialPermits:
    def __init__(self, delegate_state):
        self.delegate_state = delegate_state
        self.pool = delegate_state.pool

    async def request(
        self,
        service,
        *,
        session: bytes,
        digest: bytes,
        use_case: str,
        label: str,
    ) -> dict:
        if self.delegate_state.client is None:
            raise VaultProtocolError("delegate_setup_required")
        item = service.installation
        now = int(time())
        async with service._fence(require_delegate=False) as conn:
            await conn.execute(
                "DELETE FROM vault_credential_permit WHERE vault_id = $1 AND expires <= $2",
                item.vault_id,
                now,
            )
            existing = await conn.fetchrow(
                "SELECT * FROM vault_credential_permit WHERE vault_id = $1 AND fingerprint = $2",
                item.vault_id,
                digest,
            )
            if existing is None:
                if (
                    await conn.fetchval(
                        "SELECT count(*) FROM vault_credential_permit WHERE vault_id = $1",
                        item.vault_id,
                    )
                    >= 12
                ):
                    raise VaultProtocolError("rate_limited")
                await conn.execute(
                    "INSERT INTO vault_credential_permit (vault_id, permit_id, epoch, manifest_digest,"
                    " session_hash, fingerprint, use_case, label, expires, state)"
                    " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,'pending') ON CONFLICT DO NOTHING",
                    item.vault_id,
                    token_bytes(16),
                    item.epoch,
                    item.digest,
                    session,
                    digest,
                    use_case,
                    label,
                    now + _DURATION,
                )
            elif existing["epoch"] != item.epoch or existing["manifest_digest"] != item.digest:
                raise VaultProtocolError("stale_generation")
            elif existing["state"] == "active":
                return authorization(existing, item)
            elif existing["state"] == "complete":
                raise VaultProtocolError("conflict")
        raise VaultProtocolError("credential_confirmation")

    async def pending(self, service) -> dict:
        pins = self.delegate_state.setup()
        item = service.installation
        row = await self.pool.fetchrow(
            "SELECT p.* FROM vault_credential_permit p JOIN vault_session s"
            " ON p.session_hash = s.session_hash AND s.kind = 'panel' AND s.epoch = p.epoch"
            " WHERE p.vault_id = $1 AND p.epoch = $2 AND p.manifest_digest = $3"
            " AND p.expires > $4 AND p.state = 'pending' AND s.revoked_at IS NULL"
            " AND s.expires_at > clock_timestamp() ORDER BY p.expires DESC LIMIT 1",
            item.vault_id,
            item.epoch,
            item.digest,
            int(time()),
        )
        if row is None:
            raise VaultProtocolError("credential_confirmation")
        challenge = authorization(row, item)
        for key in ("state", "permit"):
            del challenge[key]
        return pins | {"challenge": challenge, "label": row["label"]}

    async def confirm(self, service, envelope) -> None:
        client = self.delegate_state.client
        if client is None:
            raise VaultProtocolError("delegate_setup_required")
        item = service.installation
        document = validate_authorization(
            verify_pinned_es256(envelope, pinned_public=item.phone_public),
            permit=True,
        )
        identifier = b64u_decode(document["grant"], field="grant", length=16)
        row = await self.pool.fetchrow(
            "SELECT * FROM vault_credential_permit WHERE vault_id = $1 AND permit_id = $2",
            item.vault_id,
            identifier,
        )
        if row is None or row["state"] not in {"pending", "active"} or row["expires"] <= time():
            raise VaultProtocolError("expired_request")
        expected = authorization(row, item)
        if (
            any(
                document[key] != value
                for key, value in expected.items()
                if key not in {"state", "permit"}
            )
            or document["audience"] != client.pins.origin
            or document["server"] != item.server_kid
            or document["delegate_recipient"] != fingerprint(client.pins.recipient)
            or document["delegate_signer"] != fingerprint(client.pins.signer)
        ):
            raise VaultProtocolError("bad_scope")
        receipt = await client.control("permit_status", expected)
        if (
            receipt["grant"] != document["grant"]
            or receipt["sequence"] != document["sequence"]
            or receipt["state"] not in {"active", "exhausted"}
            or receipt["exp"] != row["expires"]
        ):
            raise VaultProtocolError("stale_generation")
        async with service._fence(require_delegate=False) as conn:
            if not await conn.fetchval(
                "UPDATE vault_credential_permit SET state = 'active' WHERE vault_id = $1 AND permit_id = $2"
                " AND state IN ('pending','active') AND epoch = $3 AND manifest_digest = $4"
                " AND expires > extract(epoch FROM clock_timestamp()) RETURNING true",
                item.vault_id,
                identifier,
                item.epoch,
                item.digest,
            ):
                raise VaultProtocolError("stale_generation")

    @staticmethod
    async def complete(conn, auth: dict) -> None:
        if not await conn.fetchval(
            "UPDATE vault_credential_permit SET state = 'complete' WHERE vault_id = $1 AND permit_id = $2"
            " AND state = 'active' RETURNING true",
            b64u_decode(auth["vault"], field="vault", length=16),
            b64u_decode(auth["grant"], field="permit", length=16),
        ):
            raise VaultProtocolError("conflict")

    async def finish(self, auth: dict) -> None:
        if self.delegate_state.client is not None:
            with suppress(VaultProtocolError):
                await self.delegate_state.client.control("permit_finish", auth)
