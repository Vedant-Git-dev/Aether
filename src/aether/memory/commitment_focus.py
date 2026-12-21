"""Choose a conversational hint only from the already eligible open set."""

from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path

import numpy as np

from .commitments import Commitment
from .focus import FocusState
from .lexical import tokenize


@cache
def _vocabulary():
    # Read-only, demand paged. No owner terms are cached or sent anywhere.
    return np.load(Path(__file__).with_name("focus_words.npy"), mmap_mode="r", allow_pickle=False)


def _fingerprint(word):
    if not word.isascii() or not word.isalpha():
        return None
    table = _vocabulary()
    key = word.encode("ascii")
    pos = table["word"].searchsorted(key)
    if pos < len(table) and table["word"][pos] == key:
        return int.from_bytes(table["bits"][pos].tobytes())
    return None


def _related(text, items):
    """Conservative fallback for brief messages and single-topic labels.

    For independent 256-bit fingerprints, distance has mean 128 and standard
    deviation 8. Start three deviations below chance and tighten as the
    number of comparisons grows. Reject near ties rather than rank by urgency.
    """
    words = set(tokenize(text, stem=False))
    if not 1 <= len(words) <= 3 or len(items) > 8:
        return None
    labels = [tokenize(item.text, stem=False) for item in items]
    if any(len(label) != 1 for label in labels):
        return None
    try:
        query = [bits for word in words if (bits := _fingerprint(word)) is not None]
        if not query:
            return None
        scores = []
        for label in labels:
            bits = _fingerprint(label[0])
            # An unknown label has no supporting evidence. It cannot win,
            # and still counts toward the multiple-comparison penalty.
            scores.append(256 if bits is None else min((bits ^ q).bit_count() for q in query))
    except (OSError, ValueError, EOFError):
        return None
    best = min(scores)
    cutoff = 104 - (len(query) * len(items) - 1).bit_length()
    if best > cutoff or sum(score < best + 8 for score in scores) != 1:
        return None
    return {"summary": items[scores.index(best)].text[:200], "hint_only": True}


def commitment_focus(
    text: str,
    items: list[Commitment],
    *,
    now: datetime,
    prior: FocusState | None = None,
    quote: str = "",
    quoted: bool = False,
) -> dict | None:
    if not items:
        return None
    terms = set(tokenize(text)) | set(tokenize(quote))
    matches = [item for item in items if (words := set(tokenize(item.text))) and words <= terms]
    if not matches and not quoted:
        if (
            prior
            and prior.open_task
            and timedelta(0) <= now - prior.updated_at < timedelta(hours=24)
        ):
            task = prior.open_task
            if task.get("hint_only"):
                # A topic is not a record identity. Keep only the exact label
                # while still unique and visible; never transfer an ID or date.
                if sum(item.text == task.get("summary") for item in items) == 1:
                    return {"summary": task["summary"], "hint_only": True}
                return None
            matches = [
                item
                for item in items
                if item.id == task.get("commitment_id") and item.text[:200] == task.get("summary")
            ]
        elif prior is None:
            return _related(text, items)
    if len(matches) != 1:
        return None
    item = matches[0]
    return {
        "commitment_id": item.id,
        "summary": item.text[:200],
        "due_at": item.due_at.astimezone(UTC).isoformat() if item.due_at else None,
    }
