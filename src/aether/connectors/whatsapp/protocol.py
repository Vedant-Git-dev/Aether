"""Private, length-prefixed bridge protocol. One request and one bounded reply at a time."""

from __future__ import annotations

from typing import Annotated, Literal, Protocol, Self

from pydantic import BaseModel, Field, model_validator

from ...config import WhatsAppMode
from ..attachments import MAX_ATTACHMENT_BYTES

MAX_FRAME = 512 * 1024
Reference = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^\S+$")]
Counter = Annotated[int, Field(ge=0, le=2**63 - 1)]
State = Literal[
    "disconnected", "pairing", "verifying", "syncing", "ready", "reconnecting", "needs_pairing"
]


class ProtocolError(Exception):
    pass


class Model(BaseModel, strict=True, extra="forbid", hide_input_in_errors=True, frozen=True):
    def __repr_args__(self):
        return ()


class Binding(Model):
    mode: WhatsAppMode
    account: Reference
    owner: Reference
    destination: Reference
    permission: Counter
    mapping_revision: Counter
    confirmed: bool = False
    challenge_id: Reference | None = None

    @model_validator(mode="after")
    def check_owner(self) -> Self:
        if (self.account == self.owner) != (self.mode == "personal"):
            raise ValueError("Invalid owner binding")
        if self.destination != self.owner:
            raise ValueError("Expected the owner's private chat")
        return self


class Key(Model):
    namespace: Literal[
        "device",
        "identity",
        "session",
        "prekey",
        "sender",
        "app_state",
        "mapping",
        "message_secret",
        "privacy",
        "salt",
    ]
    ref: Reference


class Change(Key):
    value: str | None = Field(max_length=384 * 1024, min_length=1)


class Control(Model):
    kind: Literal["start", "restore", "pause", "stop", "unlink", "ping"]
    mode: WhatsAppMode
    account: Reference
    revision: Counter


class Status(Model):
    kind: Literal["status"] = "status"
    state: State
    capabilities: list[Literal["restore", "scope", "chat", "contacts"]] = Field(max_length=4)
    account: Reference | None = None
    error: Literal["invalid_session", "revoked", "temporary", "unavailable"] | None = None


class Load(Model):
    kind: Literal["load"] = "load"
    revision: Counter
    key: Key


class Save(Model):
    kind: Literal["save"] = "save"
    revision: Counter
    changes: list[Change] = Field(min_length=1, max_length=128)


class Records(Model):
    kind: Literal["records"] = "records"
    revision: Counter
    value: str | None = None


class Enrollment(Model):
    kind: Literal["begin", "observe", "confirm", "challenge", "check"]
    mode: WhatsAppMode
    owner: str = ""
    code: str = ""


class Proof(Model):
    message_id: Reference | None = None
    chat: Reference
    author: Reference
    code: Reference
    device: Literal["primary", "external"]
    fresh: bool
    forwarded: bool
    edited: bool


class PairUpdate(Model):
    kind: Literal["pair_update"] = "pair_update"
    qr: str = Field(default="", max_length=2048)
    account: str = ""
    owner: str = ""
    proof: Proof | None = None
    device: str = Field(default="", max_length=384 * 1024)


class Lookup(Model):
    kind: Literal["lookup"] = "lookup"
    account: Reference
    handles: list[Reference] = Field(default_factory=list, max_length=256)
    numbers: list[Reference]
    groups: bool
    contacts: bool = Field(default=False, exclude_if=lambda value: not value)


class Group(Model):
    jid: str = Field(pattern=r"^[0-9-]{1,40}@g\.us$")
    name: str = Field(max_length=256)
    members: Counter = 0


class Directory(Model):
    kind: Literal["directory"] = "directory"
    account: Reference
    handles: list[Reference] = Field(default_factory=list, max_length=256)
    aliases: dict[Reference, list[Reference]]
    groups: list[Group]
    contacts: dict[Reference, Annotated[str, Field(max_length=96)]] = Field(
        default_factory=dict, max_length=2048
    )


class Scope(Model):
    owner: Reference
    kind: Literal["scope"] = "scope"
    account: Reference
    mode: WhatsAppMode
    filtering: bool
    direct: list[Reference]
    groups: list[Reference]


class Conversation(Model):
    account: Reference
    chat_type: Literal["direct", "group", "self"]
    chat: Reference


class Attachment(Model):
    ref: str = Field(min_length=1, max_length=8192)
    media_type: Reference
    size: Counter | None
    filename: str = Field(default="", max_length=255)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Quote(Model):
    text: str = Field(default="", max_length=32768)
    file: Attachment | None = None
    missing_file: bool = False
    preview: str = Field(default="", max_length=45000)


