from __future__ import annotations

import io
import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest
from rich.console import Console

from aether.setup import cli, cloudflare, installation
from aether.setup.plan import VAULT_DELEGATE_KEYS, SetupPlan, load_answers
from aether.setup.wizard import SetupResult
from aether.vault.delegate import digest
from aether.vault.schema import b64u_encode


def test_guided_setup_pairs_signs_in_and_uploads_the_worker_then_resumes(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    operator = tmp_path / "operator"
    operator.mkdir()
    console = Console(file=io.StringIO(), width=120)
    secrets = {"DATABASE_URL": "postgresql:///scratch"}
    installation.ensure_signer(secrets)
    account = "a" * 32
    identity = {
        key: b64u_encode(bytes(size))
        for key, size in [
            ("vault", 16),
            ("device", 16),
            ("phone", 65),
            ("server", 65),
            ("manifest_digest", 32),
        ]
    } | {"epoch": 1}
    pairings = iter([None, identity, identity])
    calls = []
    prompted = []
    uploaded = {}
    verified = []
    monkeypatch.delenv("AETHER_SETUP_NO_BROWSER", raising=False)

    def choose(ui, prompt, options):
        prompted.append(options[0])
        return 0

    async def paired(*args):
        return next(pairings)

    async def verify(settings, signer, pairing):
        assert pairing == identity
        verified.append(settings)

    def run(command, *, cwd, env, **kwargs):
        assert cwd.parent == operator
        assert "DATABASE_URL" not in env
        args = command[2:]
        calls.append(args[0])
        if args[0] == "whoami":
            return (
                CompletedProcess(command, 0, json.dumps({"accounts": [{"id": account}]}))
                if "login" in calls
                else CompletedProcess(command, 1)
            )
        if args[0] == "login":
            assert args == [
                "login",
                "--scopes",
                "account:read",
                "user:read",
                "workers_scripts:write",
            ]
            return CompletedProcess(command, 0)
        config = json.loads(Path(args[2]).read_text())
        name = config["name"]
        origin = f"https://{name}.sandbox.workers.dev"
        assert config["account_id"] == account
        assert config["workers_dev"] and not config["preview_urls"]
        assert config["migrations"] == [
            {"tag": "vault-sqlite", "new_sqlite_classes": ["VaultDelegate"]}
        ]
        with Path(env["WRANGLER_OUTPUT_FILE_PATH"]).open("a") as output:
            output.write(
                json.dumps({"type": "deploy", "worker_name": name, "targets": [origin]}) + "\n"
            )
        if "--secrets-file" in args:
            assert args[-2] == "--secrets-file"
            secret_file = Path(args[-1])
            if cli.sys.platform != "win32":
                assert secret_file.stat().st_mode & 0o777 == 0o600
            uploaded.update(json.loads(secret_file.read_text()))
        return CompletedProcess(command, 0)

    monkeypatch.setattr(cloudflare, "select_one", choose)
    monkeypatch.setattr(cloudflare, "_paired", paired)
    monkeypatch.setattr(cloudflare, "_verify", verify)
    monkeypatch.setattr(cloudflare.shutil, "which", lambda name: name)
    wrangler = tmp_path / "checkout" / "companion" / "vault-delegate"
    entry = wrangler / "node_modules" / "wrangler" / "bin" / "wrangler.js"
    entry.parent.mkdir(parents=True)
    entry.touch()
    (wrangler / "wrangler.toml").write_bytes(
        (root / "companion" / "vault-delegate" / "wrangler.toml").read_bytes()
    )
    monkeypatch.setattr(cloudflare.subprocess, "run", run)
    backend = "https://backend.example"
    settings = cloudflare.configure(console, wrangler.parents[1], operator, backend, secrets)

    assert prompted == ["Create a Worker on Workers Free", "Check pairing"]
    assert calls == ["whoami", "login", "whoami", "deploy", "deploy"]
    assert set(uploaded) == {"INSTALLATION", "SIGNER_PRIVATE", "RECIPIENT_PRIVATE"}
    assert json.loads(uploaded["INSTALLATION"]) == {
        key: identity[key] for key in ("vault", "device", "phone", "server")
    } | dict(
        zip(("audience", "delegate_signer", "delegate_recipient"), verified[0], strict=True)
    ) | {"backend": backend}
    assert settings == dict(zip(VAULT_DELEGATE_KEYS, verified[0], strict=True))
    assert {path.name for path in operator.iterdir()} == {
        cloudflare.pending_path(operator).name,
        "cloudflare-worker.json",
    }
    console_output = console.file.getvalue()
    assert "Sign in to your Cloudflare account in the browser" in console_output
    assert all(uploaded[key] not in console_output for key in uploaded)
    assert cloudflare.configure(console, root, operator, backend, secrets) == settings
    assert len(calls) == 5
    assert verified == [verified[0], verified[0]]


@pytest.mark.parametrize("target", ["local", "render"])
def test_launch_applies_verified_worker_and_displays_fingerprint(tmp_path, monkeypatch, target):
    backend = "https://backend.example"
    worker = ("https://worker.example", b64u_encode(bytes(65)), b64u_encode(bytes(32)))
    settings = dict(zip(VAULT_DELEGATE_KEYS, worker, strict=True))
    result = SetupResult(
        SetupPlan(setup_target=target, public_origin=backend),
        env_answers_path=tmp_path / "answers.env",
    )
    console = Console(file=io.StringIO(), width=120)
    first, restarted = Mock(), Mock()
    for process in (first, restarted):
        process.wait.return_value = 0
        process.poll.return_value = 0
    calls = []

    def pairing(*args, **kwargs):
        calls.append("pair")

    def configure(*args):
        assert calls[-1] == "pair"
        calls.append("worker")
        cloudflare.pending_path(tmp_path).touch()
        return settings

    def start(*args):
        calls.append("start")
        if calls == ["start"]:
            assert not result.secrets
            return first
        assert result.secrets == settings
        return restarted

    def deploy(root, path, state_dir, *, force, existing_service):
        assert not existing_service
        calls.append("deploy")
        assert force
        assert load_answers(state_dir / "deployment.env")[1] == settings
        return 0, ""

    (tmp_path / "deployment-state.env").write_text(f"SERVICE_URL={backend}\n")
    monkeypatch.setattr(installation, "guide_pairing", pairing)
    monkeypatch.setattr(installation, "start_local", start)
    monkeypatch.setattr(installation, "wait_local", lambda *args: None)
    monkeypatch.setattr(installation, "finish_model_setup", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "build_panel", lambda root: None)
    monkeypatch.setattr(cli, "deploy_engine", deploy)
    monkeypatch.setattr(cloudflare, "configure", configure)

    assert cli._launch(console, result, tmp_path, tmp_path, force=False, interactive=True) == 0
    assert calls == (
        ["start", "pair", "worker", "start"] if target == "local" else ["pair", "worker", "deploy"]
    )
    assert first.terminate.called == (target == "local")
    assert not cloudflare.pending_path(tmp_path).exists()
    assert load_answers(tmp_path / "deployment.env")[1] == settings
    assert digest(list(worker)) in console.file.getvalue()
