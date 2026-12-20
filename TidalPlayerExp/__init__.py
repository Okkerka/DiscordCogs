"""TidalPlayerExp package loader."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from redbot.core.bot import Red


def _load_end_user_data_statement() -> str:
    try:
        from redbot.core.utils import get_end_user_data_statement

        return get_end_user_data_statement(__file__)
    except Exception:  # noqa: BLE001 - fallback for minimal stubbed test envs
        import json
        from pathlib import Path

        try:
            data = json.loads((Path(__file__).with_name("info.json")).read_text(encoding="utf-8"))
            return str(data.get("end_user_data_statement") or "")
        except Exception:  # noqa: BLE001
            return ""


__red_end_user_data_statement__ = _load_end_user_data_statement()


async def setup(bot: Red) -> None:
    """Load the active cog without importing provider dependencies prematurely."""
    logging.getLogger("red.tidalplayerexp").info("TidalPlayerExp startup: importing cog")
    from .tidalplayer import setup as setup_cog

    await setup_cog(bot)
