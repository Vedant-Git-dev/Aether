"""Opt-in Gemini exercise with synthetic messages and an empty disposable database."""

import asyncio
import logging
import os
import sys

from test_introduction import chat
from test_memory_control import _world

from aether.llm.gemini_provider import GeminiProvider
from aether.memory.db import create_pool, run_migrations


async def exercise():
    logging.disable(logging.CRITICAL)
    keys = [os.environ[k] for k in ("GEMINI_API_KEY", "G1", "G2", "G3", "G4") if os.getenv(k)]
    if not keys:
        raise SystemExit("Export a Gemini test key first.")
    alternate = "--alternate" in sys.argv
    work, help_with, details = (
        (
            "music",
            "recitals",
            "I teach music at a school and could use a hand organizing recitals. Keep answers brief.",
        )
        if alternate
        else (
            "pottery",
            "bookings",
            "I run a pottery studio and mostly need help with workshop bookings. Short replies please.",
        )
    )
    pool = await create_pool("postgresql://localhost/aether_scratch_intro_live")
    try:
        await run_migrations(pool)
        if await pool.fetchval("SELECT count(*) FROM workspace_files"):
            raise SystemExit("Use a fresh scratch database.")
        world = await _world(pool)
        for n, text in enumerate(
            (
                "Hey, good to meet you!",
                "Most people call me Zuri, that's what I'd like you to use too.",
                "I'm running for a train, could we pick this up another day?",
                "Can we finish my personal setup now?",
                details,
                "What do you call me and what kind of work do I do? Answer from my profile only.",
            ),
            1,
        ):
            model = GeminiProvider.build(keys[(n - 1) % len(keys)], "gemini-3.5-flash-lite")
            ws, _, send = await chat(pool, planner=model, world=world, provider=model)
            replies = await send(n, text)
            print(n, " | ".join(replies))
            profile = [entry.text for entry in await ws.profile()]
            if n == 1:
                assert replies[0].count("?") == 1
            if n in (2, 3, 4):
                assert profile == ["Name: Zuri"]
            if n >= 5:
                fields = dict(line.split(": ", 1) for line in profile)
                assert len(fields) == len(profile) and not await ws.needs_bootstrap()
                assert fields["Name"] == "Zuri" and help_with in fields["Focus"]
                assert fields["Tone"] and work in (fields.get("Occupation", "") + fields["Focus"])
                assert all(value in details for key, value in fields.items() if key != "Name")
            if n == 6:
                assert len(replies) == 1 and "Zuri" in replies[0] and work in replies[0].lower()
            await model.client.aio.aclose()
        print("Passed: restart, pause, natural resume, combined answer, no repeated setup.")
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(exercise())