class Message(Conversation):
    kind: Literal["message"] = "message"
    author: Reference
    direction: Literal["incoming", "outgoing"]
    device: Reference | None
    origin: Literal["live", "history", "replay", "unknown"]
    message_id: Reference
    timestamp: Counter
    body: str
    reply_id: Reference | None
    reply_author: Reference | None = None
    quote: Quote | None = None
    flags: list[Reference]
    attachments: list[Attachment] = Field(max_length=1)
    edited_at: Counter = 0


class Poll(Model):
    kind: Literal["poll"] = "poll"
    account: Reference
    history: bool


class Fetch(Conversation):
    kind: Literal["fetch"] = "fetch"
    ref: str = Field(min_length=1, max_length=8192)
    offset: Counter


class Older(Conversation):
    kind: Literal["older"] = "older"
    cursor: Reference | None


class Page(Conversation):
    request: bool = False
    kind: Literal["page"] = "page"
    messages: list[Message] = Field(max_length=64)
    cursor: Reference | None
    more: bool
    gap: bool = False


class Idle(Model):
    live: bool = False
    notice: Literal[
        "", "delayed", "linked_device", "caption", "unverified", "unsupported", "unreadable"
    ] = ""
    receipts: bool = False
    busy: bool = False
    kind: Literal["idle"] = "idle"
    gap: bool = False


class Transfer(Conversation):
    kind: Literal["history", "media"]
    ref: str = Field(min_length=1, max_length=8192)
    chunk: str = Field(max_length=350000)
    byte_count: Counter
    end: bool


class FileChunk(Model):
    operation: Reference
    offset: Counter
    size: int = Field(gt=0, le=MAX_ATTACHMENT_BYTES)
    chunk: str = Field(min_length=1, max_length=350000)


class OwnerFile(FileChunk):
    kind: Literal["owner_file"] = "owner_file"


class OwnerReply(Model):
    kind: Literal["owner_reply"] = "owner_reply"
    operation: Reference
    text: str = Field(min_length=1, max_length=32000)
    reply_id: Reference | None = None
    filename: str = Field(default="", max_length=255)
    media_type: str = Field(default="", max_length=255)


class SendFile(FileChunk, Conversation):
    kind: Literal["send_file"] = "send_file"


class DiscardFile(Model):
    kind: Literal["discard_file"] = "discard_file"
    operation: Reference


class Send(Conversation):
    kind: Literal["send"] = "send"
    operation: Reference
    text: str = Field(max_length=32000)
    reply_id: Reference | None = None
    participant: Reference | None = None
    filename: str = Field(default="", max_length=255)
    media_type: str = Field(default="", max_length=255)
    digest: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")


class Delivery(Conversation):
    kind: Literal["typing", "reconcile"]
    operation: Reference
    active: bool = False


class Receipt(Model):
    kind: Literal["receipt"] = "receipt"
    operation: Reference
    message_id: Reference | None
    outcome: Literal["accepted", "delivered", "read", "ambiguous", "refused", "uploaded"]


class Frame(Model):
    version: int = Field(ge=1, le=1)
    id: int = Field(gt=0, le=2**63 - 1)
    generation: int = Field(gt=0, le=2**63 - 1)
    permission: Counter
    payload: (
        Enrollment
        | PairUpdate
        | Lookup
        | Directory
        | Control
        | Status
        | Load
        | Save
        | Records
        | Scope
        | Poll
        | Fetch
        | Older
        | Page
        | Idle
        | Message
        | Transfer
        | OwnerFile
        | OwnerReply
        | DiscardFile
        | SendFile
        | Send
        | Delivery
        | Receipt
    ) = Field(discriminator="kind")

    def encode(self) -> bytes:
        data = self.model_dump_json().encode()
        if len(data) > MAX_FRAME:
            raise ProtocolError
        return data

    @classmethod
    def decode(cls, data: bytes) -> Self:
        if not 0 < len(data) <= MAX_FRAME:
            raise ProtocolError
        try:
            return cls.model_validate_json(data)
        except ValueError:
            raise ProtocolError from None

    def match(self, other: Frame) -> None:
        if (self.id, self.generation, self.permission) != (
            other.id,
            other.generation,
            other.permission,
        ):
            raise ProtocolError


class Transport(Protocol):
    async def start(self) -> None: ...
    async def exchange(self, request: Frame) -> Frame: ...
    async def close(self) -> None: ...
