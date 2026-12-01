"""The panel chat transcript, encrypted at rest.

The authenticated socket is covered with the vault panel ingress: it accepts a
one-use ticket bound to a live panel session, so these tests only exercise the
persisted history the agent and the panel share.
"""

from __future__ import annotations

import pytest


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
