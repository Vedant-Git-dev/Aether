from __future__ import annotations

import io
import subprocess

import pytest

from aether.setup import update
from aether.setup.cli import main
from aether.setup.plan import SetupPlan, write_answers, write_secrets

CURRENT = "a" * 40
LATEST = "b" * 40
SERVICE = "/services/srv-test"


def test_latest_stable_tag_is_numeric_and_uses_the_annotated_tag_commit(tmp_path, monkeypatch):
    refs = (
        f"{CURRENT}\trefs/tags/v0.9.0\n"
        f"{CURRENT}\trefs/tags/v0.10.1\n"
        f"{LATEST}\trefs/tags/v0.10.1^{{}}\n"
        f"{CURRENT}\trefs/tags/v1.0.0-rc.1\n"
    )
    monkeypatch.setattr(update, "_git", lambda *args: subprocess.CompletedProcess(args, 0, refs))

    assert update.latest_release(tmp_path) == update.Release("0.10.1", LATEST)


@pytest.fixture
def saved_install(tmp_path):
    write_answers(tmp_path / "answers.toml", SetupPlan(setup_target="render"))
    write_secrets(tmp_path / "secrets.env", {"RENDER_API_KEY": "test-key", "AETHER_TOKEN": "saved"})
    (tmp_path / "state.env").write_text("SERVICE_ID=srv-test\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("current", [CURRENT, LATEST])
@pytest.mark.parametrize(
    "source", ["https://github.com/Vedant-Git-dev/Aether.git", "https://github.com/test/aether"]
)
def test_installer_updates_render_in_place_or_reports_latest(
    saved_install, monkeypatch, current, source
):
    monkeypatch.setattr(update, "latest_release", lambda root: update.Release("0.10.1", LATEST))
    monkeypatch.setattr(update, "_has_commit", lambda root, sha: True)
    monkeypatch.setattr(
        update, "_git", lambda *args: subprocess.CompletedProcess(args, 0, "false\n")
    )
    monkeypatch.setattr(update, "_ancestor", lambda root, older, newer: older == CURRENT)
    monkeypatch.delenv("RENDER_API_KEY", raising=False)
    calls = []

    def render(key, method, path, body=None):
        assert key == "test-key"
        calls.append((method, path, body))
        return {
            ("GET", SERVICE): {
                "id": "srv-test",
                "repo": source,
                "autoDeploy": "yes",
            },
            ("GET", f"{SERVICE}/deploys?limit=1"): [],
            ("GET", f"{SERVICE}/deploys?status=live&limit=1"): [
                {"deploy": {"status": "live", "commit": {"id": current}}}
            ],
            ("PATCH", SERVICE): {},
            ("POST", f"{SERVICE}/deploys"): {"id": "dep-release", "status": "live"},
        }[method, path]

    monkeypatch.setattr(update, "render_request", render)
    saved = (saved_install / "secrets.env").read_bytes()
    stream = io.StringIO()

    assert main(["--state-dir", str(saved_install)], stream=stream) == 0

    assert ("PATCH", SERVICE, {"autoDeployTrigger": "off"}) in calls
    source_change = (
        "PATCH",
        SERVICE,
        {
            "repo": "https://github.com/Vedant-Git-dev/Aether",
            "branch": "main",
            "autoDeployTrigger": "off",
        },
    )
    assert (source_change in calls) == (source == "https://github.com/test/aether")
    writes = [call for call in calls if call[0] == "POST"]
    if current == LATEST:
        assert not writes
        assert "already on the latest version (0.10.1)" in stream.getvalue()
    else:
        assert writes == [("POST", f"{SERVICE}/deploys", {"commitId": LATEST})]
        assert "0.10.1 is live" in stream.getvalue()
    assert (saved_install / "secrets.env").read_bytes() == saved


def test_checkout_ahead_of_release_is_never_downgraded(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "_ancestor", lambda root, older, newer: older == LATEST)
    messages = []

    assert not update._needs_update(
        tmp_path, CURRENT, update.Release("0.10.1", LATEST), messages.append
    )
    assert "ahead of the latest release (0.10.1)" in messages[0]
