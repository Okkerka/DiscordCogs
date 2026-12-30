"""Owner setup, playlist management, and guild-settings commands for TidalPlayerExp."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Any, Literal

import discord
from redbot.core import app_commands, commands
from redbot.core.utils.views import SetApiView

from .domain.matching import select_best_tidal_track
from .domain.normalization import ISRC_PATTERN
from .playback.requests import playback_request
from .playback.runtime_repair import DENO_VERSION, RuntimeRepairError
from .providers.tidal_handler import log_provider_failure as _log_provider_failure
from .ui.display import escape_display
from .ui.embeds import (
    COLOR_GREEN,
    COLOR_RED,
    COLOR_TEAL,
    Messages,
    error_embed as _error_embed,
    success_embed as _success_embed,
)
from .ui.playlist_menu import PlaylistMenuView
from .ui.spotify_login import SpotifyLoginError, SpotifyLoginView

log = logging.getLogger("red.tidalplayerexp")
TPL_LIST_PAGE_SIZE = 15


def _tp_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("TidalPlayerExp.tidalplayer")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


class AdminCommandsMixin:
    """Guild configuration, TIDAL playlist CRUD, and owner setup commands."""

    @commands.hybrid_command(name="tfilter")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def tfilter(self, ctx: commands.Context):
        """Toggle the remix/TikTok track filter."""
        current = await self._get_guild_setting(ctx.guild, "filter_remixes")
        new_value = not current
        await self.config.guild(ctx.guild).filter_remixes.set(new_value)
        self._guild_settings_cache[(ctx.guild.id, "filter_remixes")] = new_value
        msg = Messages.SUCCESS_FILTER_DISABLED if current else Messages.SUCCESS_FILTER_ENABLED
        await ctx.send(embed=_success_embed(msg))

    @commands.hybrid_command(name="tinteractive")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def tinteractive(self, ctx: commands.Context):
        """Toggle interactive search mode."""
        current = await self._get_guild_setting(ctx.guild, "interactive_search")
        new_value = not current
        await self.config.guild(ctx.guild).interactive_search.set(new_value)
        self._guild_settings_cache[(ctx.guild.id, "interactive_search")] = new_value
        msg = Messages.SUCCESS_INTERACTIVE_DISABLED if current else Messages.SUCCESS_INTERACTIVE_ENABLED
        await ctx.send(embed=_success_embed(msg))

    @commands.hybrid_group(name="tplaylist", fallback="help", invoke_without_command=True)
    @commands.guild_only()
    @commands.is_owner()
    @app_commands.default_permissions(administrator=True)
    async def tpl(self, ctx: commands.Context):
        """Manage your Tidal playlists."""
        await self._reply(ctx, "TIDAL playlists: list, create, add, remove, play. Use help tplaylist for details.")

    @tpl.command(name="list")
    @commands.is_owner()
    async def tpl_list(self, ctx: commands.Context):
        """List your Tidal playlists."""
        if not await self.check_ready(ctx):
            return
        playlists = await self.tidal.get_user_playlists()
        if not playlists:
            await ctx.send(embed=_error_embed("No playlists found."))
            return
        page_size = int(_tp_attr("TPL_LIST_PAGE_SIZE", TPL_LIST_PAGE_SIZE))
        pages = []
        for start in range(0, len(playlists), page_size):
            chunk = playlists[start:start + page_size]
            desc = "\n".join(
                f"`{start + i + 1}.` {escape_display(getattr(p, 'name', 'Unnamed'), 60)}"
                for i, p in enumerate(chunk)
            )
            embed = discord.Embed(
                title=f"Your Tidal Playlists ({len(playlists)} total)",
                description=desc,
                color=COLOR_TEAL,
            )
            pages.append(embed)
        if len(pages) == 1:
            await ctx.send(embed=pages[0])
            return
        view = PlaylistMenuView(pages, author_id=getattr(ctx.author, "id", None))
        self._queue_views.add(view)
        try:
            view.message = await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        except BaseException:
            self._queue_views.discard(view)
            view.stop()
            raise

    @tpl.command(name="create")
    @commands.is_owner()
    @app_commands.describe(name="Name for the new Tidal playlist.")
    async def tpl_create(self, ctx: commands.Context, *, name: str):
        """Create a new Tidal playlist."""
        if not await self.check_ready(ctx):
            return
        pl = await self.tidal.create_user_playlist(name)
        if pl:
            await ctx.send(
                embed=_success_embed(f"Created playlist: **{escape_display(name, 60)}**"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await ctx.send(embed=_error_embed(Messages.ERROR_PLAYLIST_WRITE_FAILED))

    @tpl.command(name="add")
    @commands.is_owner()
    @commands.guild_only()
    @app_commands.describe(playlist_id="Tidal playlist ID.", query="Track search query or ISRC.")
    async def tpl_add(self, ctx: commands.Context, playlist_id: str, *, query: str):
        """Add a track (by search or ISRC) to one of your playlists."""
        query = query.strip()
        if not query:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        if not await self.check_ready(ctx):
            return
        pl = await self.tidal.get_user_playlist_by_id(playlist_id)
        if not pl:
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_USER_PLAYLIST))
            return
        track = None
        if (match := ISRC_PATTERN.match(query)):
            track = await self.tidal.get_track_by_isrc(match.group(1).upper())
        if not track:
            filter_remixes = await self._get_guild_setting(ctx.guild, "filter_remixes")
            results = await self.tidal.search(query, filter_remixes=filter_remixes)
            if results:
                track = select_best_tidal_track(query, results)
        if not track:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        track_id = getattr(track, "id", None)
        if not track_id:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        ok = await self.tidal.add_track_to_playlist(pl, track_id)
        if ok:
            name = getattr(track, "name", str(track_id))
            await ctx.send(
                embed=_success_embed(f"Added **{escape_display(name, 60)}** to playlist."),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await ctx.send(embed=_error_embed(Messages.ERROR_PLAYLIST_WRITE_FAILED))

    @tpl.command(name="remove")
    @commands.is_owner()
    @app_commands.describe(playlist_id="Tidal playlist ID.", track_id="Tidal track ID to remove.")
    async def tpl_remove(self, ctx: commands.Context, playlist_id: str, track_id: int):
        """Remove a track by ID from one of your playlists."""
        if not await self.check_ready(ctx):
            return
        pl = await self.tidal.get_user_playlist_by_id(playlist_id)
        if not pl:
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_USER_PLAYLIST))
            return
        ok = await self.tidal.remove_track_from_playlist(pl, track_id)
        if ok:
            await ctx.send(embed=_success_embed(f"Removed track `{track_id}` from playlist."))
        else:
            await ctx.send(embed=_error_embed(Messages.ERROR_PLAYLIST_WRITE_FAILED))

    @tpl.command(name="play")
    @commands.is_owner()
    @commands.guild_only()
    @playback_request(batch=True)
    @app_commands.describe(playlist_id="Tidal playlist ID to queue.")
    async def tpl_play(self, ctx: commands.Context, playlist_id: str):
        """Queue one of your Tidal playlists."""
        if not await self.check_ready(ctx):
            return
        pl = await self.tidal.get_user_playlist_by_id(playlist_id)
        if not pl:
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_USER_PLAYLIST))
            return
        tracks = await self.tidal.get_items(pl)
        await self._process_track_list(ctx, tracks, getattr(pl, "name", None) or playlist_id, lambda t: t, COLOR_TEAL)

    @commands.hybrid_group(name="setup", fallback="help", invoke_without_command=True)
    @commands.is_owner()
    @app_commands.default_permissions(administrator=True)
    async def tidalsetup(self, ctx: commands.Context):
        """Configure Tidal, Spotify, and YouTube access (bot owner only)."""
        await self._reply(ctx, "Setup: doctor, stats, repair, login, logout, status, spotify, spotifylogin, spotifystatus, spotifylogout, youtube.")

    @tidalsetup.command(name="doctor")
    @commands.is_owner()
    async def tidalsetup_doctor(self, ctx: commands.Context) -> None:
        """Check native voice dependencies without accessing credentials."""
        from .playback.diagnostics import collect_diagnostics
        report = await collect_diagnostics(
            self.bot, self.backend, self.source_factory,
            tidal_authenticated=self.tidal.cached_login_state, guild=ctx.guild,
            deno_locator=self._native_deno_path,
            managed_deno_version=DENO_VERSION if self.runtime.locate("deno") else None,
        )
        await ctx.send(report.replace("[p]", ctx.clean_prefix))

    @tidalsetup.command(name="stats")
    @commands.is_owner()
    @app_commands.describe(action="Pass 'reset' to clear accumulated metrics and recent incidents.")
    async def tidalsetup_stats(
        self,
        ctx: commands.Context,
        action: Literal["reset"] | None = None,
    ) -> None:
        """Show runtime latency, cache/prefetch hit rates, and stuck/in-flight ops."""
        if action == "reset":
            self.telemetry.reset()
            await self._reply(ctx, "Telemetry stats reset.")
            return
        sessions = getattr(self.backend, "_sessions", {}) or {}
        playing = paused = queued = 0
        for session in tuple(sessions.values()):
            try:
                snap = session.snapshot()
            except Exception:  # noqa: BLE001 - best-effort diagnostic snapshot
                continue
            queued += len(snap.queued)
            if snap.current is not None:
                if snap.paused:
                    paused += 1
                else:
                    playing += 1

        def _sem_used(sem: Any, limit: int) -> str:
            val = getattr(sem, "_value", None)
            if isinstance(val, int):
                return f"{max(0, limit - val)}/{limit}"
            return f"?/{limit}"

        tidal_cache = getattr(self.tidal, "_cache", {}) or {}
        caches = {
            name: len(tidal_cache[name])
            for name in ("search", "rec_search", "track", "isrc")
            if name in tidal_cache
        }
        lfm_cache = getattr(self, "_lastfm_similar_cache", None)
        if lfm_cache is not None:
            caches["lastfm"] = len(lfm_cache)

        worker = getattr(self.youtube_resolver, "_worker", self.youtube_resolver)
        runtime_use = {
            "sessions": len(sessions),
            "playing": playing,
            "paused": paused,
            "queued": queued,
            "tidal_slots_in_use": _sem_used(getattr(self.tidal, "api_semaphore", None), 4),
            "ext_slots_in_use": _sem_used(getattr(getattr(self, "_ext_runner", None), "slots", None), 2),
            "extractor_slots_in_use": _sem_used(getattr(worker, "_slots", None), 2),
            "batch_slots_in_use": _sem_used(getattr(worker, "_batch_slots", None), 1),
            "caches": caches,
        }
        report = self.telemetry.format_report(runtime_use=runtime_use)
        await ctx.send(report, allowed_mentions=discord.AllowedMentions.none())

    @tidalsetup.command(name="repair")
    @commands.is_owner()
    async def tidalsetup_repair(self, ctx: commands.Context) -> None:
        """Install and validate pinned FFmpeg and Deno in persistent cog data.

        Bot owner only. Downloads approximately 150-190 MB on supported hosts.
        No server access is required. Wait for completion, then reload this cog.
        Playback and doctor never trigger this installation automatically.
        """
        if self._closing:
            await ctx.send("TidalPlayerExp is unloading; load it before requesting repair.")
            return
        await ctx.send(
            "Checking/installing the cog-local FFmpeg and Deno runtime. "
            "This can take a few minutes; please wait before reloading the cog."
        )
        try:
            await self.runtime.repair()
        except RuntimeRepairError as error:
            code = error.code
            safe_code = (
                code if isinstance(code, str) and code.isascii()
                and code.replace("_", "").isalnum() and len(code) <= 64
                else "runtime_error"
            )
            log.warning("Native runtime repair failed (%s).", safe_code)
            await ctx.send(
                f"Native runtime repair failed ({safe_code}); the previous runtime was not replaced. "
                "Check available disk space, outbound HTTPS access, and executable permissions."
            )
            return
        except Exception as error:
            _log_provider_failure("Native runtime", "repair", error)
            await ctx.send("Native runtime repair failed; no successful installation was confirmed.")
            return
        message = (
            "FFmpeg and Deno passed validation. Run "
            f"`{ctx.clean_prefix}reload TidalPlayerExp`, then `{ctx.clean_prefix}setup doctor` "
            "and retry playback. No bot or server restart is needed."
        )
        if os.environ.get("IMAGEIO_FFMPEG_EXE"):
            message += " An administrator's IMAGEIO_FFMPEG_EXE override still takes precedence over managed FFmpeg."
        await ctx.send(message)

    @tidalsetup.command(name="spotify")
    @commands.is_owner()
    async def tidalsetup_spotify(self, ctx: commands.Context):
        """Open Red's secure modal for Spotify API credentials."""
        view_cls = _tp_attr("SetApiView", SetApiView)
        view = view_cls(
            default_service="spotify",
            default_keys={"client_id": "", "client_secret": ""},
        )
        try:
            await ctx.send(
                embed=discord.Embed(
                    title="Spotify API setup",
                    description=(
                        "Create an app in the Spotify Developer Dashboard, then use the button "
                        "below to enter its client ID and client secret securely. Spotify requires "
                        "the app owner to have Premium while the app is in Development Mode."
                    ),
                    color=COLOR_GREEN,
                ),
                view=view,
            )
        except BaseException:
            view.stop()
            raise

    @tidalsetup.command(name="spotifylogin")
    @commands.is_owner()
    async def tidalsetup_spotifylogin(self, ctx: commands.Context):
        """Authorize the Spotify account used for playlist imports."""
        if not _tp_attr("SPOTIFY_AVAILABLE", False):
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_SPOTIFY))
            return
        try:
            authorize_url, state = await self._begin_spotify_login(ctx.author.id)
            previous_view = self._spotify_login_views.pop(ctx.author.id, None)
            if previous_view is not None:
                previous_view.stop()
            view = SpotifyLoginView(self, ctx.author.id, state)
            self._spotify_login_views[ctx.author.id] = view
            await ctx.author.send(
                "Open this URL and authorize Spotify:\n"
                f"<{authorize_url}>\n\n"
                "After Spotify redirects you, the local page may fail to load because "
                "this bot is hosted remotely. Copy the complete URL from your browser, "
                "then press **Finish Spotify login** below and paste it.",
                view=view,
            )
        except SpotifyLoginError as error:
            await ctx.send(embed=_error_embed(str(error)))
            return
        except discord.HTTPException:
            self._clear_spotify_login(ctx.author.id)
            await ctx.send(
                embed=_error_embed("I could not DM you. Enable DMs and try again.")
            )
            return
        except Exception as error:
            self._clear_spotify_login(ctx.author.id)
            _log_provider_failure("Spotify", "OAuth start", error)
            await ctx.send(
                embed=_error_embed("Could not start Spotify authentication.")
            )
            return
        except BaseException:
            self._clear_spotify_login(ctx.author.id)
            raise
        await ctx.send(embed=_success_embed("Check your DMs to finish Spotify login."))

    @tidalsetup.command(name="spotifystatus")
    @commands.is_owner()
    async def tidalsetup_spotifystatus(self, ctx: commands.Context):
        """Check Spotify app and user authentication status."""
        if self._spotify_auth_manager is not None and self.sp is not None:
            await ctx.send(embed=_success_embed("Spotify user session is active."))
        elif self.sp is not None:
            await ctx.send(
                embed=_error_embed(
                    "Spotify app credentials are configured, but user OAuth is not connected. "
                    f"Use `{getattr(ctx, 'clean_prefix', '[p]')}setup spotifylogin`."
                )
            )
        else:
            await ctx.send(
                embed=_error_embed(
                    f"Spotify is not configured. Use `{getattr(ctx, 'clean_prefix', '[p]')}setup spotify` first."
                )
            )

    @tidalsetup.command(name="spotifylogout")
    @commands.is_owner()
    async def tidalsetup_spotifylogout(self, ctx: commands.Context):
        """Remove Spotify user authorization while keeping app credentials."""
        for owner_id in tuple(self._spotify_login_states):
            self._clear_spotify_login(owner_id)
        async with self._spotify_commit_lock:
            await self.bot.remove_shared_api_tokens("spotify", "refresh_token")
            await self._initialize_spotify_locked()
        await ctx.send(embed=_success_embed("Spotify user session logged out."))

    @tidalsetup.command(name="youtube")
    @commands.is_owner()
    async def tidalsetup_youtube(self, ctx: commands.Context):
        """Open Red's secure modal for a YouTube Data API key."""
        view_cls = _tp_attr("SetApiView", SetApiView)
        view = view_cls(
            default_service="youtube",
            default_keys={"api_key": ""},
        )
        try:
            await ctx.send(
                embed=discord.Embed(
                    title="YouTube API setup",
                    description=(
                        "Enable YouTube Data API v3 in a Google Cloud project, then use the button "
                        "below to enter its API key securely."
                    ),
                    color=COLOR_RED,
                ),
                view=view,
            )
        except BaseException:
            view.stop()
            raise

    @tidalsetup.command(name="login")
    @commands.is_owner()
    async def tidalsetup_login(self, ctx: commands.Context):
        """Start the Tidal device-code OAuth flow."""
        if not _tp_attr("TIDALAPI_AVAILABLE", False):
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TIDALAPI))
            return
        session = self.tidal.session
        if session is None:
            await ctx.send(embed=_error_embed("Tidal client is unavailable. Reload TidalPlayerExp."))
            return
        try:
            login_url, future = await self.tidal._run_blocking(
                session.login_oauth, timeout=15.0
            )
            try:
                await ctx.author.send(
                    f"Open this URL to authenticate with Tidal:\n<{login_url.verification_uri_complete}>\n"
                    f"You have {login_url.expires_in} seconds."
                )
            except discord.Forbidden:
                if hasattr(future, "cancel"):
                    future.cancel()
                await ctx.send(embed=_error_embed(
                    "I could not DM you the Tidal login link. Allow direct messages "
                    "from this server and try again; a pending login expires on its own."
                ))
                return
            except BaseException:
                if hasattr(future, "cancel"):
                    future.cancel()
                raise
            await ctx.send(embed=_success_embed("Check your DMs for the Tidal login link."))
            completed = await self.tidal.complete_device_login(
                session, future, login_url, is_closing=lambda: self._closing,
            )
            if not completed:
                await ctx.send(embed=_error_embed("Tidal login was cancelled. Start login again if needed."))
                return
            await ctx.send(embed=_success_embed("Tidal authentication successful!"))
        except asyncio.TimeoutError:
            await ctx.send(embed=_error_embed("Authentication timed out. Please try again."))
        except Exception as error:
            _log_provider_failure("Tidal", "OAuth login", error)
            await ctx.send(embed=_error_embed("Authentication failed. Check logs for details."))

    @tidalsetup.command(name="logout")
    @commands.is_owner()
    async def tidalsetup_logout(self, ctx: commands.Context):
        """Clear stored Tidal tokens."""
        await self.tidal.logout()
        await ctx.send(embed=_success_embed(Messages.SUCCESS_TOKENS_CLEARED))

    @tidalsetup.command(name="status")
    @commands.is_owner()
    async def tidalsetup_status(self, ctx: commands.Context):
        """Check Tidal authentication status."""
        logged_in = await self.tidal.is_logged_in()
        if logged_in:
            await ctx.send(embed=_success_embed("Tidal session is active."))
        else:
            await ctx.send(embed=_error_embed(f"Not authenticated. Use `{getattr(ctx, 'clean_prefix', '[p]')}setup login`."))
