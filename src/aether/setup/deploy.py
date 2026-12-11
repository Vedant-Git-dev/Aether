"""Hand the collected answers to the platform's deploy engine.

When the user chooses "Deploy to Render", the engine creates the service
non-interactively from the answers. Setup requests the uptime activation
email after verifying either a new deployment or the saved service.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx

from .artifacts import DOCKERFILE_PATH
from .plan import BOOTSTRAP_KEYS


def windows_command(script: Path, args: list[str]) -> list[str]:
    """The Windows command that runs a batch file with spaces in any path.

    ``cmd /c "<script>" ...`` fails because cmd reads only up to the first
    space. Routing the call through ``call`` keeps the script path quoted
    and lets ``list2cmdline`` quote every spaced argument, and ``call``
    propagates the batch's exit code back to ``cmd /c``.
    """
    comspec = os.environ.get("COMSPEC", "cmd.exe")
    return [comspec, "/c", "call", str(script), *args]


def deploy_engine(
    repo_root: Path,
    env_answers: Path,
    state_dir: Path,
    *,
    force: bool = False,
    existing_service: str = "",
) -> tuple[int, str]:
    """Run the platform's deploy engine. Returns (exit code, plain error)."""
    common = [
        "--answers",
        str(env_answers),
        "--state-dir",
        str(state_dir),
        "--non-interactive",
    ]
    if force:
        common.append("--force")
    if sys.platform.startswith("win"):
        script = repo_root / "scripts" / "deploy.bat"
        command = windows_command(script, common)
    else:
        script = repo_root / "scripts" / "deploy.sh"
        command = ["bash", str(script), *common]
    if not script.is_file():
        return 1, f"deploy engine not found: {script}"
    try:
        completed = subprocess.run(
            command,
            env={
                **os.environ,
                "AETHER_UPGRADE_SERVICE": existing_service,
                "AETHER_SETUP_PYTHON": sys.executable,
                "AETHER_SETUP_MANAGES_UPTIME_EMAIL": "1",
            },
        )
    except OSError as exc:
        return 1, f"could not start the deploy engine: {exc}"
    return completed.returncode, ""


def deploy_failure(code: int) -> str:
    return f"Deployment stopped with exit code {code}. Nothing was changed after that point."


def check_existing_service(get, service_id: str, desired: Mapping[str, str]) -> None:
    """Verify operator cutover before the deploy engines mutate a service."""
    service_path = f"/services/{quote(service_id, safe='')}"
    service = get(service_path)
    details = service["serviceDetails"]
    if details["runtime"] != "docker":
        raise ValueError("Switch the existing service to Docker as described in DEPLOYMENT.md.")
    commands = details["envSpecificDetails"]
    if (
        (commands.get("dockerfilePath") or DOCKERFILE_PATH) not in {DOCKERFILE_PATH, "Dockerfile"}
        or (commands.get("dockerContext") or ".") not in {".", "./"}
        or commands.get("dockerCommand")
        or commands.get("registryCredential")
        or commands.get("preDeployCommand")
        or details.get("preDeployCommand")
        or details.get("disk")
        or details.get("numInstances", 1) != 1
        or details.get("autoscaling")
        or service.get("buildSourceId")
        or service.get("rootDir") not in {None, "", ".", "./"}
    ):
        raise ValueError("Existing service has unreviewed build or storage settings.")

    remote = get(f"{service_path}/env-vars?limit=100")
    if not isinstance(remote, list) or len(remote) >= 100:
        raise ValueError("Could not verify all existing environment variables.")
    values = {row["envVar"]["key"]: row["envVar"]["value"] for row in remote}
    if (
        set(values)
        - set(BOOTSTRAP_KEYS)
        - {
            "PYTHON_VERSION",
            "NODE_VERSION",
            "AETHER_PUBLIC_URL",
            "AETHER_SETUP_EMBEDDING_MODEL",
            "AETHER_SETUP_EMBEDDING_CUSTOM_MODEL",
            "AETHER_EMBEDDING_CUSTOM_URL",
        }
    ):
        raise ValueError("Existing service has unreviewed environment variables.")
    for key in ("DATABASE_URL", "AETHER_VAULT_REQUEST_SIGNING_KEY"):
        if not values.get(key) or values[key] != desired.get(key):
            raise ValueError("Use the operator cutover procedure to change database or signer.")

    if get(f"{service_path}/secret-files?limit=1") != []:
        raise ValueError("Existing service has secret files.")

    query = urlencode({"ownerId": service["ownerId"], "limit": 100})
    groups = get(f"/env-groups?{query}")
    if not isinstance(groups, list) or len(groups) >= 100:
        raise ValueError("Could not verify all environment groups.")
    if any(link["id"] == service_id for group in groups for link in group["serviceLinks"]):
        raise ValueError("Existing service has a linked environment group.")


def _preflight(service_id: str) -> None:
    base = os.environ.get("AETHER_RENDER_API", "https://api.render.com/v1").rstrip("/")
    headers = {"Authorization": f"Bearer {os.environ['RENDER_API_KEY']}"}

    with httpx.Client(base_url=base, headers=headers, timeout=30, trust_env=False) as client:

        def get(path: str):
            return client.get(path).raise_for_status().json()

        check_existing_service(get, service_id, os.environ)


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError
        _preflight(sys.argv[1])
    except (httpx.HTTPError, KeyError, OSError, TypeError, ValueError):
        sys.exit("Could not verify the existing service. Follow DEPLOYMENT.md.")
