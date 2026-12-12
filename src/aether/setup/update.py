"""Update existing installations to the latest published GitHub release."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .panel import build_panel

_UPSTREAM = "https://github.com/Vedant-Git-dev/Aether"
_LATEST = "https://api.github.com/repos/Vedant-Git-dev/Aether/releases/latest"
_SHA = re.compile(r"[0-9a-f]{40}")
_WORKING = {
    "created",
    "queued",
    "build_in_progress",
    "pre_deploy_in_progress",
    "update_in_progress",
}


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class Release:
    version: str
    commit: str

    @property
    def ref(self) -> str:
        return f"refs/tags/v{self.version}"


def _git(
    root: Path, *args: str, accepted: tuple[int, ...] = (0,)
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=180
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"Could not run Git for the release update. {exc}") from exc
    if result.returncode not in accepted:
        raise UpdateError(f"Git could not {args[0]} while checking the Aether release.")
    return result


def latest_release(root: Path) -> Release:
    try:
        with urlopen(_LATEST, timeout=30) as response:
            release = json.load(response)
    except (OSError, ValueError) as exc:
        raise UpdateError("Could not check the latest GitHub release. Try again later.") from exc
    tag = release.get("tag_name") if isinstance(release, dict) else None
    if (
        not isinstance(tag, str)
        or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag)
        or release.get("draft")
        or release.get("prerelease")
    ):
        raise UpdateError("GitHub did not return a stable Aether release.")
    ref = f"refs/tags/{tag}"
    tags = _git(root, "ls-remote", "--tags", "--", _UPSTREAM, ref, ref + "^{}").stdout
    refs = {}
    for line in tags.splitlines():
        sha, _, name = line.partition("\t")
        if _SHA.fullmatch(sha):
            refs[name] = sha
    commit = refs.get(ref + "^{}") or refs.get(ref)
    if not commit:
        raise UpdateError(f"Could not find the published Aether tag {tag}.")
    return Release(tag[1:], commit)


def _has_commit(root: Path, sha: str) -> bool:
    return _git(root, "cat-file", "-e", f"{sha}^{{commit}}", accepted=(0, 1, 128)).returncode == 0


def _ancestor(root: Path, older: str, newer: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", older, newer, accepted=(0, 1)).returncode == 0


def _needs_update(root: Path, current: str, release: Release, out: Callable[[str], None]) -> bool:
    if current == release.commit:
        out(f"Aether is already on the latest version ({release.version}).")
    elif _ancestor(root, current, release.commit):
        return True
    elif _ancestor(root, release.commit, current):
        out(f"This Aether installation is ahead of the latest release ({release.version}).")
    else:
        raise UpdateError(f"This installation has diverged from Aether {release.version}.")
    return False


def update_local(
    root: Path, state: Path, python: str, *, dry_run: bool, out: Callable[[str], None]
) -> None:
    checkout = _git(root, "rev-parse", "--show-toplevel").stdout.strip()
    if Path(checkout).resolve() != root.resolve():
        raise UpdateError("Run the installer from an Aether Git checkout.")
    release = latest_release(root)
    current = _git(root, "rev-parse", "HEAD").stdout.strip()
    pending = state / "local-update-pending"
    if dry_run:
        if current == release.commit and not pending.exists():
            _needs_update(root, current, release, out)
        else:
            out(f"Dry run. Latest available Aether release is {release.version}.")
        return
    if current != release.commit or not pending.exists():
        if not _has_commit(root, release.commit):
            _git(root, "fetch", "--no-tags", _UPSTREAM, release.ref)
        if not _needs_update(root, current, release, out):
            return
        if _git(root, "status", "--porcelain", "--untracked-files=no").stdout:
            raise UpdateError("Save your tracked checkout changes before updating Aether.")
        # Import the release tag so the package build also uses the release version.
        _git(root, "fetch", "--no-tags", _UPSTREAM, f"{release.ref}:{release.ref}")
        if _git(root, "rev-parse", f"{release.ref}^{{commit}}").stdout.strip() != release.commit:
            raise UpdateError("The release tag changed during the check. Rerun setup.")
        pending.touch()
        _git(root, "merge", "--ff-only", release.commit)
    out(f"Installing Aether {release.version}...")
    if error := build_panel(root, refresh=True):
        raise UpdateError(error)
    try:
        subprocess.run([python, "-m", "pip", "install", "-e", "."], cwd=root, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise UpdateError(
            "The Python update failed. Activate Aether's environment and rerun setup."
        ) from exc
    pending.unlink(missing_ok=True)
    out(f"Aether was updated to {release.version}. Restart Aether to run this version.")


def render_request(key: str, method: str, path: str, body: dict | None = None):
    request = Request(
        f"https://api.render.com/v1{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as exc:
        raise UpdateError(
            f"Render returned HTTP {exc.code} while trying to update Aether."
        ) from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise UpdateError("Could not read the update response from Render.") from exc


def _needs_render_update(
    root: Path, current: str, release: Release, out: Callable[[str], None]
) -> bool:
    if current == release.commit:
        return _needs_update(root, current, release, out)
    if not _SHA.fullmatch(current):
        raise UpdateError("Render could not identify the commit currently running.")
    if (
        all(_has_commit(root, sha) for sha in (current, release.commit))
        and _git(root, "rev-parse", "--is-shallow-repository").stdout.strip() == "false"
    ):
        return _needs_update(root, current, release, out)
    with tempfile.TemporaryDirectory(prefix="aether-release-") as directory:
        history = Path(directory)
        _git(history, "init", "--bare")
        _git(history, "fetch", "--no-tags", _UPSTREAM, current, release.commit)
        return _needs_update(history, current, release, out)


def _wait_for_deploy(
    key: str, path: str, deploy: dict, release: Release, out: Callable[[str], None]
) -> None:
    deploy_id = deploy.get("id", "")
    if not re.fullmatch(r"dep-[a-zA-Z0-9]+", deploy_id):
        raise UpdateError("Render did not return a deployment ID. Check its Deploys page.")
    out(f"Waiting for Render to deploy Aether {release.version}...")
    deadline = time.monotonic() + 1200
    while deploy["status"] in _WORKING and time.monotonic() < deadline:
        time.sleep(10)
        deploy = render_request(key, "GET", f"{path}/deploys/{deploy_id}")
    status = deploy["status"]
    if status in _WORKING:
        raise UpdateError("Render is still deploying. Rerun setup to check its status.")
    if status != "live":
        raise UpdateError(
            f"The Aether {release.version} deployment failed. Check Render's Deploys page."
        )
    out(f"Aether {release.version} is live on Render.")


def update_render(
    root: Path,
    key: str,
    name: str,
    service_id: str,
    *,
    dry_run: bool,
    out: Callable[[str], None],
) -> bool:
    """Update the existing service. Return False when initial setup needs resuming."""
    if not key:
        raise UpdateError("Set RENDER_API_KEY to update this service from setup.")
    if re.fullmatch(r"srv-[a-zA-Z0-9]+", service_id):
        # Use the saved ID so a renamed service still updates in place.
        service = render_request(key, "GET", f"/services/{service_id}")
    else:
        query = urlencode({"name": name, "limit": 20})
        services = render_request(key, "GET", f"/services?{query}")
        matches = [row["service"] for row in services if row["service"]["name"] == name]
        if not matches:
            return False
        if len(matches) != 1:
            raise UpdateError("More than one Render service matches the saved name.")
        service = matches[0]
    service_id = service.get("id", "")
    if not re.fullmatch(r"srv-[a-zA-Z0-9]+", service_id):
        raise UpdateError("Render did not return a valid service ID.")
    path = f"/services/{service_id}"
    repo = service.get("repo") or ""
    if not repo:
        raise UpdateError("Could not read the Render service's source settings.")
    relink = repo.rstrip("/").removesuffix(".git").lower() != _UPSTREAM.lower()
    release = latest_release(root)
    latest = render_request(key, "GET", f"{path}/deploys?limit=1")
    if latest and latest[0]["deploy"]["status"] in _WORKING:
        deploy = latest[0]["deploy"]
        if not dry_run and (deploy.get("commit") or {}).get("id") == release.commit:
            _wait_for_deploy(key, path, deploy, release, out)
            return True
        raise UpdateError(
            "A Render deployment is already in progress. Rerun setup after it finishes."
        )
    live = render_request(key, "GET", f"{path}/deploys?status=live&limit=1")
    needs_update = True
    if live:
        current = (live[0]["deploy"].get("commit") or {}).get("id", "")
        needs_update = _needs_render_update(root, current, release, out)
        if not needs_update and current != release.commit:
            return True
    if service.get("autoDeployTrigger", service.get("autoDeploy")) not in {"off", "no"}:
        if dry_run:
            out("Dry run. Setup would turn off automatic Render deploys.")
        else:
            render_request(key, "PATCH", path, {"autoDeployTrigger": "off"})
            out("Automatic Render deploys are off.")
    if relink and not dry_run:
        render_request(
            key, "PATCH", path, {"repo": _UPSTREAM, "branch": "main", "autoDeployTrigger": "off"}
        )
    if not needs_update:
        return True
    if dry_run:
        out(f"Dry run. Setup would deploy Aether {release.version} to Render.")
        return True
    deploy = render_request(key, "POST", f"{path}/deploys", {"commitId": release.commit})
    _wait_for_deploy(key, path, deploy, release, out)
    return True
