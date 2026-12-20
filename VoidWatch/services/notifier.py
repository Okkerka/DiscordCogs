"""Allowed-server/role gating and bounded DM delivery with circuit breaker."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import discord

from ..core.config_schema import DM_FAILURE_PAUSE_THRESHOLD
from ..core.matcher import MatchedFissure
from ..core.models import UserSettings

log = logging.getLogger("red.voidwatch.notifier")

# Discord API error code for "Cannot send messages to this user" (DMs closed/blocked)
DISCORD_CANNOT_DM_CODE = 50007
DEFAULT_DM_CONCURRENCY = 3


def is_user_eligible(
    bot: Any,
    user_id: int,
    allowed_guilds: dict[str, dict[str, Any]],
) -> bool:
    """O(1) RAM check: user must be in >= 1 allowed guild (and hold its required role if set)."""
    if not allowed_guilds:
        return False
    for guild_id_str, cfg in allowed_guilds.items():
        try:
            guild_id = int(guild_id_str)
        except (TypeError, ValueError):
            continue
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        member = guild.get_member(user_id)
        if member is None:
            continue
        req_role_id = cfg.get("required_role_id") if isinstance(cfg, dict) else None
        if req_role_id is None:
            return True
        if any(role.id == req_role_id for role in getattr(member, "roles", ())):
            return True
    return False


def check_setup_context(
    guild: discord.Guild | None,
    channel_id: int | None,
    member: Any,
    allowed_guilds: dict[str, dict[str, Any]],
) -> str | None:
    """Validate that a user setup/browse interaction is allowed.

    Returns `None` if allowed, otherwise a concise user-facing error message.
    """
    if not allowed_guilds:
        return (
            "VoidWatch is not configured yet. The bot owner must add at least one "
            "allowed Discord server using `[p]vwset addserver` inside that server."
        )
    if guild is None:
        return "Alert setup is server-only. Run this command inside an allowed Discord server."
    guild_cfg = allowed_guilds.get(str(guild.id))
    if guild_cfg is None:
        return "This server is not enabled for Warframe fissure alerts."

    req_role_id = guild_cfg.get("required_role_id") if isinstance(guild_cfg, dict) else None
    if req_role_id is not None:
        roles = getattr(member, "roles", ())
        if not any(role.id == req_role_id for role in roles):
            return f"You need the <@&{req_role_id}> role in this server to use Warframe fissure alerts."

    allowed_channels = guild_cfg.get("allowed_channel_ids") if isinstance(guild_cfg, dict) else None
    if allowed_channels and channel_id not in allowed_channels:
        mentions = ", ".join(f"<#{cid}>" for cid in allowed_channels[:5])
        return f"Please run fissure setup in an allowed channel: {mentions}."

    return None


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """Result of attempting to send one DM."""

    user_id: int
    sent: bool
    reason: str  # "sent" | "ineligible" | "dm_closed" | "paused_circuit_breaker" | "http_error" | "user_not_found"


class DMNotifier:
    """Bounded concurrent DM dispatcher with closed-DM circuit breaker."""

    def __init__(
        self,
        bot: Any,
        *,
        concurrency: int = DEFAULT_DM_CONCURRENCY,
        persist_user: Callable[[UserSettings], Awaitable[None]] | None = None,
    ) -> None:
        self.bot = bot
        self._semaphore = asyncio.Semaphore(max(1, concurrency))
        self._persist_user = persist_user

    async def _resolve_user(self, user_id: int) -> discord.abc.Messageable | None:
        user = self.bot.get_user(user_id)
        if user is not None:
            return user
        try:
            return await self.bot.fetch_user(user_id)
        except (discord.NotFound, discord.HTTPException):
            return None

    async def send_view(
        self,
        settings: UserSettings,
        view: discord.ui.LayoutView,
        *,
        allowed_guilds: dict[str, dict[str, Any]],
        check_eligibility: bool = True,
        reset_dm_pause_on_success: bool = False,
    ) -> DeliveryOutcome:
        """Send a Components V2 DM under the concurrency semaphore."""
        if check_eligibility and not is_user_eligible(self.bot, settings.user_id, allowed_guilds):
            return DeliveryOutcome(settings.user_id, False, "ineligible")

        async with self._semaphore:
            user = await self._resolve_user(settings.user_id)
            if user is None:
                return DeliveryOutcome(settings.user_id, False, "user_not_found")

            try:
                await user.send(
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.Forbidden as exc:
                code = getattr(exc, "code", None)
                if code == DISCORD_CANNOT_DM_CODE or code is None:
                    settings.dm_failures += 1
                    reason = "dm_closed"
                    if settings.dm_failures >= DM_FAILURE_PAUSE_THRESHOLD:
                        settings.dm_paused = True
                        reason = "paused_circuit_breaker"
                    if self._persist_user is not None:
                        await self._persist_user(settings)
                    log.debug("DM blocked for user %s (failures=%d).", settings.user_id, settings.dm_failures)
                    return DeliveryOutcome(settings.user_id, False, reason)
                log.debug("DM forbidden for user %s (code=%s).", settings.user_id, code)
                return DeliveryOutcome(settings.user_id, False, "http_error")
            except discord.HTTPException as exc:
                log.warning("DM send failed for user %s (status=%s).", settings.user_id, getattr(exc, "status", "?"))
                return DeliveryOutcome(settings.user_id, False, "http_error")

            changed = False
            if settings.dm_failures != 0:
                settings.dm_failures = 0
                changed = True
            if reset_dm_pause_on_success and settings.dm_paused:
                settings.dm_paused = False
                changed = True
            now_int = int(time.time())
            if check_eligibility:
                settings.last_seen_eligible = now_int
                changed = True
            if changed and self._persist_user is not None:
                await self._persist_user(settings)
            return DeliveryOutcome(settings.user_id, True, "sent")

    async def dispatch_batch(
        self,
        matches: dict[int, list[MatchedFissure]],
        get_user: Callable[[int], UserSettings | None],
        view_builder: Callable[[list[MatchedFissure], str], discord.ui.LayoutView],
        *,
        allowed_guilds: dict[str, dict[str, Any]],
        on_sent: Callable[[int, list[MatchedFissure]], None] | None = None,
    ) -> list[DeliveryOutcome]:
        """Dispatch coalesced DMs concurrently under the bounded semaphore."""
        if not matches:
            return []

        async def _send_one(user_id: int, items: list[MatchedFissure]) -> DeliveryOutcome:
            settings = get_user(user_id)
            if settings is None:
                return DeliveryOutcome(user_id, False, "ineligible")
            if not is_user_eligible(self.bot, user_id, allowed_guilds):
                return DeliveryOutcome(user_id, False, "ineligible")
            view = view_builder(items, settings.dm_style)
            outcome = await self.send_view(
                settings,
                view,
                allowed_guilds=allowed_guilds,
                check_eligibility=False,  # already verified above
            )
            if outcome.sent and on_sent is not None:
                on_sent(user_id, items)
            return outcome

        results = await asyncio.gather(
            *(_send_one(uid, items) for uid, items in matches.items()),
            return_exceptions=False,
        )
        return list(results)
