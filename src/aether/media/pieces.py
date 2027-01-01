"""Versioned originals: small and legacy rows use one envelope, large files a sealed manifest."""

from ..memory import storage
from ..memory.crypto import CryptoError

PIECE = 1024 * 1024


async def seal_original(conn, cipher, mid, data):
    if len(data) <= PIECE:
        return cipher.encrypt_bytes(data, f"media:bytes_enc:{mid}")
    for i, offset in enumerate(range(0, len(data), PIECE)):
        sealed = cipher.encrypt_bytes(data[offset : offset + PIECE], f"media_pieces:{mid}:{i}")
        await storage.save_media_piece(conn, mid, i, sealed)
    return cipher.encrypt_json({"size": len(data), "piece": PIECE}, f"media:manifest:{mid}")


async def blocks(conn, cipher, mid, row, start=0, stop=None):
    size = row["size"]
    stop = size if stop is None else stop
    if not 0 <= start < stop <= size:
        raise CryptoError("Invalid media interval")
    if size <= PIECE or len(row["bytes_enc"]) >= size:
        data = cipher.decrypt_bytes(row["bytes_enc"], f"media:bytes_enc:{mid}")
        if len(data) != size:
            raise CryptoError("Incomplete file")
        yield data[start:stop]
        return
    manifest = cipher.decrypt_json(row["bytes_enc"], f"media:manifest:{mid}")
    if manifest != {"size": size, "piece": PIECE}:
        raise CryptoError("Invalid media manifest")
    for i in range(start // PIECE, (stop - 1) // PIECE + 1):
        encrypted = await storage.media_piece(conn, mid, i)
        if not encrypted:
            raise CryptoError("Incomplete media")
        data = cipher.decrypt_bytes(encrypted, f"media_pieces:{mid}:{i}")
        offset = i * PIECE
        if len(data) != min(PIECE, size - offset):
            raise CryptoError("Incomplete media block")
        yield data[max(0, start - offset) : stop - offset]


async def read_bytes(conn, cipher, mid, row):
    return b"".join([chunk async for chunk in blocks(conn, cipher, mid, row)])
