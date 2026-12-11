from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from aether.setup import installation, links
from aether.setup.plan import VAULT_DELEGATE_KEYS, SetupPlan
from aether.setup.wizard import SetupResult
from aether.vault.signing import RequestSigner


def test_request_signer_is_generated_once_and_reused():
    secrets = {}
    installation.ensure_signer(secrets)
    first = secrets["AETHER_VAULT_REQUEST_SIGNING_KEY"]
    assert RequestSigner.from_scalar(first).kid
    installation.ensure_signer(secrets)
    assert secrets == {"AETHER_VAULT_REQUEST_SIGNING_KEY": first}


def test_local_setup_starts_in_a_clean_directory_with_only_bootstrap_secrets(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv("AETHER_TOKEN", "legacy-canary")
    monkeypatch.setenv("OPENAI_API_KEY", "private-key-canary")
    monkeypatch.setenv("DATABASE_URL", "ambient-database-canary")
    pins = {key: f"test-{key}" for key in VAULT_DELEGATE_KEYS}
    for key, value in pins.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        installation.subprocess,
        "run",
        lambda *args, **kwargs: (
            calls.append((args, kwargs)) or installation.subprocess.CompletedProcess(args, 0)
        ),
    )
    monkeypatch.setattr(
        installation.subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    result = SetupResult(
        plan=SetupPlan(),
        secrets={"DATABASE_URL": "test-database", "RENDER_API_KEY": "operator-canary", **pins},
    )

    installation.start_local(tmp_path, tmp_path / "operator", result)

    assert calls[0][0][0][-1] == str(tmp_path)
    assert not {"AETHER_TOKEN", "OPENAI_API_KEY", "DATABASE_URL"} & calls[0][1]["env"].keys()
    assert not pins.keys() & calls[0][1]["env"].keys()
    serving = calls[1][1]
    assert serving["cwd"] == tmp_path / "operator" / "runtime"
    assert serving["env"]["DATABASE_URL"] == "test-database"
    assert serving["env"]["AETHER_LISTEN_HOST"] == "127.0.0.1"
    assert {key: serving["env"][key] for key in pins} == pins
    assert not {"AETHER_TOKEN", "OPENAI_API_KEY", "RENDER_API_KEY"} & serving["env"].keys()


@pytest.mark.parametrize(("matching", "interactive"), [(False, True), (True, False), (True, True)])
def test_pairing_and_browser_use_the_verified_origin(matching, interactive, monkeypatch):
    result = SetupResult(SetupPlan(), {"DATABASE_URL": "test-database"})
    installation.ensure_signer(result.secrets)
    signer = result.secrets["AETHER_VAULT_REQUEST_SIGNING_KEY"]
    kid = RequestSigner.from_scalar(signer).kid
    paths = []
    issued = []
    opened = []

    def endpoint(request):
        paths.append(request.url.path)
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200, json={"pairing_required": True, "server_kid": kid if matching else "wrong"}
        )

    async def issue(*args):
        issued.append(args)
        return {"ticket": "private-ticket-canary"}

    buffer = io.StringIO()

    def open_link(url):
        opened.append(url)
        assert url in buffer.getvalue().splitlines()
        return False

    monkeypatch.setattr(installation, "issue", issue)
    monkeypatch.setattr(links, "open_link", open_link)
    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:
        if matching:
            installation.guide_pairing(
                Console(file=buffer),
                client,
                "https://test.example",
                result,
                interactive=interactive,
            )
        else:
            with pytest.raises(installation.InstallationError, match="signer"):
                installation.guide_pairing(
                    Console(file=buffer),
                    client,
                    "https://test.example",
                    result,
                    interactive=interactive,
                )

    assert paths == ["/healthz", "/", "/api/v1/vault/status"]
    assert bool(issued) == (matching and interactive)
    assert ("private-ticket-canary" in buffer.getvalue()) == (matching and interactive)
    panel_url = "https://test.example/#/settings"
    assert opened == ([panel_url] if matching and interactive else [])
    assert (panel_url in buffer.getvalue().splitlines()) == matching
    assert signer not in buffer.getvalue()


