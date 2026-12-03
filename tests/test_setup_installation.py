from __future__ import annotations

import io

import httpx
import pytest
from rich.console import Console

from aether.setup import installation, links
from aether.setup.plan import SetupPlan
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
        secrets={"DATABASE_URL": "test-database", "RENDER_API_KEY": "operator-canary"},
    )

    installation.start_local(tmp_path, tmp_path / "operator", result)

    assert calls[0][0][0][-1] == str(tmp_path)
    assert not {"AETHER_TOKEN", "OPENAI_API_KEY", "DATABASE_URL"} & calls[0][1]["env"].keys()
    serving = calls[1][1]
    assert serving["cwd"] == tmp_path / "operator" / "runtime"
    assert serving["env"]["DATABASE_URL"] == "test-database"
    assert serving["env"]["AETHER_LISTEN_HOST"] == "127.0.0.1"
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
