"""Compile the existing Contacts rules into exact, account-bound permissions."""

import hashlib
import re
from dataclasses import dataclass

from ...whatsapp_identity import direct, number, phone
from .protocol import Binding, Conversation, Directory, Group, ProtocolError, Scope


def group_key(account: str, jid: str) -> str:
    return "group-" + hashlib.sha256(f"{account}/{jid}".encode()).hexdigest()[:32]


def group_title(group: Group) -> str:
    return re.sub(r"[^\w .'-]", "", group.name).strip()[:60] or "Group"


def group_label(account: str, group: Group) -> str:
    return f"{group_title(group)} · {group_key(account, group.jid)[-6:]}"


def rules(contacts):
    return {
        r.handle
        for r in [*contacts.allowlist, *contacts.whatsapp.allowlist]
        if r.platform == "whatsapp" or (r.platform == "*" and phone(r.handle))
    }


@dataclass(frozen=True)
class Peer:
    jid: str
    established: bool = False


def verified(directory: Directory) -> dict[str, Peer]:
    peers = {}
    for tel, aliases in directory.aliases.items():
        if not phone(tel) or tel != phone(tel) or len(aliases) > 2:
            raise ProtocolError
        jid = tel[1:] + "@s.whatsapp.net"
        if jid not in aliases:
            raise ProtocolError
        for alias in aliases:
            if not direct(alias) or (number(alias) and alias != jid) or alias in peers:
                raise ProtocolError
            peers[alias] = Peer(jid)
    return peers


def snapshot(binding: Binding, contacts, directory: Directory) -> Scope:
    if directory.account != binding.account:
        raise ProtocolError
    personal = binding.mode == "personal"
    if personal and not binding.confirmed:
        raise ProtocolError
    filtering = personal and (contacts.whatsapp.mode or contacts.mode) == "enforce"
    entries = rules(contacts)
    numbers = {phone(h) or number(h) for h in entries} - {""}
    peers = verified(directory)
    allowed = {
        alias
        for alias, peer in peers.items()
        if peer.jid != binding.account and (number(peer.jid) in numbers or alias in entries)
    }
    allowed.update(peer.jid for alias, peer in peers.items() if alias in allowed)
    for handle in directory.handles:
        if not direct(handle) or not handle.endswith("@lid"):
            raise ProtocolError
        if handle in entries and (handle not in peers or peers[handle].jid != binding.account):
            allowed.add(handle)
    if not personal:
        allowed.update(alias for alias, peer in peers.items() if peer.jid == binding.owner)
    groups = {
        g.jid
        for g in directory.groups
        if not filtering or group_key(binding.account, g.jid) in entries
    }
    return Scope(
        owner=binding.owner,
        account=binding.account,
        mode=binding.mode,
        filtering=filtering,
        direct=sorted(allowed),
        groups=sorted(groups),
    )


@dataclass
class Access:
    scope: Scope
    generation: int
    permission: int
    active: bool = True

    def allows(self, conversation: Conversation, generation: int, permission: int) -> bool:
        if (
            not self.active
            or generation != self.generation
            or permission != self.permission
            or conversation.account != self.scope.account
        ):
            return False
        chat = conversation.chat
        if conversation.chat_type == "group":
            return chat in self.scope.groups
        return (
            conversation.chat_type == "direct"
            and direct(chat)
            and chat != self.scope.account
            and (chat in self.scope.direct or (not self.scope.filtering and bool(number(chat))))
        )
