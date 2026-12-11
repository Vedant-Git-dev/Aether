"""Start a local install and guide enrollment from the operator terminal."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from secrets import token_bytes
from time import monotonic, sleep

import asyncpg
import httpx
from cryptography.hazmat.primitives.asymmetric import ec
from rich.console import Console

from ..config_store import override_saved
from ..config_validation import normalize_database_url
from ..vault.errors import VaultProtocolError
from ..vault.operator_pair import issue
from ..vault.schema import KEY_BYTES, b64u_encode, normalize_origin
from ..vault.signing import RequestSigner
from . import links
from .artifacts import build_subprocess_env
from .plan import BOOTSTRAP_KEYS, bot_owner_ids, configured_bot_channels
from .wizard import SetupResult

_SIGNER = "AETHER_VAULT_REQUEST_SIGNING_KEY"


class InstallationError(RuntimeError):
    pass


def ensure_signer(secrets: dict[str, str]) -> None:
    if _SIGNER not in secrets:
        private = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
        secrets[_SIGNER] = b64u_encode(private.to_bytes(KEY_BYTES, "big"))


def prepare_bots(secrets: dict[str, str]) -> None:
    channels = configured_bot_channels(secrets)
    if channels and not secrets.get("AETHER_VAULT_INGRESS_IDENTITY_KEY"):
        secrets["AETHER_VAULT_INGRESS_IDENTITY_KEY"] = b64u_encode(token_bytes(KEY_BYTES))
    for channel in channels:
        key = f"{channel.upper()}_INGRESS_OWNERS"
        secrets[key] = str(bot_owner_ids(secrets[key]))


def start_local(root: Path, state_dir: Path, result: SetupResult) -> subprocess.Popen:
    installed = subprocess.run(
        [sys.executable, "-m", "pip", "install", str(root)], cwd=root, env=build_subprocess_env()
    )
    if installed.returncode:
        raise InstallationError("Aether could not be installed. Fix the pip error and rerun setup.")

    runtime = state_dir / "runtime"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {
        name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL", "TZ") if name in os.environ
    }
    env.update({key: result.secrets[key] for key in BOOTSTRAP_KEYS if key in result.secrets})
    if result.plan.effective_embedding_model:
        env["AETHER_SETUP_EMBEDDING_MODEL"] = result.plan.effective_embedding_model
    if result.plan.effective_embedding_model == "custom":
        env["AETHER_SETUP_EMBEDDING_CUSTOM_MODEL"] = result.plan.embedding_custom_model
    if os.environ.get("AETHER_EMBEDDING_CUSTOM_URL"):
        env["AETHER_EMBEDDING_CUSTOM_URL"] = os.environ["AETHER_EMBEDDING_CUSTOM_URL"]
    env["AETHER_LISTEN_HOST"] = "127.0.0.1"
    return subprocess.Popen(
        [sys.executable, "-I", "-c", "from aether.main import main; main()"],
        cwd=runtime,
        env=env,
    )


def wait_local(client: httpx.Client, process: subprocess.Popen) -> None:
    deadline = monotonic() + 60
    while process.poll() is None and monotonic() < deadline:
        try:
            if client.get("http://127.0.0.1:8000/healthz").raise_for_status().json() == {
                "ok": True
            }:
                return
        except (httpx.HTTPError, ValueError):
            pass
        sleep(0.5)
    raise InstallationError("The local service did not start. Check its output and rerun setup.")


def deployed_origin(state_dir: Path) -> str:
    state = state_dir / "deployment-state.env"
    if state.is_file():
        for line in state.read_text(encoding="utf-8-sig").splitlines():
            if line.startswith("SERVICE_URL="):
                return line.partition("=")[2].strip()
    raise InstallationError("No HTTPS address was returned by the deployment.")


def guide_pairing(
    console: Console,
    client: httpx.Client,
    origin: str,
    result: SetupResult,
    *,
    interactive: bool,
) -> None:
    try:
        origin = normalize_origin(origin)
        health = client.get(f"{origin}/healthz").raise_for_status().json()
        if health != {"ok": True}:
            raise ValueError("invalid health status")
        client.get(f"{origin}/").raise_for_status()
        status = client.get(f"{origin}/api/v1/vault/status").raise_for_status().json()
        if not isinstance(status, dict) or type(status.get("pairing_required")) is not bool:
            raise ValueError("invalid public status")
        signer = result.secrets[_SIGNER]
        signer_id = RequestSigner.from_scalar(signer).kid
    except (httpx.HTTPError, ValueError, VaultProtocolError):
        raise InstallationError(
            "Could not verify Aether at the HTTPS address. Check the service and rerun setup."
        ) from None

    if status["pairing_required"]:
        if status.get("server_kid") != signer_id:
            raise InstallationError("The HTTPS address reports a different request signer.")
        if not interactive:
            console.print("Run setup in a private terminal to get a first-phone enrollment ticket.")
        else:
            try:
                values = asyncio.run(issue(result.secrets["DATABASE_URL"], origin, signer))
            except (Exception, SystemExit):
                raise InstallationError(
                    "Could not issue a first-phone enrollment ticket."
                ) from None
            console.print("On Android, open Settings > Access > Open phone vault.")
            console.print("Enter these one-use values in the app from this private terminal.")
            for key, value in values.items():
                console.print(f"  {key}  {value}", markup=False, highlight=False)
            console.print("Confirm the recovery phrase and encrypted kit, then enable the vault.")
    panel_url = f"{origin}/#/settings"
    console.print("Open the panel and choose Sign in with your phone.")
    console.print(panel_url, markup=False, highlight=False, soft_wrap=True)
    if interactive:
        links.open_link(panel_url)


async def _model_saved(database_url: str) -> bool:
    """Whether the panel has saved a model choice yet — the row's presence is
    the whole answer, and its value is never read here."""
    conn = await asyncpg.connect(normalize_database_url(database_url), timeout=5)
    try:
        return await override_saved(conn, "llm.model")
    finally:
        await conn.close()


def finish_model_setup(
    console: Console,
    result: SetupResult,
    process: subprocess.Popen | None,
    *,
    interactive: bool,
) -> bool:
    try:
        database_url = result.secrets["DATABASE_URL"]
        if asyncio.run(_model_saved(database_url)):
            return True
        console.print(
            "Setup is pending. In the panel, paste your provider key under Credentials "
            "and store it from your phone, then choose the model under Model and save it."
        )
        if not interactive and process is None:
            return False
        while process is None or process.poll() is None:
            sleep(2)
            if asyncio.run(_model_saved(database_url)):
                console.print("Model setup complete.")
                return True
    except (OSError, ValueError, asyncpg.PostgresError, TimeoutError):
        raise InstallationError("Could not check model setup. Rerun setup to resume.") from None
    raise InstallationError("Aether stopped before model setup finished.")
