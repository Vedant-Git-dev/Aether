"""Issue one enrollment ticket for the first phone.

Run on a trusted operator workstation with access to the target database. The tool
prints the four enrollment values once (origin, vault id, ticket,
request-signer fingerprint) and stores only the ticket's SHA-256 verifier.
It refuses when an installation already exists, so a used or leaked ticket
can never re-pair a vault.

    python -m aether.vault.operator_pair --origin https://aether.example

The ticket is a bearer-grade secret: it is shown once, never written to a log,
and expires in five minutes unless the server is explicitly told otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_bytes

from ..memory.db import create_pool, run_migrations
from ..vault.policy import policy
from ..vault.schema import ID_BYTES, NONCE_BYTES, b64u_encode, normalize_origin
from ..vault.signing import RequestSigner
from ..vault.store import VaultStore


async def issue(database_url: str, origin: str, signing_key: str, minutes: int) -> dict[str, str]:
    normalized = normalize_origin(origin)
    signer = RequestSigner.from_scalar(signing_key)
    vault_id = token_bytes(ID_BYTES)
    ticket = token_bytes(NONCE_BYTES)
    pool = await create_pool(database_url)
    try:
        await run_migrations(pool)
        store = VaultStore(pool)
        if await store.installation() is not None:
            raise SystemExit("This database already has a paired vault.")
        await store.create_ticket(
            ticket_hash=sha256(ticket).digest(),
            vault_id=vault_id,
            expires_at=datetime.now(UTC) + timedelta(minutes=minutes),
            origin=normalized,
            server_kid=signer.kid,
        )
    finally:
        await pool.close()
    return {
        "origin": normalized,
        "vault": b64u_encode(vault_id),
        "ticket": b64u_encode(ticket),
        "server_kid": signer.kid,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--origin", required=True, help="the pinned https origin")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL", ""),
        help="defaults to DATABASE_URL",
    )
    parser.add_argument(
        "--signing-key",
        default=os.environ.get("AETHER_VAULT_REQUEST_SIGNING_KEY", ""),
        help="defaults to AETHER_VAULT_REQUEST_SIGNING_KEY; never printed",
    )
    parser.add_argument(
        "--minutes",
        type=int,
        default=policy().pair_ticket_seconds // 60,
        help="ticket lifetime in minutes",
    )
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or DATABASE_URL is required")
    if not args.signing_key:
        parser.error("--signing-key or AETHER_VAULT_REQUEST_SIGNING_KEY is required")
    values = asyncio.run(
        issue(args.database_url, args.origin, args.signing_key, max(1, args.minutes))
    )
    print(json.dumps(values, indent=2))


if __name__ == "__main__":
    main()
