"""Connected app transcript and retired browser entry point."""

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from aether.config import Settings


@pytest.mark.integration
async def test_chat_history_round_trips_encrypted(db) -> None:
    from aether.chat.ws import ChatHistory
    from aether.memory.crypto import Cipher, generate_key_b64

    history = ChatHistory(db, Cipher.from_b64(generate_key_b64()))
    await history.append("web", "in", "hello there")
    await history.append("web", "out", "hi right back")

    rows = await history.recent()
    assert [r["direction"] for r in rows] == ["in", "out"]
    assert [r["text"] for r in rows] == ["hello there", "hi right back"]
    assert [r["surface"] for r in rows] == ["web", "web"]

    # on disk: ciphertext
    raw = await db.fetchval("SELECT payload_enc FROM chat_messages WHERE id = 1")
    assert b"hello there" not in raw

    # a row this key can't decrypt is skipped, not fatal
    await db.execute("UPDATE chat_messages SET payload_enc = $1 WHERE id = 2", b"garbage")
    assert [r["text"] for r in await history.recent()] == ["hello there"]


def test_no_web_chat_even_with_panel_token(tmp_path):
    from aether.main import create_app

    path = tmp_path / "isolated.yml"
    path.write_text("{}")
    app = create_app(Settings.without_env_file(api_token="secret"), str(path))
    app.state.settings = Settings.without_env_file(api_token="secret")
    with pytest.raises(WebSocketDisconnect), TestClient(app).websocket_connect("/ws?token=secret"):
        pass
