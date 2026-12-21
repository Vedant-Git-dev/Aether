"""Owner controls are independent of provider and application settings.

Only the migration may create the singleton. A missing or unreadable row is
not an installation with default permissions. Revision zero preserves the
old installation's existing features; it grants no new collection rights.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from pydantic import BaseModel, ConfigDict


class MemoryPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    recent: bool
    history: bool
    personalization: bool
    connected: bool
    private: bool

    @property
    def restricted(self):
        return self.private or not (
            self.recent and self.history and self.personalization and self.connected
        )


LEGACY = MemoryPreferences(
    recent=True, history=True, personalization=True, connected=True, private=False
)
_revision: ContextVar[int | None] = ContextVar("memory_revision", default=None)


def revision():
    return _revision.get()


@contextmanager
def at_revision(value):
    token = _revision.set(value)
    try:
        yield
    finally:
        _revision.reset(token)
