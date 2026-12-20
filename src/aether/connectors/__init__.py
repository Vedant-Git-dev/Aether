"""Connectors: the MCP host, the flat tool registry, chat surfaces, and
screen perception."""

from __future__ import annotations

import logging

from ..config import AppConfig, Settings
from .attachments import AttachmentProcessor
from .base import (
    ApprovalDecider,
    Attachment,
    ConnectorUnavailableError,
    DecisionCallback,
    FullAskRenderer,
    InboundHandler,
    InboundMessage,
    MessagingConnector,
    TaskDecisionCallback,
    UnknownToolError,
)
from .mcp_host import MCPHost
from .processed import ProcessedUpdates
from .registry import ToolRegistry
from .screenvision import ScreenVision

log = logging.getLogger("aether.connectors")

__all__ = [
    "ApprovalDecider",
    "Attachment",
    "AttachmentProcessor",
    "ConnectorUnavailableError",
    "DecisionCallback",
    "FullAskRenderer",
    "InboundHandler",
    "InboundMessage",
    "MCPHost",
    "MessagingConnector",
    "ProcessedUpdates",
    "ScreenVision",
    "TaskDecisionCallback",
    "ToolRegistry",
    "UnknownToolError",
    "build_messaging_connectors",
]


def build_messaging_connectors(
    settings: Settings,
    config: AppConfig,
    *,
    approvals: ApprovalDecider | None = None,
    on_decision: DecisionCallback | None = None,
    on_inbound: InboundHandler | None = None,
    on_task_decision: TaskDecisionCallback | None = None,
    render_full: FullAskRenderer | None = None,
    whatsapp: MessagingConnector | None = None,
) -> list[MessagingConnector]:
    """The enabled chat surfaces: toggle on AND the needed tokens present.

    Anything half-configured logs why it's skipped — a personal agent boots
    with whatever it has and keeps the panel available.

    `render_full` wires the "read the full text" button's renderer on the
    surfaces that show that button — telegram and discord.
    """
    built: list[MessagingConnector] = []

    if config.messaging.telegram.enabled:
        if settings.telegram_bot_token:
            from .telegram import TelegramConnector

            built.append(
                TelegramConnector(
                    token=settings.telegram_bot_token,
                    owner_id=config.messaging.telegram.owner_id,
                    approvals=approvals,
                    on_decision=on_decision,
                    on_inbound=on_inbound,
                    on_task_decision=on_task_decision,
                    render_full=render_full,
                )
            )
        else:
            log.warning(
                "messaging.telegram is enabled but TELEGRAM_BOT_TOKEN is not set — skipping"
            )

    if config.messaging.discord.enabled:
        if settings.discord_bot_token:
            from .discord import DiscordConnector

            built.append(
                DiscordConnector(
                    token=settings.discord_bot_token,
                    owner_id=config.messaging.discord.owner_id,
                    approvals=approvals,
                    on_decision=on_decision,
                    on_inbound=on_inbound,
                    on_task_decision=on_task_decision,
                    render_full=render_full,
                )
            )
        else:
            log.warning("messaging.discord is enabled but DISCORD_BOT_TOKEN is not set — skipping")

    if config.messaging.whatsapp.enabled and whatsapp is not None:
        whatsapp.wire(approvals, on_decision, on_inbound, on_task_decision)
        built.append(whatsapp)

    return built
