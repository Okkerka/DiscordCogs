"""VoidWatch Red-DiscordBot cog — lifecycle, listeners, and poller orchestration."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red

from ..core.config_schema import (
    COG_IDENTIFIER,
    DEFAULT_GLOBAL,
    DEFAULT_USER,
)
from ..core.matcher import MatchedFissure, RuleMatcher
from ..core.models import (
    ArbitrationPrefs,
    BaroPrefs,
    CyclePrefs,
    ExtraAlertEvent,
    ExtraAlertPrefs,
    Fissure,
    InvasionPrefs,
    QuietHours,
    SuppressedMatch,
    UserSettings,
)
from ..services.extras_poller import ExtrasPoller
from ..services.notifier import DMNotifier, DeliveryOutcome, is_user_eligible
from ..services.poller import FissurePoller
from ..ui import (
    FissureMuteRuleButton,
    FissurePauseButton,
    FissureSnoozeButton,
    build_extra_alert_dm_view,
    build_fissure_dm_view,
)
from .admin_commands import AdminCommandsMixin
from .user_commands import UserCommandsMixin

log = logging.getLogger("red.voidwatch")

MAX_MISSED_RECAP_PER_USER = 10


class VoidWatch(UserCommandsMixin, AdminCommandsMixin, commands.Cog):
    """DM-only Warframe Void Fissure & world alert cog gated by allowed Discord servers."""

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(
            self,
            identifier=COG_IDENTIFIER,
            force_registration=True,
        )
        self.config.register_global(**DEFAULT_GLOBAL)
        self.config.register_user(**DEFAULT_USER)

        self.matcher = RuleMatcher()
        self.poller = FissurePoller()
        self.extras_poller = ExtrasPoller()
        self.notifier = DMNotifier(bot, persist_user=self.save_user)

        self._allowed_guilds_cache: dict[str, dict[str, Any]] = {}
        self._seen_fissures: dict[str, int] = {}
        self._seeded: bool = False
        self._seen_extras: dict[str, int] = {}
        self._extras_seeded: bool = False
        self._missed_alerts: dict[int, deque[SuppressedMatch]] = {}

        self._wake_event = asyncio.Event()
        self._waiting_snooze_ts: float | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._closed: bool = False
        self._views: set[discord.ui.LayoutView] = set()
        self._dynamic_items_registered: bool = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def cog_load(self) -> None:
        self._closed = False
        self._allowed_guilds_cache = await self._load_allowed_guilds()
        self._seen_fissures = {
            str(fid): int(exp)
            for fid, exp in (await self.config.seen_fissures()).items()
            if isinstance(exp, (int, float))
        }
        self._seeded = bool(await self.config.seeded())
        self._seen_extras = {
            str(k): int(exp)
            for k, exp in (await self.config.seen_extras()).items()
            if isinstance(exp, (int, float))
        }
        self._extras_seeded = bool(await self.config.extras_seeded())

        all_users = await self.config.all_users()
        loaded: list[UserSettings] = []
        for uid, data in all_users.items():
            try:
                loaded.append(UserSettings.from_config(int(uid), data))
            except (TypeError, ValueError):
                continue
        self.matcher.load_all(loaded)

        if hasattr(self.bot, "add_dynamic_items"):
            self.bot.add_dynamic_items(
                FissureSnoozeButton,
                FissurePauseButton,
                FissureMuteRuleButton,
            )
            self._dynamic_items_registered = True

        self._poll_task = asyncio.create_task(self._poll_loop(), name="VoidWatch-poller")
        self._update_wake_state()

    async def cog_unload(self) -> None:
        self._closed = True
        self._wake_event.set()

        for view in list(self._views):
            view.stop()
        self._views.clear()

        if self._dynamic_items_registered and hasattr(self.bot, "remove_dynamic_items"):
            self.bot.remove_dynamic_items(
                FissureSnoozeButton,
                FissurePauseButton,
                FissureMuteRuleButton,
            )
            self._dynamic_items_registered = False

        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

        await self.poller.close()
        await self.extras_poller.close()
        self._missed_alerts.clear()
        self.matcher.clear()

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        """Delete all persisted and in-memory data belonging to a user."""
        self.matcher.remove_user(user_id)
        self._missed_alerts.pop(user_id, None)
        await self.config.user_from_id(user_id).clear()
        self._update_wake_state()

    # ------------------------------------------------------------------
    # Intents & Missed Recap Helpers
    # ------------------------------------------------------------------

    def has_members_intent(self) -> bool:
        intents = getattr(self.bot, "intents", None)
        if intents is None:
            return True
        return bool(getattr(intents, "members", True))

    def get_missed_alerts(self, user_id: int) -> list[SuppressedMatch]:
        buf = self._missed_alerts.get(user_id)
        return list(buf) if buf else []

    def clear_missed_alerts(self, user_id: int) -> None:
        self._missed_alerts.pop(user_id, None)

    def _record_missed(self, user_id: int, items: list[SuppressedMatch]) -> None:
        buf = self._missed_alerts.get(user_id)
        if buf is None:
            buf = deque(maxlen=MAX_MISSED_RECAP_PER_USER)
            self._missed_alerts[user_id] = buf
        existing_ids = {m.fissure.id for m in buf}
        for item in items:
            if item.fissure.id not in existing_ids:
                buf.append(item)
                existing_ids.add(item.fissure.id)

    # ------------------------------------------------------------------
    # State & Config Helpers
    # ------------------------------------------------------------------

    async def _load_allowed_guilds(self) -> dict[str, dict[str, Any]]:
        raw = await self.config.allowed_guilds()
        cleaned: dict[str, dict[str, Any]] = {}
        if isinstance(raw, dict):
            for gid_str, entry in raw.items():
                if not isinstance(entry, dict):
                    entry = {}
                req_role = entry.get("required_role_id")
                channels = entry.get("allowed_channel_ids") or []
                raw_presets = entry.get("custom_presets") or {}
                custom_presets: dict[str, dict[str, str]] = {}
                if isinstance(raw_presets, dict):
                    for pk, pv in raw_presets.items():
                        if isinstance(pv, dict) and pv.get("code"):
                            custom_presets[str(pk)] = {
                                "label": str(pv.get("label") or pk)[:40],
                                "description": str(pv.get("description") or "")[:100],
                                "code": str(pv["code"]),
                            }
                cleaned[str(gid_str)] = {
                    "required_role_id": int(req_role) if req_role is not None else None,
                    "allowed_channel_ids": [
                        int(c) for c in channels if isinstance(c, (int, str)) and str(c).isdigit()
                    ],
                    "custom_presets": custom_presets,
                }
        return cleaned

    async def get_allowed_guilds(self) -> dict[str, dict[str, Any]]:
        return dict(self._allowed_guilds_cache)

    async def _save_allowed_guilds(self, data: dict[str, dict[str, Any]]) -> None:
        self._allowed_guilds_cache = dict(data)
        await self.config.allowed_guilds.set(self._allowed_guilds_cache)
        self._update_wake_state()

    def _has_present_allowed_guild(self) -> bool:
        for gid_str in self._allowed_guilds_cache:
            try:
                gid = int(gid_str)
            except (TypeError, ValueError):
                continue
            if self.bot.get_guild(gid) is not None:
                return True
        return False

    def _should_poll(self) -> bool:
        if self._closed:
            return False
        if not self._allowed_guilds_cache:
            return False
        if not self._has_present_allowed_guild():
            return False
        return self.matcher.has_active_alerts()

    def _update_wake_state(self) -> None:
        if self._should_poll():
            self._waiting_snooze_ts = None
            self._wake_event.set()
            return
        snooze_ts = (
            self.matcher.next_snooze_expiry()
            if (self._allowed_guilds_cache and self._has_present_allowed_guild())
            else None
        )
        if snooze_ts != self._waiting_snooze_ts:
            self._wake_event.set()
        else:
            self._wake_event.clear()

    async def load_user(self, user_id: int) -> UserSettings:
        """Read fresh user settings from Red Config and sync them into the matcher."""
        raw = await self.config.user_from_id(user_id).all()
        settings = UserSettings.from_config(user_id, raw)
        self.matcher.set_user(settings)
        return settings

    async def get_or_create_user(self, user_id: int) -> UserSettings:
        cached = self.matcher.get_user(user_id)
        if cached is not None:
            return cached
        return await self.load_user(user_id)

    async def save_user(self, settings: UserSettings) -> None:
        self.matcher.set_user(settings)
        await self.config.user_from_id(settings.user_id).set(settings.to_config())
        self._update_wake_state()

    async def snooze_user(self, user_id: int, minutes: int) -> int:
        minutes = max(1, min(10080, int(minutes)))
        settings = await self.get_or_create_user(user_id)
        until_ts = int(time.time()) + minutes * 60
        settings.snooze_until = until_ts
        await self.save_user(settings)
        return until_ts

    async def mute_user_rule(self, user_id: int, rule_id: str, minutes: int) -> tuple[int, str | None]:
        """Temporarily mute a single rule for a user. Returns `(until_ts, rule_name)`."""
        minutes = max(1, min(10080, int(minutes)))
        settings = await self.get_or_create_user(user_id)
        rule = next((r for r in settings.rules if r.id == rule_id), None)
        if rule is None:
            return 0, None
        now = time.time()
        # Prune expired mutes opportunistically
        settings.rule_mutes = {rid: ts for rid, ts in settings.rule_mutes.items() if ts > now}
        until_ts = int(now) + minutes * 60
        settings.rule_mutes[rule_id] = until_ts
        await self.save_user(settings)
        return until_ts, rule.name

    async def set_user_paused(self, user_id: int, paused: bool) -> None:
        settings = await self.get_or_create_user(user_id)
        settings.paused = paused
        if not paused:
            settings.snooze_until = 0
        await self.save_user(settings)

    async def set_user_style(self, user_id: int, style: str) -> None:
        if style not in ("detailed", "compact"):
            return
        settings = await self.get_or_create_user(user_id)
        settings.dm_style = style
        await self.save_user(settings)

    async def set_user_quiet_hours(self, user_id: int, qh: QuietHours) -> None:
        settings = await self.get_or_create_user(user_id)
        settings.quiet_hours = qh
        await self.save_user(settings)

    async def update_user_extras(
        self,
        user_id: int,
        *,
        arbitration: ArbitrationPrefs | None = None,
        invasions: InvasionPrefs | None = None,
        baro: BaroPrefs | None = None,
        cycles: CyclePrefs | None = None,
    ) -> UserSettings:
        settings = await self.get_or_create_user(user_id)
        cur = settings.extras
        settings.extras = ExtraAlertPrefs(
            arbitration=arbitration if arbitration is not None else cur.arbitration,
            invasions=invasions if invasions is not None else cur.invasions,
            baro=baro if baro is not None else cur.baro,
            cycles=cycles if cycles is not None else cur.cycles,
        )
        await self.save_user(settings)
        return settings

    async def send_test_dm(self, user_id: int) -> DeliveryOutcome:
        settings = await self.get_or_create_user(user_id)
        sample = MatchedFissure(
            fissure=Fissure(
                id="test-sample",
                node="Tuvul Commons",
                planet="Zariman",
                mission_type="Void Cascade",
                tier="Omnia",
                enemy="Corpus",
                mode="steel_path",
                expiry_ts=int(time.time()) + 3600,
                source="test",
            ),
            rule_names=("Sample Rule",),
            rule_ids=("test",),
        )
        view = build_fissure_dm_view([sample], style=settings.dm_style, is_test=True)
        outcome = await self.notifier.send_view(
            settings,
            view,
            allowed_guilds=self._allowed_guilds_cache,
            check_eligibility=False,
            reset_dm_pause_on_success=True,
        )
        if outcome.sent and not settings.first_alert_tested:
            settings.first_alert_tested = True
            await self.save_user(settings)
        return outcome

    async def maybe_auto_test_dm(self, interaction: discord.Interaction) -> None:
        """Automatically send a confirmation DM the first time a user saves a rule."""
        settings = await self.get_or_create_user(interaction.user.id)
        if settings.first_alert_tested:
            return
        outcome = await self.send_test_dm(interaction.user.id)
        if outcome.sent:
            msg = "First rule saved! I sent you a **Test DM** to confirm delivery works."
        else:
            msg = (
                "First rule saved, **but I couldn't DM you**. "
                "Enable **Allow direct messages from server members**, then press **Test DM**."
            )
        try:
            await interaction.followup.send(msg, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, AttributeError):
            pass

    # ------------------------------------------------------------------
    # Event Listeners
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        self._update_wake_state()

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        if str(guild.id) in self._allowed_guilds_cache:
            self._update_wake_state()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if str(guild.id) in self._allowed_guilds_cache:
            log.info(
                "Bot removed from allowed guild %s; remaining present allowed guilds: %s",
                guild.id,
                self._has_present_allowed_guild(),
            )
            self._update_wake_state()

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if str(member.guild.id) not in self._allowed_guilds_cache:
            return
        settings = self.matcher.get_user(member.id)
        if settings is not None and not is_user_eligible(self.bot, member.id, self._allowed_guilds_cache):
            settings.last_seen_eligible = int(time.time())
            await self.save_user(settings)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if str(member.guild.id) not in self._allowed_guilds_cache:
            return
        settings = self.matcher.get_user(member.id)
        if settings is not None and is_user_eligible(self.bot, member.id, self._allowed_guilds_cache):
            settings.last_seen_eligible = int(time.time())
            await self.save_user(settings)

    # ------------------------------------------------------------------
    # Poller Loop & Dispatch
    # ------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        if hasattr(self.bot, "wait_until_ready"):
            await self.bot.wait_until_ready()
            if self._closed:
                return
            self._update_wake_state()

        while not self._closed:
            if not self._should_poll():
                self._wake_event.clear()
                snooze_ts: float | None = None
                if self._allowed_guilds_cache and self._has_present_allowed_guild():
                    snooze_ts = self.matcher.next_snooze_expiry()
                self._waiting_snooze_ts = snooze_ts
                if snooze_ts is not None:
                    self.poller.stats.next_poll_ts = snooze_ts
                    timeout = max(0.05, snooze_ts - time.time())
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
                    except asyncio.TimeoutError:
                        pass
                else:
                    self.poller.stats.next_poll_ts = 0.0
                    await self._wake_event.wait()
                continue

            interval = await self.config.poll_interval()
            retry_after: float | None = None
            try:
                result = await self.run_poll_cycle(force=False)
                retry_after = result.retry_after
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("Unexpected poll cycle error (%s).", type(exc).__name__)

            sleep_for = self.poller.compute_sleep_seconds(
                interval,
                retry_after=retry_after,
                active_fissures=self.poller.get_active_fissures(),
            )
            self.poller.stats.next_poll_ts = time.time() + sleep_for
            try:
                await asyncio.sleep(sleep_for)
            except asyncio.CancelledError:
                break

    async def run_extras_cycle(self, *, force: bool = False) -> list[ExtraAlertEvent]:
        """Poll subscribed non-fissure feeds, dedup/seed, and dispatch DMs."""
        needed = self.matcher.needed_extra_sources()
        if force:
            needed = set(needed) | {"arbitration"}
        if not needed:
            return []

        events = await self.extras_poller.poll_needed(needed, force=force)
        now_ts = time.time()
        pruned = {k: exp for k, exp in self._seen_extras.items() if exp > now_ts}
        changed = len(pruned) != len(self._seen_extras)
        self._seen_extras = pruned

        per_user_lead_kinds = ("baro_depart", "cycle_lead")

        if not self._extras_seeded:
            for ev in events:
                # Don't seed lead-time warnings that may fire later in the same cycle
                if ev.kind in per_user_lead_kinds:
                    continue
                self._seen_extras[ev.key] = ev.expiry_ts
            self._extras_seeded = True
            await self.config.seen_extras.set(self._seen_extras)
            await self.config.extras_seeded.set(True)
            log.info("Cold-seeded %d world alert events without alerting.", len(events))
            return events

        candidate_events = [
            ev
            for ev in events
            if ev.kind in per_user_lead_kinds or ev.key not in self._seen_extras
        ]
        if not candidate_events:
            if changed:
                await self.config.seen_extras.set(self._seen_extras)
            return events

        raw_matches = self.matcher.match_extra_events(candidate_events, now_ts=now_ts)
        matches: dict[int, list[ExtraAlertEvent]] = {}
        for uid, evs in raw_matches.items():
            deliver: list[ExtraAlertEvent] = []
            for ev in evs:
                if ev.kind in per_user_lead_kinds:
                    ukey = f"{ev.key}:u:{uid}"
                    if ukey not in self._seen_extras:
                        deliver.append(ev)
                        self._seen_extras[ukey] = ev.expiry_ts
                        changed = True
                else:
                    deliver.append(ev)
            if deliver:
                matches[uid] = deliver

        # Mark non-lead events globally seen so they don't re-fire
        for ev in candidate_events:
            if ev.kind not in per_user_lead_kinds:
                self._seen_extras[ev.key] = ev.expiry_ts
                changed = True

        if changed:
            await self.config.seen_extras.set(self._seen_extras)

        if matches:
            await self.notifier.dispatch_batch(
                matches,
                self.matcher.get_user,
                lambda items, style: build_extra_alert_dm_view(items, style=style),
                allowed_guilds=self._allowed_guilds_cache,
            )
        return events

    async def run_poll_cycle(self, *, force: bool = False):
        """Run one fissure (+ subscribed world alerts) poll, dedup, match, and DM cycle."""
        async with self._poll_lock:
            result = await self.poller.poll(force=force)
            now_ts = time.time()

            # Prune expired seen IDs & cooldowns
            pruned_seen = {fid: exp for fid, exp in self._seen_fissures.items() if exp > now_ts}
            seen_changed = len(pruned_seen) != len(self._seen_fissures)
            self._seen_fissures = pruned_seen
            self.matcher.prune_cooldowns(now_ts=now_ts)

            if result.error_category is None or result.fissures:
                if result.not_modified:
                    if seen_changed:
                        await self.config.seen_fissures.set(self._seen_fissures)
                elif not self._seeded:
                    for f in result.fissures:
                        self._seen_fissures[f.id] = f.expiry_ts
                    self._seeded = True
                    await self.config.seen_fissures.set(self._seen_fissures)
                    await self.config.seeded.set(True)
                    log.info("Cold-seeded %d active fissures without alerting.", len(result.fissures))
                else:
                    new_fissures = [f for f in result.fissures if f.id not in self._seen_fissures]
                    if new_fissures:
                        for f in new_fissures:
                            self._seen_fissures[f.id] = f.expiry_ts
                        seen_changed = True
                    if seen_changed:
                        await self.config.seen_fissures.set(self._seen_fissures)
                    if new_fissures:
                        deliverable, suppressed = self.matcher.match_batch_detailed(new_fissures, now_ts=now_ts)
                        for uid, sup_items in suppressed.items():
                            if is_user_eligible(self.bot, uid, self._allowed_guilds_cache):
                                self._record_missed(uid, sup_items)
                        if deliverable:
                            await self.notifier.dispatch_batch(
                                deliverable,
                                self.matcher.get_user,
                                lambda items, style: build_fissure_dm_view(items, style=style),
                                allowed_guilds=self._allowed_guilds_cache,
                                on_sent=lambda uid, items: self.matcher.record_notified(uid, items, now_ts=now_ts),
                            )

            try:
                await self.run_extras_cycle(force=force)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("Unexpected extras cycle error (%s).", type(exc).__name__)

            return result

    # ------------------------------------------------------------------
    # Response helper
    # ------------------------------------------------------------------

    async def _reply_error(self, ctx: commands.Context, message: str) -> None:
        if ctx.interaction is not None:
            await ctx.send(message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        else:
            await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())