def test_uptime_email_request_on_saved_render_deployment(tmp_path, monkeypatch):
    from hashlib import sha256

    from aether.setup import cli

    (tmp_path / "deployment-state.env").write_text(
        "SERVICE_URL=https://test.example\n", encoding="utf-8"
    )
    result = SetupResult(
        SetupPlan(setup_target="render", uptime_mode="email", alert_email="owner+test@example.org"),
        dict.fromkeys(VAULT_DELEGATE_KEYS, "configured"),
        env_answers_path=tmp_path / "answers.env",
    )
    original_client = httpx.Client
    requests = []

    def endpoint(request):
        import json

        requests.append(request.method)
        if request.method == "GET":
            assert request.url.path == "/agentic/agent-monitor/challenge"
            assert request.url.params["email"] == "owner+test@example.org"
            assert request.url.params["url"] == "https://test.example/healthz"
            return httpx.Response(
                200, json={"nonce": "face", "timestamp": 123, "difficulty": 5, "signature": "abcd"}
            )
        assert request.url.path == "/agentic/agent-monitor"
        payload = json.loads(request.content)
        assert payload["email"] == "owner+test@example.org"
        assert payload["url"] == "https://test.example/healthz"
        assert payload["signature"] == "abcd"
        proof = sha256(f"face|{payload['counter']}".encode()).digest()
        assert proof[0] < 8
        return httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(
        cli.httpx,
        "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(endpoint), **kwargs),
    )
    monkeypatch.setattr(cli.installation, "guide_pairing", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.installation, "finish_model_setup", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "deploy_engine", lambda *args, **kwargs: pytest.fail("redeployed"))

    buffer = io.StringIO()
    assert (
        cli._launch(
            Console(file=buffer, width=120),
            result,
            tmp_path,
            tmp_path,
            interactive=False,
            force=False,
        )
        == 0
    )
    assert requests == ["GET", "POST"]
    assert "Check your inbox for the activation link." in buffer.getvalue()


def test_first_render_launch_returns_after_pairing_guidance_without_a_worker(tmp_path, monkeypatch):
    from aether.setup import cli

    (tmp_path / "deployment-state.env").write_text("SERVICE_URL=https://test.example\n")
    monkeypatch.setattr(cli.installation, "guide_pairing", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.cloudflare, "configure", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        cli.installation, "finish_model_setup", lambda *args, **kwargs: pytest.fail("waited")
    )
    result = SetupResult(
        SetupPlan(setup_target="render"), env_answers_path=tmp_path / "answers.env"
    )
    buffer = io.StringIO()
    assert (
        cli._launch(Console(file=buffer), result, tmp_path, tmp_path, force=False, interactive=True)
        == 3
    )
    assert "configure Cloudflare" in buffer.getvalue()


def test_failed_uptime_request_prints_a_prefilled_browser_link():
    from aether.setup.uptime import guide_activation

    buffer = io.StringIO()
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as client:
        guide_activation(Console(file=buffer), client, "https://test.example", "owner@example.org")
    output = buffer.getvalue()
    assert "Could not request the UptimeRobot activation email." in output
    assert "https://uptimerobot.com/quick-start?" in output
    assert "email=owner%40example.org" in output


def test_the_wizard_imports_without_the_provider_sdks(tmp_path):
    """The launchers run `python -m aether.setup` in a venv holding only the
    setup packages, so nothing the wizard reaches may import a provider SDK.
    A blocked root stands in for that venv here, where they are installed."""
    script = tmp_path / "wizard_imports.py"
    script.write_text(
        "import sys\n"
        "BLOCKED = {'anthropic', 'openai', 'google', 'discord', 'telegram'}\n"
        "\n"
        "class Blocked:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in BLOCKED:\n"
        "            raise ImportError(f'{name} is not installed in the setup venv')\n"
        "        return None\n"
        "\n"
        "sys.meta_path.insert(0, Blocked())\n"
        "for module in ('anthropic', 'openai', 'google.genai'):\n"
        "    sys.modules.pop(module, None)\n"
        "import aether.setup.artifacts, aether.setup.catalogs, aether.setup.cli\n"
        "import aether.setup.deploy, aether.setup.installation, aether.setup.panel\n"
        "import aether.setup.plan, aether.setup.requirements, aether.setup.theme\n"
        "import aether.setup.validation, aether.setup.wizard\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, str(script)],
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
