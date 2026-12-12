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


def test_published_release_uses_annotated_commit_and_ignores_newer_tags(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "urlopen", lambda *a, **kw: io.BytesIO(b'{"tag_name":"v0.10.1"}'))
    refs = (
        f"{CURRENT}\trefs/tags/v0.9.0\n"
        f"{CURRENT}\trefs/tags/v0.10.1\n"
        f"{LATEST}\trefs/tags/v0.10.1^{{}}\n"
        f"{CURRENT}\trefs/tags/v1.0.0\n"
    )
    monkeypatch.setattr(update, "_git", lambda *args: subprocess.CompletedProcess(args, 0, refs))

    assert update.latest_release(tmp_path) == update.Release("0.10.1", LATEST)


@pytest.mark.parametrize("response", [b"{}", b'{"tag_name":"v1.0.0","prerelease":true}', b"bad"])
def test_invalid_release_never_falls_back_to_tags(tmp_path, monkeypatch, response):
    monkeypatch.setattr(update, "urlopen", lambda *a, **kw: io.BytesIO(response))
    with pytest.raises(update.UpdateError):
        update.latest_release(tmp_path)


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


def test_render_ahead_preserves_service_settings(saved_install, monkeypatch):
    monkeypatch.setattr(update, "latest_release", lambda root: update.Release("0.1.0", LATEST))
    monkeypatch.setattr(update, "_needs_render_update", lambda *args: False)

    def render(key, method, path, body=None):
        assert method == "GET"
        return {
            SERVICE: {
                "id": "srv-test",
                "repo": "https://github.com/test/aether",
                "autoDeploy": "yes",
            },
            f"{SERVICE}/deploys?limit=1": [],
            f"{SERVICE}/deploys?status=live&limit=1": [{"deploy": {"commit": {"id": CURRENT}}}],
        }[path]

    monkeypatch.setattr(update, "render_request", render)
    assert main(["--state-dir", str(saved_install)], stream=io.StringIO()) == 0


@pytest.mark.parametrize("ahead", [True, False])
def test_standalone_preserves_newer_or_diverged_source(tmp_path, monkeypatch, ahead):
    import os
    import shutil
    from pathlib import Path

    if os.name == "nt" or not shutil.which("bash"):
        pytest.skip("Bash installer")
    script = Path(__file__).resolve().parents[1] / "scripts/install.sh"
    state = tmp_path / "saved setup"
    (state / "source/.git").mkdir(parents=True)
    (state / "answers.toml").write_text('setup_target = "local"')
    (tmp_path / "sitecustomize.py").write_text(
        "import io, urllib.request\n"
        """urllib.request.urlopen = lambda *a, **kw: io.BytesIO(b'{"tag_name":"v0.1.0"}')\n"""
    )
    git = tmp_path / "git"
    git.write_text(f"""#!/bin/sh
case "$3 $4" in
    "remote get-url") echo https://github.com/Vedant-Git-dev/Aether.git ;;
    "rev-parse HEAD") echo {CURRENT} ;;
    "rev-parse refs/tags/"*) echo {LATEST} ;;
    "fetch --no-tags") exit 0 ;;
    "merge-base --is-ancestor") test "$5" = "{LATEST}" && exit {0 if ahead else 1} || exit 1 ;;
    *) echo "unexpected git command" >&2; exit 9 ;;
esac
""")
    git.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    result = subprocess.run(
        ["bash", "-s", "--", "--state-dir", str(state)],
        input=script.read_text(),
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == (0 if ahead else 1), result.stderr
    assert "unchanged" in result.stdout + result.stderr
    assert not (state / "runtime").exists()
    assert (state / "answers.toml").read_text() == 'setup_target = "local"'


def test_release_launcher_loads_literal_settings_without_activation(tmp_path):
    import os
    import shutil
    from pathlib import Path

    if os.name == "nt" or not shutil.which("bash"):
        pytest.skip("Bash installer")
    script = Path(__file__).resolve().parents[1] / "scripts/install.sh"
    state = tmp_path / ".aether-setup"
    command = state / "runtime/bin/aether"
    command.parent.mkdir(parents=True)
    command.write_text('#!/bin/bash\nprintf "%s\\n" "$AETHER_CONFIG" "$TEST_VALUE" "$1"\n')
    command.chmod(0o755)
    (state / "secrets.env").write_text("TEST_VALUE=a=b & $HOME\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "SHELL": "/bin/bash"}
    launcher = script.read_text().split("install_release() {", 1)[0]
    for _ in range(2):
        subprocess.run(
            ["bash", "-c", launcher + 'install_launcher "$HOME/.aether-setup"'],
            env=env,
            check=True,
        )
    assert (tmp_path / ".bashrc").read_text().count(".local/bin") == 1
    output = subprocess.check_output(
        [tmp_path / ".local/bin/aether", "two words"], env=env, text=True
    )
    assert output.splitlines() == [str(state / "config.generated.yaml"), "a=b & $HOME", "two words"]
