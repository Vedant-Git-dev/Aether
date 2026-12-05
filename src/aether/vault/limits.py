"""The bounded token bucket every rate-limited entry point shares.

One shape for the pairing handshake, the panel's own sign-in attempts and
the credential routes: ``rate`` per minute with a ``burst`` ceiling, keyed
by whatever identifies the caller (a vault id, a session hash, a bearer
hash). The state is bounded, so a caller cannot grow it without limit, and
every caller supplies its own clock.
"""

from __future__ import annotations

from collections.abc import Callable

MAX_BUCKETS = 4096


class Buckets:
    """A bounded token bucket: ``rate`` per minute with a ``burst`` ceiling."""

    def __init__(self, rate: int, burst: int, clock: Callable[[], float]) -> None:
        self._rate = rate / 60.0
        self._burst = float(burst)
        self._clock = clock
        self._state: dict[bytes, tuple[float, float]] = {}

    def take(self, key: bytes) -> bool:
        now = self._clock()
        tokens, stamp = self._state.get(key, (self._burst, now))
        tokens = min(self._burst, tokens + (now - stamp) * self._rate)
        if len(self._state) >= MAX_BUCKETS and key not in self._state:
            self._state = {
                item: (value + (now - age) * self._rate, now)
                for item, (value, age) in self._state.items()
                if value + (now - age) * self._rate < self._burst
            }
            if len(self._state) >= MAX_BUCKETS:
                self._state.clear()
        if tokens < 1:
            self._state[key] = (tokens, now)
            return False
        self._state[key] = (tokens - 1, now)
        return True
