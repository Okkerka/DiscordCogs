from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from .commands.cog import VoidWatch

if TYPE_CHECKING:
    from redbot.core.bot import Red

__red_end_user_data_statement__ = (
    "Stores per-user Discord IDs, alert rules, world-alert preferences (Arbitrations, "
    "Invasions, Baro, Cycles), pause/snooze/rule-mute timestamps, DM style preference, "
    "quiet hours settings, last-seen eligible timestamp, and consecutive DM failure "
    "counters. Also stores owner-configured allowed guild IDs, optional required "
    "role/channel IDs, custom server presets, and temporary active fissure/world-event "
    "deduplication IDs. Temporary missed-alert recap entries are kept in memory only. "
    "User deletion requests (`red_delete_data_for_user`) remove all persisted and "
    "in-memory user-scoped records."
)


async def setup(bot: Red) -> None:
    if not hasattr(discord.ui, "LayoutView") or not hasattr(discord.ui, "DynamicItem"):
        raise RuntimeError(
            "VoidWatch requires discord.py 2.6+ for Components V2 and DynamicItem. "
            "Update Red-DiscordBot; do not install discord.py separately."
        )
    await bot.add_cog(VoidWatch(bot))
