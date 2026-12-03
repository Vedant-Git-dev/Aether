"""Scan disposable release evidence for synthetic markers and their encodings."""

from __future__ import annotations

import argparse
import base64
import gzip
import io
import tarfile
import zipfile
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import quote_from_bytes


def representations(markers: Iterable[bytes]) -> frozenset[bytes]:
    patterns = set()
    for marker in markers:
        if not marker:
            raise ValueError("empty canary")
        hex_bytes = marker.hex().encode("ascii")
        patterns.update((marker, hex_bytes, hex_bytes.upper()))
        quoted = quote_from_bytes(marker, safe="").encode("ascii")
        patterns.add(quoted)
        patterns.add(b"".join(b"%%%02X" % byte for byte in marker))
        patterns.add(b"".join(b"%%%02x" % byte for byte in marker))
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            patterns.add(encode(marker).rstrip(b"="))
    return frozenset(patterns)


def _inspect(blob: bytes, name: str, patterns: frozenset[bytes], depth: int) -> Iterable[str]:
    if any(pattern in blob or pattern in name.encode("utf-8") for pattern in patterns):
        yield name
    if depth > 12:
        raise ValueError(f"archive nesting exceeds scan limit: {name}")
    if blob.startswith(b"\x1f\x8b"):
        yield from _inspect(gzip.decompress(blob), f"{name}!gzip", patterns, depth + 1)
    elif blob.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            for member in archive.infolist():
                if not member.is_dir():
                    label = f"{name}!{member.filename}"
                    yield from _inspect(archive.read(member), label, patterns, depth + 1)
    elif blob[257:262] == b"ustar":
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as archive:
            for member in archive:
                if member.isfile():
                    stream = archive.extractfile(member)
                    assert stream is not None
                    with stream:
                        label = f"{name}!{member.name}"
                        yield from _inspect(stream.read(), label, patterns, depth + 1)


def scan(path: Path, markers: Iterable[bytes]) -> list[str]:
    patterns = representations(markers)
    if not patterns:
        raise ValueError("no canaries specified")
    if path.is_file():
        return list(_inspect(path.read_bytes(), path.name, patterns, 0))
    if not path.is_dir():
        raise FileNotFoundError(path)
    files = sorted(file for file in path.rglob("*") if file.is_file())
    if not files:
        raise ValueError(f"no evidence files found in {path}")
    return [
        finding
        for file in files
        for finding in _inspect(file.read_bytes(), str(file.relative_to(path)), patterns, 0)
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--markers", type=Path, required=True, help="one synthetic marker per line")
    parser.add_argument("artifacts", type=Path, nargs="+")
    args = parser.parse_args()
    markers = args.markers.read_bytes().splitlines()
    matches = 0
    for artifact in args.artifacts:
        findings = scan(artifact, markers)
        print(f"{artifact.name}: {len(findings)} finding(s)")
        matches += len(findings)
    return int(matches != 0)


if __name__ == "__main__":
    raise SystemExit(main())
