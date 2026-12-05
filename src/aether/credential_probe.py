"""The live check a pasted credential passes before it is stored.

A value is checked against the service that issued it: the bot identity
endpoints for the two chat surfaces, the model-list call for a provider key.
A mistyped token is refused before anything is written, and before the phone
is asked to approve the save.

The checks already exist for the setup wizard (``aether.setup.validation``);
this module only runs them off the event loop, because each one makes a
blocking network call. A name whose value has no cheap check — an id, or a
token only its own account can confirm — carries no probe in the catalog and
is stored as pasted; the feed reports that plainly.
"""

from __future__ import annotations

import asyncio

from .settings_catalog import CredentialSpec


async def probe_credential(spec: CredentialSpec, value: str) -> str | None:
    """None when the value passes, or one plain sentence saying why not.

    The sentence never contains the value: the wizard's checks strip it.
    """
    if not spec.probe:
        return None
    return await asyncio.to_thread(_probe, spec.probe, value)


def _probe(kind: str, value: str) -> str | None:
    from .setup import validation

    if kind == "telegram":
        return validation.telegram_token_error(value)
    if kind == "discord":
        return validation.discord_token_error(value)
    return validation.model_key_error(kind, value)
