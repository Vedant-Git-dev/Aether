"""Generate the public pins and protected bindings for one Cloudflare vault."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import ec, x25519
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from .delegate import digest
from .schema import b64u_decode, b64u_encode, canonical_bytes, normalize_origin
from .signing import RequestSigner


def _write(path: Path, value: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output:
        output.write(value + b"\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("origin", "backend", "vault", "device", "phone", "server"):
        parser.add_argument(f"--{field}", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    origin = normalize_origin(args.origin)
    backend = normalize_origin(args.backend)
    for field, length in (("vault", 16), ("device", 16), ("phone", 65), ("server", 65)):
        b64u_decode(getattr(args, field), field=field, length=length)

    recipient = x25519.X25519PrivateKey.generate()
    signing = ec.generate_private_key(ec.SECP256R1())
    signing_public = b64u_encode(RequestSigner(signing).public)
    recipient_public = b64u_encode(recipient.public_key().public_bytes_raw())
    args.output.mkdir(mode=0o700)
    _write(
        args.output / "INSTALLATION",
        canonical_bytes(
            {
                "vault": args.vault,
                "device": args.device,
                "phone": args.phone,
                "server": args.server,
                "delegate_signer": signing_public,
                "delegate_recipient": recipient_public,
                "audience": origin,
                "backend": backend,
            }
        ),
    )
    _write(
        args.output / "SIGNER_PRIVATE",
        b64u_encode(
            signing.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
        ).encode(),
    )
    _write(args.output / "RECIPIENT_PRIVATE", b64u_encode(recipient.private_bytes_raw()).encode())
    print(f"AETHER_VAULT_DELEGATE_ORIGIN={origin}")
    print(f"AETHER_VAULT_DELEGATE_SIGNER={signing_public}")
    print(f"AETHER_VAULT_DELEGATE_RECIPIENT={recipient_public}")
    print("Android setup fingerprint")
    print(digest([origin, signing_public, recipient_public]))


if __name__ == "__main__":
    main()
