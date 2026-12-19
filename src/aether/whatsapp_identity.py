"""Exact WhatsApp identities. A number without an explicit country prefix is not a lookup."""

import re


def phone(value: str) -> str:
    value = re.sub(r"[ ().-]", "", value.strip())
    return value if re.fullmatch(r"\+[1-9][0-9]{6,14}", value) else ""


def direct(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{6,14}@s\.whatsapp\.net|[1-9][0-9]{0,19}@lid", value))


def number(jid: str) -> str:
    return "+" + jid.split("@")[0] if direct(jid) and jid.endswith("@s.whatsapp.net") else ""


def contact(value: str) -> str:
    value = value.strip()
    return phone(value) or number(value) or (value if direct(value) else "")
