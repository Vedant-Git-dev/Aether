"""Resume a setup-managed installation using the checkout's deployment code."""

import re
import tomllib
from pathlib import Path

from .plan import SETUP_RELEASES, SetupPlan, configured_bot_channels
from .stages import Stage, memory_stages


def upgrade_steps(state_dir: Path, plan: SetupPlan | None, secrets: dict[str, str]) -> list[Stage]:
    answers = state_dir / "answers.toml"
    if not plan or not answers.is_file():
        raise ValueError("Point --state-dir at the existing installation's setup directory.")
    saved = tomllib.loads(answers.read_text(encoding="utf-8-sig"))
    if not (
        saved.get("setup_target") in {"render", "local"}
        and secrets.get("DATABASE_URL")
        and secrets.get("AETHER_VAULT_REQUEST_SIGNING_KEY")
        and secrets.get("AETHER_VAULT_INGRESS_IDENTITY_KEY")
        and configured_bot_channels(secrets)
    ):
        raise ValueError(
            "An upgrade requires complete Phone Vault setup state from 0.2.0 or later."
        )
    version = saved.get("setup_version", "0.2.0")
    if version not in SETUP_RELEASES:
        raise ValueError("This checkout cannot upgrade the saved setup version.")
    stages = []
    for release in SETUP_RELEASES[SETUP_RELEASES.index(version) + 1 :]:
        if release == "0.2.1" and not plan.effective_embedding_model:
            stages.extend(memory_stages())
    return stages


def render_service_id(state_dir: Path) -> str:
    path = state_dir / "deployment-state.env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if re.fullmatch(r"SERVICE_ID=srv-[a-zA-Z0-9-]+", line):
                return line.partition("=")[2]
    raise ValueError("Restore the saved Render service ID in the original setup directory.")
