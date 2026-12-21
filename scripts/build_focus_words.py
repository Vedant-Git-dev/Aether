"""Rebuild the local word fingerprints from two public files (not needed at runtime).

Download model.safetensors and tokenizer.json from
https://huggingface.co/minishlab/potion-base-8M/tree/bf8b056651a2c21b8d2565580b8569da283cab23
then run `python scripts/build_focus_words.py DIRECTORY` from the repository root.
"""

import hashlib
import json
import sys
from pathlib import Path

import numpy as np


def checked(name, digest):
    data = (Path(sys.argv[1]) / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected input version: {name}")
    return data


def build():
    data = checked(
        "model.safetensors", "f65d0f325faadc1e121c319e2faa41170d3fa07d8c89abd48ca5358d9a223de2"
    )
    tokenizer = checked(
        "tokenizer.json", "e67e803f624fb4d67dea1c730d06e1067e1b14d830e2c2202569e3ef0f70bb50"
    )
    vocab = json.loads(tokenizer)["model"]["vocab"]
    # This pinned safetensors file contains one little-endian float matrix.
    offset = 8 + int.from_bytes(data[:8], "little")
    matrix = np.frombuffer(data, dtype="<f4", offset=offset).reshape(len(vocab), 256)
    words = sorted(w for w in vocab if w.isascii() and w.isalpha() and len(w) >= 3)
    table = np.empty(len(words), dtype=[("word", f"S{max(map(len, words))}"), ("bits", "V32")])
    table["word"] = words
    table["bits"] = np.packbits(matrix[[vocab[w] for w in words]] > 0, axis=1).view("V32").ravel()
    np.save("src/aether/memory/focus_words.npy", table, allow_pickle=False)


if __name__ == "__main__":
    build()
