"""Owner-only administration and diagnostics commands mixin (`[p]vwset`)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import discord
from redbot.core import commands

from ..core.config_schema import (
    MAX_CUSTOM_PRESETS_PER_GUILD,
    MAX_MAX_RULES,
    MAX_POLL_INTERVAL,
    MIN_MAX_RULES,
    MIN_POLL_INTERVAL,
)
from ..core.models import (
    Fissure,
    decode_rules_code,
    normalize_mission,
    normalize_mode,
    normalize_tier,
)
from ..services.notifier import is_user_eligible

if TYPE_CHECKING:
    from .cog import VoidWatch


class AdminCommandsMixin:
    """Mixin providing owner-only allowed-server, preset, polling, and telemetry commands."""

    @commands.group(name="vwset", aliases=["wfset"])
    @commands.is_owner()
    async def vwset(self: VoidWatch, ctx: commands.Context) -> None:
        """Manage VoidWatch allowed servers, presets, polling, and diagnostics."""
        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @vwset.command(name="addserver")
    @commands.guild_only()
    async def vwset_addserver(self: VoidWatch, ctx: commands.Context) -> None:
        """Allow the current Discord server to use VoidWatch."""
        assert ctx.guild is not None
        guilds = dict(self._allowed_guilds_cache)
        key = str(ctx.guild.id)
        if key in guilds:
            await ctx.send(f"**{ctx.guild.name}** (`{ctx.guild.id}`) is already an allowed server.")
            return
        guilds[key] = {"required_role_id": None, "allowed_channel_ids": [], "custom_presets": {}}
        await self._save_allowed_guilds(guilds)
        msg = f"Added **{ctx.guild.name}** (`{ctx.guild.id}`) as an allowed server."
        if not self.has_members_intent():
            msg += (
                "\n⚠️ **Warning:** The Discord `members` intent is disabled. "
                "O(1) RAM membership gating will fail to see cached members until you enable it."
            )
        await ctx.send(msg)

    @vwset.command(name="removeserver")
    async def vwset_removeserver(
        self: VoidWatch,
        ctx: commands.Context,
        guild_id: int | None = None,
    ) -> None:
        """Remove an allowed server (defaults to current server if omitted)."""
        target_id = guild_id if guild_id is not None else (ctx.guild.id if ctx.guild else None)
        if target_id is None:
            await ctx.send("Specify a guild ID or run this command inside the server to remove.")
            return
        guilds = dict(self._allowed_guilds_cache)
        key = str(target_id)
        if key not in guilds:
            await ctx.send(f"Server `{target_id}` is not in the allowed list.")
            return
        guilds.pop(key, None)
        await self._save_allowed_guilds(guilds)
        extra = " Polling is now paused until a server is added." if not guilds else ""
        await ctx.send(f"Removed server `{target_id}` from allowed servers.{extra}")

    @vwset.command(name="servers")
    async def vwset_servers(self: VoidWatch, ctx: commands.Context) -> None:
        """List all allowed Discord servers and their optional role/channel gates."""
        if not self._allowed_guilds_cache:
            await ctx.send("No allowed servers configured. Run `[p]vwset addserver` inside a server.")
            return
        lines: list[str] = ["**Allowed Servers:**"]
        for gid_str, cfg in self._allowed_guilds_cache.items():
            guild = self.bot.get_guild(int(gid_str))
            name = guild.name if guild else "(not cached / bot removed)"
            role_id = cfg.get("required_role_id")
            role_txt = f"<@&{role_id}>" if role_id else "None"
            chans = cfg.get("allowed_channel_ids") or []
            chan_txt = ", ".join(f"<#{c}>" for c in chans) if chans else "Any"
            preset_count = len(cfg.get("custom_presets") or {})
            lines.append(
                f"- **{name}** (`{gid_str}`) — Role: {role_txt} | Channels: {chan_txt} | Presets: `{preset_count}`"
            )
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @vwset.command(name="role")
    @commands.guild_only()
    async def vwset_role(
        self: VoidWatch,
        ctx: commands.Context,
        role: discord.Role | None = None,
    ) -> None:
        """Set or clear the optional required role for the current allowed server."""
        assert ctx.guild is not None
        key = str(ctx.guild.id)
        if key not in self._allowed_guilds_cache:
            await ctx.send("Add this server first with `[p]vwset addserver`.")
            return
        guilds = dict(self._allowed_guilds_cache)
        entry = dict(guilds[key])
        entry["required_role_id"] = role.id if role is not None else None
        guilds[key] = entry
        await self._save_allowed_guilds(guilds)
        if role is None:
            await ctx.send(f"Cleared required role gate for **{ctx.guild.name}**.")
        else:
            await ctx.send(
                f"Required role for **{ctx.guild.name}** set to **{role.name}** (`{role.id}`).",
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @vwset.command(name="channel")
    @commands.guild_only()
    async def vwset_channel(
        self: VoidWatch,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Toggle an allowed setup channel for this server (omit to allow all channels)."""
        assert ctx.guild is not None
        key = str(ctx.guild.id)
        if key not in self._allowed_guilds_cache:
            await ctx.send("Add this server first with `[p]vwset addserver`.")
            return
        guilds = dict(self._allowed_guilds_cache)
        entry = dict(guilds[key])
        if channel is None:
            entry["allowed_channel_ids"] = []
            guilds[key] = entry
            await self._save_allowed_guilds(guilds)
            await ctx.send(f"Cleared channel lock for **{ctx.guild.name}**. `/voidwatch` works in any channel.")
            return
        current = list(entry.get("allowed_channel_ids") or [])
        if channel.id in current:
            current.remove(channel.id)
            action = f"Removed {channel.mention} from allowed setup channels."
        else:
            current.append(channel.id)
            action = f"Added {channel.mention} to allowed setup channels."
        entry["allowed_channel_ids"] = current
        guilds[key] = entry
        await self._save_allowed_guilds(guilds)
        await ctx.send(action, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------------
    # Custom Server Preset Packs
    # ------------------------------------------------------------------

    @vwset.group(name="preset")
    @commands.guild_only()
    async def vwset_preset(self: VoidWatch, ctx: commands.Context) -> None:
        """Manage custom VW1: preset packs for the current allowed server."""
        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @vwset_preset.command(name="add")
    @commands.guild_only()
    async def vwset_preset_add(
        self: VoidWatch,
        ctx: commands.Context,
        label: str,
        code: str,
        *,
        description: str = "Server preset pack",
    ) -> None:
        """Add or update a custom server preset from a validated `VW1:` share code."""
        assert ctx.guild is not None
        key = str(ctx.guild.id)
        if key not in self._allowed_guilds_cache:
            await ctx.send("Add this server first with `[p]vwset addserver`.")
            return
        max_rules = await self.config.max_rules_per_user()
        try:
            decoded = decode_rules_code(code, max_rules=max_rules)
        except ValueError as exc:
            await ctx.send(f"Invalid `VW1:` share code: {exc}")
            return

        preset_id = label.strip().lower().replace(" ", "_")[:32]
        if not preset_id:
            await ctx.send("Preset label cannot be empty.")
            return

        guilds = dict(self._allowed_guilds_cache)
        entry = dict(guilds[key])
        presets = dict(entry.get("custom_presets") or {})
        if preset_id not in presets and len(presets) >= MAX_CUSTOM_PRESETS_PER_GUILD:
            await ctx.send(f"This server already has the maximum of {MAX_CUSTOM_PRESETS_PER_GUILD} custom presets.")
            return
        presets[preset_id] = {
            "label": label.strip()[:40],
            "description": (description.strip() or f"{len(decoded)} rule(s)")[:100],
            "code": code.strip(),
        }
        entry["custom_presets"] = presets
        guilds[key] = entry
        await self._save_allowed_guilds(guilds)
        await ctx.send(
            f"Saved server preset **{label.strip()[:40]}** (`{len(decoded)}` rule(s)).",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @vwset_preset.command(name="remove")
    @commands.guild_only()
    async def vwset_preset_remove(self: VoidWatch, ctx: commands.Context, label: str) -> None:
        """Remove a custom server preset by name."""
        assert ctx.guild is not None
        key = str(ctx.guild.id)
        if key not in self._allowed_guilds_cache:
            await ctx.send("Add this server first with `[p]vwset addserver`.")
            return
        preset_id = label.strip().lower().replace(" ", "_")[:32]
        guilds = dict(self._allowed_guilds_cache)
        entry = dict(guilds[key])
        presets = dict(entry.get("custom_presets") or {})
        if preset_id not in presets:
            await ctx.send(f"No custom preset matching `{preset_id}` found in this server.")
            return
        removed = presets.pop(preset_id)
        entry["custom_presets"] = presets
        guilds[key] = entry
        await self._save_allowed_guilds(guilds)
        await ctx.send(f"Removed server preset **{removed.get('label', preset_id)}**.")

    @vwset_preset.command(name="list")
    @commands.guild_only()
    async def vwset_preset_list(self: VoidWatch, ctx: commands.Context) -> None:
        """List custom server presets configured in this server."""
        assert ctx.guild is not None
        key = str(ctx.guild.id)
        if key not in self._allowed_guilds_cache:
            await ctx.send("Add this server first with `[p]vwset addserver`.")
            return
        presets = self._allowed_guilds_cache[key].get("custom_presets") or {}
        if not presets:
            await ctx.send("No custom server presets configured. Use `[p]vwset preset add <label> <VW1:...>`.")
            return
        lines = [f"**Custom Presets for {ctx.guild.name}:**"]
        for pid, p in presets.items():
            lines.append(f"- **{p.get('label', pid)}** (`{pid}`) — {p.get('description', '')}")
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------------
    # Polling, Diagnostics & Troubleshooting
    # ------------------------------------------------------------------

    @vwset.command(name="interval")
    async def vwset_interval(self: VoidWatch, ctx: commands.Context, seconds: int) -> None:
        """Set the base polling interval in seconds (30–900)."""
        if not (MIN_POLL_INTERVAL <= seconds <= MAX_POLL_INTERVAL):
            await ctx.send(f"Interval must be between {MIN_POLL_INTERVAL} and {MAX_POLL_INTERVAL} seconds.")
            return
        await self.config.poll_interval.set(seconds)
        await ctx.send(f"Poll interval set to **{seconds}s**.")

    @vwset.command(name="maxrules")
    async def vwset_maxrules(self: VoidWatch, ctx: commands.Context, count: int) -> None:
        """Set the maximum number of alert rules per user (1–25)."""
        if not (MIN_MAX_RULES <= count <= MAX_MAX_RULES):
            await ctx.send(f"Max rules must be between {MIN_MAX_RULES} and {MAX_MAX_RULES}.")
            return
        await self.config.max_rules_per_user.set(count)
        await ctx.send(f"Max rules per user set to **{count}**.")

    @vwset.command(name="status")
    async def vwset_status(self: VoidWatch, ctx: commands.Context) -> None:
        """Show live poller health, cache stats, world feeds, and user/rule counts."""
        stats = self.poller.stats
        ex_stats = self.extras_poller.stats
        interval = await self.config.poll_interval()
        active_fissures = len(self.poller.get_active_fissures())
        polling_state = "Active" if self._should_poll() else "Idle-Zero (sleeping)"
        next_poll = f"<t:{int(stats.next_poll_ts)}:R>" if stats.next_poll_ts > time.time() else "—"
        last_poll = f"<t:{int(stats.last_poll_ts)}:R>" if stats.last_poll_ts > 0 else "Never"
        needed_extras = sorted(self.matcher.needed_extra_sources())
        extras_txt = ", ".join(needed_extras) if needed_extras else "None (idle-zero)"

        lines = [
            "**VoidWatch Status**",
            f"- Poller: `{polling_state}` (interval: `{interval}s`, next: {next_poll}, last: {last_poll})",
            f"- Source: `{stats.last_source}` | Latency: `{stats.last_latency_ms:.0f}ms` | "
            f"`304` hit rate: `{stats.hit_rate_304:.1f}%` ({stats.hits_304}/{stats.total_polls})",
            f"- Counts: Primary OK `{stats.primary_ok}` | DE Fallback OK `{stats.fallback_ok}` | "
            f"Errors `{stats.errors}` | Last err: `{stats.last_error_category or 'None'}`",
            f"- World Feeds: `{extras_txt}` | Arbi source: `{ex_stats.last_arbi_source}` | "
            f"Meta refreshes: `{ex_stats.meta_refreshes}` | `304` hits: `{ex_stats.hits_304}`",
            f"- Cache: `{active_fissures}` active fissures | `{len(self._seen_fissures)}` seen IDs | Seeded: `{self._seeded}` | "
            f"Extras seeded: `{self._extras_seeded}`",
            f"- Gating: `{len(self._allowed_guilds_cache)}` allowed server(s) | Present: `{self._has_present_allowed_guild()}` | "
            f"Members intent: `{'ON' if self.has_members_intent() else 'OFF ⚠️'}`",
            f"- Users: `{self.matcher.user_count}` tracked | `{self.matcher.active_rule_count}` enabled rules | "
            f"`{self.matcher.paused_dm_count}` DM-paused",
        ]
        if not self.has_members_intent():
            lines.append("⚠️ **Enable the Server Members intent** in the Developer Portal and bot config for reliable RAM gating.")
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @vwset.command(name="why")
    async def vwset_why(self: VoidWatch, ctx: commands.Context, user: discord.User) -> None:
        """Debug why a specific user did or did not receive alerts."""
        now = time.time()
        settings = self.matcher.get_user(user.id)
        eligible = is_user_eligible(self.bot, user.id, self._allowed_guilds_cache)
        matched_guilds: list[str] = []
        for gid_str, cfg in self._allowed_guilds_cache.items():
            g = self.bot.get_guild(int(gid_str)) if gid_str.isdigit() else None
            if g is None:
                continue
            member = g.get_member(user.id)
            if member is None:
                continue
            req_role = cfg.get("required_role_id")
            if req_role is None or any(r.id == req_role for r in getattr(member, "roles", ())):
                matched_guilds.append(f"{g.name} (`{g.id}`): OK")
            else:
                matched_guilds.append(f"{g.name} (`{g.id}`): missing role `{req_role}`")

        lines = [
            f"**Alert Diagnostics for {user} (`{user.id}`)**",
            f"- Eligible in allowed server(s): `{eligible}`"
            + (f" ({'; '.join(matched_guilds)})" if matched_guilds else " (not found in any allowed server cache)"),
            f"- Members intent enabled: `{self.has_members_intent()}`",
        ]
        if settings is None:
            lines.append("- Saved settings: `None` (user has never configured `/voidwatch`)")
        else:
            enabled_rules = sum(1 for r in settings.rules if r.enabled)
            muted_rules = sum(1 for rid, ts in settings.rule_mutes.items() if ts > now)
            snooze_txt = f"<t:{settings.snooze_until}:R>" if settings.snooze_until > now else "No"
            qh_now = settings.quiet_hours.is_quiet(now)
            extras_on = sorted(settings.extras.needed_sources())
            lines.extend(
                [
                    f"- Paused: `{settings.paused}` | DM-Paused (`50007`): `{settings.dm_paused}` (failures: `{settings.dm_failures}`)",
                    f"- Snoozed: {snooze_txt} | Quiet Hours: `{settings.quiet_hours.format_window()}` (active now: `{qh_now}`)",
                    f"- Fissure rules: `{enabled_rules}/{len(settings.rules)}` enabled | `{muted_rules}` muted",
                    f"- World alerts: `{', '.join(extras_on) if extras_on else 'None'}`",
                    f"- Missed recap buffered: `{len(self.get_missed_alerts(user.id))}`",
                ]
            )
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @vwset.command(name="poll")
    async def vwset_poll(self: VoidWatch, ctx: commands.Context) -> None:
        """Force an immediate fissure & world alerts poll (bypassing ETag cache)."""
        result = await self.run_poll_cycle(force=True)
        if result.error_category is not None and not result.fissures:
            await ctx.send(f"Poll failed (`{result.error_category}`).")
            return
        arbi = self.extras_poller.current_arbi
        arbi_txt = (
            f" Live Arbi: `[{arbi.tier}] {arbi.node}` ({arbi.ve_min_low:.1f}–{arbi.ve_min_high:.1f} VE/min)."
            if arbi is not None
            else ""
        )
        await ctx.send(
            f"Polled **{len(result.fissures)}** active fissures from `{result.source}` "
            f"in `{result.latency_ms:.0f}ms`.{arbi_txt}"
        )

    @vwset.command(name="prune")
    async def vwset_prune(self: VoidWatch, ctx: commands.Context, days: int = 30) -> None:
        """Prune saved configs for departed/ineligible users older than `days` days."""
        if days < 1 or days > 3650:
            await ctx.send("`days` must be between 1 and 3650.")
            return
        cutoff = int(time.time()) - days * 86400
        pruned = 0
        for settings in list(self.matcher.iter_users()):
            if is_user_eligible(self.bot, settings.user_id, self._allowed_guilds_cache):
                continue
            if settings.last_seen_eligible <= cutoff:
                await self.red_delete_data_for_user(requester="owner_prune", user_id=settings.user_id)
                pruned += 1
        await ctx.send(f"Pruned **{pruned}** ineligible user record(s) older than {days} day(s).")

    @vwset.command(name="testmatch")
    async def vwset_testmatch(
        self: VoidWatch,
        ctx: commands.Context,
        mode: str,
        tier: str,
        mission: str,
        *,
        node: str = "Test Node",
    ) -> None:
        """Dry-run simulation: see how many eligible users a fissure would ping."""
        norm_mode = normalize_mode(mode)
        norm_tier = normalize_tier(tier)
        norm_mission = normalize_mission(mission) or mission.strip()
        if norm_mode is None:
            await ctx.send("Invalid mode. Use `normal`, `steel_path` (`sp`), or `void_storm` (`rj`).")
            return
        if norm_tier is None:
            await ctx.send("Invalid tier. Use `Lith`, `Meso`, `Neo`, `Axi`, `Requiem`, or `Omnia`.")
            return

        fake = Fissure(
            id="dry-run",
            node=node.strip() or "Test Node",
            planet="",
            mission_type=norm_mission,
            tier=norm_tier,
            enemy="Simulated",
            mode=norm_mode,
            expiry_ts=int(time.time()) + 3600,
            source="dry_run",
        )
        raw_matches = self.matcher.match_fissure(
            fake,
            respect_user_state=True,
            respect_cooldown=False,
            ignore_time=True,
        )
        eligible = sum(
            1 for uid in raw_matches if is_user_eligible(self.bot, uid, self._allowed_guilds_cache)
        )
        await ctx.send(
            f"Dry-run `[{fake.mode_label}] {fake.tier} {fake.mission_type} — {fake.node}`: "
            f"**{len(raw_matches)}** rule match(es), **{eligible}** eligible DM recipient(s) "
            "(no DMs were sent).",
            allowed_mentions=discord.AllowedMentions.none(),
        )
