"""Private stdio transport with no inherited credentials or untrusted diagnostics."""

import asyncio
import os
from contextlib import suppress
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from .protocol import MAX_FRAME, Frame, ProtocolError

EXECUTABLE = (
    Path(__file__).resolve().with_name("whatsapp-bridge" + (".exe" if os.name == "nt" else ""))
)


if not EXECUTABLE.is_file():
    with suppress(PackageNotFoundError):
        EXECUTABLE = Path(
            distribution("aether-agent").locate_file(
                "aether/connectors/whatsapp/" + EXECUTABLE.name
            )
        )


def installed():
    return EXECUTABLE.is_file() and os.access(EXECUTABLE, os.X_OK)


class PipeTransport:
    process: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        self.process = await asyncio.create_subprocess_exec(
            str(EXECUTABLE),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={"GOMAXPROCS": "1", "GOMEMLIMIT": "32MiB", "GOTRACEBACK": "none"},
            limit=65536,
        )

    async def exchange(self, request: Frame) -> Frame:
        child = self.process
        if child is None or not child.stdin or not child.stdout:
            raise ProtocolError
        data = request.encode()
        child.stdin.write(len(data).to_bytes(4))
        child.stdin.write(data)
        await child.stdin.drain()
        size = int.from_bytes(await child.stdout.readexactly(4))
        if not 0 < size <= MAX_FRAME:
            raise ProtocolError
        return Frame.decode(await child.stdout.readexactly(size))

    async def close(self) -> None:
        child = self.process
        if child is None:
            return
        if child.stdin:
            child.stdin.close()
        try:
            await asyncio.wait_for(child.wait(), timeout=1)
        except TimeoutError:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
            if child.stdout:
                while await child.stdout.read(65536):
                    pass
            await child.wait()
        self.process = None
