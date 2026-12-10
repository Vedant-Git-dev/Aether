"""Provision a Workers Free delegate for the phone and server already paired."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from secrets import token_bytes, token_hex
from tempfile import TemporaryDirectory

import asyncpg
import httpx
from rich.console import Console
from rich.markup import escape

from ..memory.db import create_pool
from ..vault.delegate import CloudflareDelegate, DelegatePins, digest
from ..vault.errors import VaultProtocolError
from ..vault.operator_delegate import build_bindings
from ..vault.pairing import pins_of, verified_manifest
from ..vault.schema import b64u_encode, normalize_origin
from ..vault.signing import RequestSigner
from ..vault.store import VaultStore
from .artifacts import build_subprocess_env
from .capabilities import color_enabled, glyphs
from .deploy import windows_command
from .installation import InstallationError
from .plan import VAULT_DELEGATE_KEYS
from .prompts import UI, GoBack, ask_text, select_one
from .validation import vault_delegate_error

_ACCOUNT = re.compile(r"[a-f0-9]{32}")
_WORKER = re.compile(r"aether-vault-[a-f0-9]{24}")
_PENDING = "cloudflare-pending.json"


def _save(path: Path, data: dict) -> None:
    temporary = path.with_name(f".{path.name}-{token_hex(8)}")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        try:
            json.dump(data, file)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def pending_path(state_dir: Path) -> Path:
    return state_dir / _PENDING


def print_fingerprint(console: Console, settings: dict[str, str]) -> None:
    pins = DelegatePins.parse(*(settings[key] for key in VAULT_DELEGATE_KEYS))
    code = digest([pins.origin, b64u_encode(pins.signer), b64u_encode(pins.recipient)])
    console.print("In Aether on Android, open Manage vault access and choose Authorize Cloudflare.")
    console.print("Verify the Worker fingerprint shown below.")
    console.print(code, markup=False)
    console.print("Choose how long to authorize access and set an optional task limit.")


async def _paired(database_url: str, backend: str, signer: RequestSigner) -> dict | None:
    async with asyncio.timeout(5):
        pool = await create_pool(database_url)
        try:
            row = await VaultStore(pool).installation()
        finally:
            await pool.close()
    if row is None or row["state"] not in {"locked", "available"}:
        return None
    verified_manifest(row)
    pins = pins_of(row)
    if normalize_origin(pins["origin"]) != backend or pins["server_kid"] != signer.kid:
        raise InstallationError(
            "The paired vault has a different Aether address or request signer."
        )
    return {
        "vault": b64u_encode(row["vault_id"]),
        "device": b64u_encode(row["device_id"]),
        "phone": pins["phone_pub"],
        "server": b64u_encode(signer.public),
        "epoch": row["epoch"],
        "manifest_digest": b64u_encode(row["digest"]),
    }


def _account(ui: UI, wrangler) -> str:
    result = wrangler("whoami", "--json", capture=True)
    if result.returncode:
        ui.console.print("Sign in to your Cloudflare account in the browser and approve Wrangler.")
        browser = ("--browser=false",) if os.environ.get("AETHER_SETUP_NO_BROWSER") else ()
        if wrangler(
            "login",
            *browser,
            "--scopes",
            "account:read",
            "user:read",
            "workers_scripts:write",
            timeout=600,
        ).returncode:
            raise InstallationError("Cloudflare sign-in did not finish. Rerun setup to try again.")
        result = wrangler("whoami", "--json", capture=True)
    if result.returncode:
        raise InstallationError("Wrangler could not read your Cloudflare accounts.")
    accounts = [
        row for row in json.loads(result.stdout)["accounts"] if _ACCOUNT.fullmatch(row["id"])
    ]
    if not accounts:
        raise InstallationError("Create a Cloudflare account with Workers Free and rerun setup.")
    if len(accounts) == 1:
        return accounts[0]["id"]
    index = select_one(
        ui,
        "Which Workers Free account should host the vault?",
        [f"{row['name']} ({row['id']})" for row in accounts],
    )
    return accounts[index]["id"]


def _origin(output: Path, name: str) -> str:
    for line in reversed(output.read_text().splitlines()):
        event = json.loads(line)
        if event.get("type") == "deploy" and event.get("worker_name") == name:
            for target in event["targets"]:
                if re.fullmatch(rf"https://{name}\.[a-z0-9-]+\.workers\.dev", target):
                    return normalize_origin(target)
    raise InstallationError("Wrangler did not report the expected workers.dev address.")


def _existing(ui: UI) -> tuple[str, str, str]:
    values = []
    labels = ("Worker HTTPS address", "Worker public signing key", "Worker public recipient key")
    for key, label in zip(VAULT_DELEGATE_KEYS, labels, strict=True):
        while error := vault_delegate_error(key, value := ask_text(ui, label)):
            ui.console.print(error)
        values.append(value)
    return values[0], values[1], values[2]


async def _verify(settings: tuple[str, str, str], signer: RequestSigner, paired: dict) -> None:
    request = {key: paired[key] for key in ("vault", "device", "epoch", "manifest_digest")} | {
        "v": 1,
        "grant": b64u_encode(token_bytes(16)),
        "sequence": 1,
    }
    async with httpx.AsyncClient(trust_env=False) as http:
        delegate = CloudflareDelegate(DelegatePins.parse(*settings), signer, http)
        for delay in (0, 1, 2, 4, 8):
            await asyncio.sleep(delay)
            try:
                await delegate.control("status", request)
                return
            except VaultProtocolError:
                continue
    raise InstallationError(
        "The deployed Worker did not return a verified vault status. Rerun setup."
    )


def configure(
    console: Console, root: Path, state_dir: Path, backend: str, serving: dict[str, str]
) -> dict[str, str] | None:
    ui = UI(console=console, glyphs=glyphs(console.file), color=color_enabled(console.file))
    pending = pending_path(state_dir)
    try:
        signer = RequestSigner.from_scalar(serving["AETHER_VAULT_REQUEST_SIGNING_KEY"])
        backend = normalize_origin(backend)
        saved = json.loads(pending.read_text()) if pending.is_file() else None
        choice = (
            select_one(
                ui,
                "How should setup connect Cloudflare vault access?",
                ["Create a Worker on Workers Free", "Connect an existing Worker", "Finish later"],
            )
            if not saved
            else 0
        )
        if choice == 2:
            return None
        paired = asyncio.run(_paired(serving["DATABASE_URL"], backend, signer))
        if saved and paired is None:
            raise InstallationError(
                "Enable the paired phone vault before resuming Cloudflare setup."
            )
        while paired is None:
            if (
                select_one(
                    ui,
                    "Pair the phone and enable the vault, then continue here.",
                    [
                        "Check pairing",
                        "Finish later",
                    ],
                )
                == 1
            ):
                return None
            paired = asyncio.run(_paired(serving["DATABASE_URL"], backend, signer))
        identity = [backend, *(paired[key] for key in ("vault", "device", "phone", "server"))]
        if saved:
            if saved["installation"] != identity:
                raise InstallationError(
                    "The pending Cloudflare setup belongs to a different pairing."
                )
            settings = tuple(saved["settings"][key] for key in VAULT_DELEGATE_KEYS)
            asyncio.run(_verify(settings, signer, paired))
            return saved["settings"]

        settings = _existing(ui) if choice == 1 else _provision(ui, root, state_dir, identity)
        asyncio.run(_verify(settings, signer, paired))
        public = dict(zip(VAULT_DELEGATE_KEYS, settings, strict=True))
        _save(pending, {"installation": identity, "settings": public})
        return public
    except GoBack:
        return None
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        asyncpg.PostgresError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise InstallationError("Cloudflare setup could not finish. Rerun setup to retry.") from exc


def _provision(ui: UI, root: Path, state_dir: Path, identity: list[str]) -> tuple[str, str, str]:
    worker_dir = root / "companion" / "vault-delegate"
    npm, node = shutil.which("npm"), shutil.which("node")
    if not npm or not node:
        raise InstallationError("Install Node.js 22.12 or newer with npm and rerun setup.")
    entry = worker_dir / "node_modules" / "wrangler" / "bin" / "wrangler.js"
    env = {
        key: value
        for key, value in build_subprocess_env().items()
        if not key.upper().startswith(("WRANGLER_", "CLOUDFLARE_"))
        or key in {"CLOUDFLARE_API_TOKEN"}
    } | {"WRANGLER_SEND_METRICS": "false", "WRANGLER_WRITE_LOGS": "false"}

    if not entry.is_file():
        command = windows_command(Path(npm), ["ci"]) if os.name == "nt" else [npm, "ci"]
        if subprocess.run(command, cwd=worker_dir, env=env, timeout=300).returncode:
            raise InstallationError(
                "Wrangler could not be installed. Fix the npm error and rerun setup."
            )

    config_file = state_dir / "cloudflare-worker.json"
    with TemporaryDirectory(prefix="cloudflare-", dir=state_dir) as directory:
        work = Path(directory)
        output = work / "deploy.jsonl"

        def wrangler(*args: str, capture: bool = False, timeout: int = 180):
            return subprocess.run(
                [node, str(entry), *args],
                cwd=work,
                capture_output=capture,
                text=True,
                env=env | {"WRANGLER_OUTPUT_FILE_PATH": str(output)},
                timeout=timeout,
            )

        if config_file.is_file():
            owner = json.loads(config_file.read_text())
        else:
            owner = {
                "name": f"aether-vault-{token_hex(12)}",
                "account_id": _account(ui, wrangler),
            }
            _save(config_file, owner)
        name, account = owner["name"], owner["account_id"]
        if not _WORKER.fullmatch(name) or not _ACCOUNT.fullmatch(account):
            raise InstallationError("The saved Cloudflare account or Worker name is invalid.")
        config = tomllib.loads((worker_dir / "wrangler.toml").read_text())
        config.pop("env", None)
        config.update(owner, main=str(worker_dir / config["main"]), workers_dev=True)
        path = work / "wrangler.json"
        _save(path, config)
        command = ("deploy", "--config", str(path), "--no-autoconfig")
        ui.console.print(f"Setting up {escape(name)} on Workers Free.")
        if wrangler(*command).returncode:
            raise InstallationError(
                "The Worker could not be deployed. Fix the Wrangler error and rerun setup."
            )
        origin = _origin(output, name)
        settings, bindings = build_bindings(origin, *identity)
        secrets = work / "bindings.json"
        _save(secrets, bindings)
        if wrangler(*command, "--secrets-file", str(secrets)).returncode:
            raise InstallationError(
                "Cloudflare could not save the Worker bindings. Rerun setup to retry."
            )
        if _origin(output, name) != origin:
            raise InstallationError(
                "The Worker address changed during setup. Rerun setup to retry."
            )

    return settings
