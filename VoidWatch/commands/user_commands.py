"""Server-only user commands mixin (`/voidwatch`, `now`, `arbi`, `reset`)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import discord
from redbot.core import commands

from ..services.notifier import check_setup_context
from ..ui import ActiveFissuresView, FissureDashboardView

if TYPE_CHECKING:
    from .cog import VoidWatch


class UserCommandsMixin:
    """Mixin providing server-only user alert setup and cache-browsing commands."""

    @commands.hybrid_group(
        name="voidwatch",
        aliases=["vw", "fissure"],
        invoke_without_command=True,
        fallback="settings",
    )
    @commands.guild_only()
    async def voidwatch(self: VoidWatch, ctx: commands.Context) -> None:
        """Open your VoidWatch DM alert dashboard (server-only)."""
        reason = check_setup_context(
            ctx.guild,
            ctx.channel.id if ctx.channel else None,
            ctx.author,
            self._allowed_guilds_cache,
        )
        if reason is not None:
            await self._reply_error(ctx, reason)
            return

        if ctx.interaction is not None and hasattr(ctx, "defer"):
            await ctx.defer(ephemeral=True)

        assert ctx.guild is not None
        settings = await self.load_user(ctx.author.id)
        settings.last_seen_eligible = int(time.time())
        await self.save_user(settings)
        max_rules = await self.config.max_rules_per_user()
        view = FissureDashboardView(
            self,
            ctx.author.id,
            ctx.guild.id,
            settings=settings,
            max_rules=max_rules,
        )
        ephemeral = ctx.interaction is not None
        msg = await ctx.send(
            view=view,
            ephemeral=ephemeral,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = msg

    @voidwatch.command(name="now")
    @commands.guild_only()
    async def voidwatch_now(self: VoidWatch, ctx: commands.Context) -> None:
        """View currently active fissures from the RAM cache (0 API calls)."""
        reason = check_setup_context(
            ctx.guild,
            ctx.channel.id if ctx.channel else None,
            ctx.author,
            self._allowed_guilds_cache,
        )
        if reason is not None:
            await self._reply_error(ctx, reason)
            return

        assert ctx.guild is not None
        await self.get_or_create_user(ctx.author.id)
        view = ActiveFissuresView(
            self,
            ctx.author.id,
            ctx.guild.id,
            initial_filter="matching",
            from_dashboard=False,
        )
        ephemeral = ctx.interaction is not None
        msg = await ctx.send(
            view=view,
            ephemeral=ephemeral,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = msg

    @voidwatch.command(name="arbi")
    @commands.guild_only()
    async def voidwatch_arbi(self: VoidWatch, ctx: commands.Context) -> None:
        """View the current Arbitration & upcoming S/A-tier schedule with VE/min."""
        reason = check_setup_context(
            ctx.guild,
            ctx.channel.id if ctx.channel else None,
            ctx.author,
            self._allowed_guilds_cache,
        )
        if reason is not None:
            await self._reply_error(ctx, reason)
            return

        assert ctx.guild is not None
        await self.get_or_create_user(ctx.author.id)
        view = ActiveFissuresView(
            self,
            ctx.author.id,
            ctx.guild.id,
            initial_filter="arbitration",
            from_dashboard=False,
        )
        ephemeral = ctx.interaction is not None
        msg = await ctx.send(
            view=view,
            ephemeral=ephemeral,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = msg

    @voidwatch.command(name="reset")
    @commands.guild_only()
    async def voidwatch_reset(self: VoidWatch, ctx: commands.Context) -> None:
        """Delete all of your saved VoidWatch alert rules and settings."""
        reason = check_setup_context(
            ctx.guild,
            ctx.channel.id if ctx.channel else None,
            ctx.author,
            self._allowed_guilds_cache,
        )
        if reason is not None:
            await self._reply_error(ctx, reason)
            return

        await self.red_delete_data_for_user(requester="user", user_id=ctx.author.id)
        await self._reply_error(
            ctx,
            "All of your VoidWatch alert rules and preferences have been cleared.",
        )
