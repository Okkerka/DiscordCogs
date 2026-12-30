"""Background recommendation and autoplay mixin for TidalPlayerExp."""

from __future__ import annotations

import asyncio
import logging
import sys
from itertools import islice
from typing import Any, List, Set, Tuple

from ..domain.candidates import NormalizedCandidate
from ..domain.identity import normalize_identity_text, recording_signature
from ..domain.matching import select_best_tidal_track
from ..domain.models import TrackMeta
from ..domain.normalization import YOUTUBE_MIX_TITLE_RE
from ..providers.tidal_handler import (
    TidalHandler,
    await_detached as _await_detached,
    log_provider_failure as _log_provider_failure,
)
from .models import PlaybackEntry, SourceKind
from .interfaces import PlaybackSession
from .telemetry import track_optional

log = logging.getLogger("red.tidalplayerexp")

_ORIGINAL_TIDAL_SEARCH = TidalHandler.search
RECOMMENDATION_SEARCH_CONCURRENCY = 1  # Leave Tidal API capacity for playback requests.
RECOMMENDATION_CAP = 10
_LASTFM_CACHE_CAP = 128
_LASTFM_CACHE_TTL = 3600.0


def _tp_attr(name: str, default: Any) -> Any:
    """Resolve module-level flags dynamically so monkeypatches on tidalplayer apply."""
    mod = sys.modules.get("TidalPlayerExp.tidalplayer")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


def _base_title(title: Any) -> str:
    """Return a title without its parenthesised version suffix."""
    return normalize_identity_text(str(title or "").split("(")[0])


class RecommendationsMixin:
    """Track-identity helpers, Last.fm/TIDAL suggestions, and autoplay scheduling."""

    @staticmethod
    def _track_signature(title: Any, artist: Any) -> str:
        """Return a stable song identity across Tidal album/version IDs."""
        return recording_signature(title, artist)

    @classmethod
    def _meta_track_signature(cls, meta: TrackMeta | None) -> str:
        values = meta or {}
        return cls._track_signature(values.get("title"), values.get("artist"))

    @classmethod
    def _tidal_track_signature(cls, track: Any) -> str:
        return cls._track_signature(
            getattr(track, "full_name", None) or getattr(track, "name", None),
            getattr(getattr(track, "artist", None), "name", None),
        )

    @classmethod
    def _is_playing_song_version(
        cls,
        meta: TrackMeta | None,
        track: Any,
        *,
        current_title: str | None = None,
        current_artist: str | None = None,
    ) -> bool:
        """Whether a suggestion is the playing song in another version."""
        if current_title is None or current_artist is None:
            values = meta or {}
            current_title = _base_title(values.get("title"))
            current_artist = normalize_identity_text(values.get("artist"))
        if not current_title or not current_artist:
            return False
        candidate_title = _base_title(
            getattr(track, "name", None) or getattr(track, "full_name", None)
        )
        candidate_artist = normalize_identity_text(
            getattr(getattr(track, "artist", None), "name", None)
        )
        return (
            bool(candidate_title)
            and candidate_title == current_title
            and candidate_artist == current_artist
        )

    def _is_recent_autoplay_track(self, guild_id: int, track: Any) -> bool:
        track_id = str(getattr(track, "id", "") or "")
        signature = self._tidal_track_signature(track)
        recent_ids = self._recent_track_ids.get(guild_id, ())
        recent_sigs = self._recent_track_signatures.get(guild_id, ())
        return bool(
            (track_id and track_id in recent_ids)
            or (signature and signature in recent_sigs)
        )

    async def _is_current_or_queued_track(self, guild_id: int, track_id: str, signature: str) -> bool:
        session = await self.backend.get(guild_id)
        if session is None:
            return False
        snapshot = session.snapshot()
        return any(
            entry is not None and (
                (track_id and track_id == str(entry.meta.get("track_id") or ""))
                or (
                    signature
                    and signature == (getattr(entry, "signature", None) or self._meta_track_signature(entry.meta))
                )
            )
            for entry in (*snapshot.queued, snapshot.current)
        )

    async def _lastfm_similar_tracks(
        self, artist: str, title: str, limit: int = 25,
    ) -> List[Tuple[str, str]]:
        """Get similar track names from Last.fm's public read-only API."""
        limit = max(0, min(limit, 25))
        if not limit:
            return []
        if not self._lastfm_key_loaded:
            tokens = await self.bot.get_shared_api_tokens("lastfm")
            key = tokens.get("api_key") if isinstance(tokens, dict) else None
            self._lastfm_api_key = key if isinstance(key, str) and key else None
            self._lastfm_key_loaded = True
        api_key = self._lastfm_api_key
        if not api_key or not artist or not title:
            return []

        telemetry = getattr(self, "telemetry", None)
        cache = getattr(self, "_lastfm_similar_cache", None)
        cache_key = (normalize_identity_text(artist), normalize_identity_text(title))
        now = asyncio.get_running_loop().time()
        if cache is not None and cache_key[0] and cache_key[1]:
            cached = cache.get(cache_key)
            if cached is not None:
                cached_pairs, cached_limit, expires_at = cached
                if now <= expires_at and cached_limit >= limit:
                    cache.move_to_end(cache_key)
                    if telemetry is not None:
                        telemetry.incr("cache", "lastfm_hit")
                    return list(cached_pairs[:limit])
                if now > expires_at:
                    cache.pop(cache_key, None)
        if telemetry is not None:
            telemetry.incr("cache", "lastfm_miss")

        params = {
            "method": "track.getsimilar", "artist": artist, "track": title,
            "limit": limit, "autocorrect": 1, "api_key": api_key, "format": "json",
        }
        try:
            if self._closing:
                return []
            session = self._get_http_session()
            with track_optional(telemetry, "lastfm_api", "similar"):
                async with session.get("https://ws.audioscrobbler.com/2.0/", params=params) as response:
                    response.raise_for_status()
                    payload = await response.json(content_type=None)
            if not isinstance(payload, dict) or "error" in payload:
                if telemetry is not None:
                    err_code = payload.get("error") if isinstance(payload, dict) else None
                    detail = (
                        f"code_{err_code}"
                        if isinstance(err_code, int) and not isinstance(err_code, bool)
                        else "invalid_payload"
                    )
                    telemetry.incr("lastfm", "api_error")
                    telemetry.record_event("lastfm", "api_error", outcome="warning", detail=detail)
                return []
            similar = payload.get("similartracks")
            if not isinstance(similar, dict):
                return []
            entries = similar.get("track", [])
            if isinstance(entries, dict):
                entries = [entries]
            if not isinstance(entries, list):
                return []
            pairs: List[Tuple[str, str]] = []
            for item in islice(entries, limit):
                if not isinstance(item, dict) or not isinstance(item.get("artist"), dict):
                    continue
                artist_name, track_name = item["artist"].get("name"), item.get("name")
                if isinstance(artist_name, str) and isinstance(track_name, str):
                    artist_name, track_name = artist_name.strip(), track_name.strip()
                    if artist_name and track_name:
                        pairs.append((artist_name, track_name))
            if telemetry is not None:
                telemetry.incr("lastfm", "ok" if pairs else "empty")
            now = asyncio.get_running_loop().time()
            if cache is not None and not self._closing and cache_key[0] and cache_key[1]:
                existing = cache.get(cache_key)
                if existing is not None and now <= existing[2] and existing[1] > limit:
                    return pairs
                if cache_key in cache:
                    cache.move_to_end(cache_key)
                elif len(cache) >= _LASTFM_CACHE_CAP:
                    expired_keys = [k for k, (_, _, exp) in cache.items() if now > exp]
                    for expired_key in expired_keys:
                        cache.pop(expired_key, None)
                    while len(cache) >= _LASTFM_CACHE_CAP:
                        cache.popitem(last=False)
                ttl = _LASTFM_CACHE_TTL if pairs else 60.0
                cache[cache_key] = (list(pairs), limit, now + ttl)
            return pairs
        except Exception as error:
            if telemetry is not None:
                telemetry.incr("lastfm", "http_error")
                telemetry.record_event("lastfm", "http_error", outcome="error", detail=type(error).__name__)
            _log_provider_failure("Last.fm", "similar-track lookup", error)
            return []

    def _tidal_suggestion_search(self, query: str) -> Any:
        search_fn = self.tidal.search
        if getattr(search_fn, "__func__", None) is _ORIGINAL_TIDAL_SEARCH:
            return search_fn(
                query,
                filter_remixes=False,
                cache=True,
                background=True,
                cache_category="rec_search",
            )
        return search_fn(query, filter_remixes=False)

    async def _radio_candidates(self, guild_id: int, meta: TrackMeta) -> List[Any]:
        """Resolve Last.fm similar tracks without starving foreground Tidal work."""
        async with self._recommendation_lookup_slots:
            with track_optional(getattr(self, "telemetry", None), "recommendations", "radio"):
                return await self._radio_candidates_limited(guild_id, meta)

    async def _radio_candidates_limited(self, guild_id: int, meta: TrackMeta) -> List[Any]:
        """Resolve one background recommendation workload to Tidal catalog tracks."""
        current_id = str(meta.get("track_id") or "")
        current_title = str(meta.get("title") or "").casefold().strip()
        current_artist = str(meta.get("artist") or "").casefold().strip()
        current_base_title = _base_title(meta.get("title"))
        current_norm_artist = normalize_identity_text(meta.get("artist"))
        seen_ids = set(self._recent_track_ids[guild_id])
        seen_signatures = set(self._recent_track_signatures[guild_id])
        if current_id:
            seen_ids.add(current_id)
        if current_signature := self._meta_track_signature(meta):
            seen_signatures.add(current_signature)
        pairs = await self._lastfm_similar_tracks(
            str(meta.get("artist") or ""), str(meta.get("title") or ""), limit=25,
        )
        candidates: List[Any] = []
        used_ids: Set[str] = set()
        used_signatures: Set[str] = set()
        search_concurrency = int(_tp_attr("RECOMMENDATION_SEARCH_CONCURRENCY", RECOMMENDATION_SEARCH_CONCURRENCY))
        for offset in range(0, len(pairs), search_concurrency):
            batch = pairs[offset:offset + search_concurrency]
            searches = await asyncio.gather(
                *(self._tidal_suggestion_search(f"{artist} {title}") for artist, title in batch),
                return_exceptions=True,
            )
            for (artist, title), results in zip(batch, searches):
                if isinstance(results, BaseException):
                    if not isinstance(results, Exception):
                        raise results
                    _log_provider_failure("Tidal", "suggestion lookup", results)
                    continue
                if not results:
                    continue
                track = select_best_tidal_track(NormalizedCandidate(title, (artist,), source="lastfm"), results)
                if track is None:
                    continue
                track_id = str(getattr(track, "id", "") or "")
                found_title = str(getattr(track, "name", "") or "").casefold().strip()
                found_artist = str(getattr(getattr(track, "artist", None), "name", "") or "").casefold().strip()
                signature = self._tidal_track_signature(track)
                if (
                    not track_id
                    or track_id in seen_ids
                    or track_id in used_ids
                    or (signature and (signature in seen_signatures or signature in used_signatures))
                ):
                    continue
                if found_title == current_title and found_artist == current_artist:
                    continue
                if self._is_playing_song_version(
                    meta, track,
                    current_title=current_base_title, current_artist=current_norm_artist,
                ):
                    continue
                used_ids.add(track_id)
                if signature:
                    used_signatures.add(signature)
                candidates.append(track)
                if len(candidates) >= RECOMMENDATION_CAP:
                    break
            if len(candidates) >= RECOMMENDATION_CAP:
                break
        if candidates:
            log.info("Last.fm produced %s Tidal suggestion(s) for guild %s.", len(candidates), guild_id)
            return candidates
        log.info("Last.fm returned no usable Tidal matches; using Tidal search fallback.")
        fallback_query = f"{meta.get('artist', '')} {meta.get('title', '')}".strip()
        if not normalize_identity_text(fallback_query):
            return []
        fallback = await self._tidal_suggestion_search(fallback_query)
        fallback_candidates: List[Any] = []
        for track in fallback:
            track_id = str(getattr(track, "id", "") or "")
            signature = self._tidal_track_signature(track)
            if (
                not track_id
                or track_id in seen_ids
                or track_id in used_ids
                or (signature and (signature in seen_signatures or signature in used_signatures))
            ):
                continue
            if self._is_playing_song_version(
                meta, track,
                current_title=current_base_title, current_artist=current_norm_artist,
            ):
                continue
            used_ids.add(track_id)
            if signature:
                used_signatures.add(signature)
            fallback_candidates.append(track)
            if len(fallback_candidates) >= RECOMMENDATION_CAP:
                break
        return fallback_candidates

    @staticmethod
    def _recommendation_source(meta: TrackMeta | None) -> str:
        """Return the stable ID used to keep suggestions tied to one track."""
        values = meta or {}
        if values.get("source") == "Uploaded file":
            return ""
        duration = values.get("duration")
        if str(values.get("source") or "").casefold() == "youtube":
            max_dur = int(_tp_attr("YOUTUBE_TIDAL_MATCH_MAX_DURATION", 900))
            if isinstance(duration, int) and not isinstance(duration, bool) and duration > max_dur:
                return ""
            if YOUTUBE_MIX_TITLE_RE.search(str(values.get("title") or "")):
                return ""
        track_id = str(values.get("track_id") or "")
        if track_id:
            return f"id:{track_id}"
        title = normalize_identity_text(values.get("title"))
        if not title or title == "youtube video" or len(title.replace(" ", "")) < 2:
            return ""
        artist = normalize_identity_text(values.get("artist"))
        return f"text:{artist}\x00{title}"

    def _cached_recommendations(self, guild_id: int, meta: TrackMeta | None) -> List[Any]:
        source = self._recommendation_source(meta)
        cached = self._recommendation_cache.get(guild_id)
        if not source or cached is None or cached[0] != source:
            return []
        return cached[1]

    def _recommendations_cached(self, guild_id: int, meta: TrackMeta | None) -> bool:
        source = self._recommendation_source(meta)
        cached = self._recommendation_cache.get(guild_id)
        return bool(source and cached is not None and cached[0] == source)

    async def _get_recommendations(self, guild_id: int, meta: TrackMeta) -> List[Any]:
        """Deduplicate recommendation lookups for the same playing track."""
        source = self._recommendation_source(meta)
        if not source:
            return []
        if self._recommendations_cached(guild_id, meta):
            return self._cached_recommendations(guild_id, meta)

        task = self._recommendation_tasks.get(guild_id)
        if task is None or task.done() or self._recommendation_task_sources.get(guild_id) != source:
            if task is not None and not task.done():
                task.cancel()
            task = asyncio.create_task(
                self._radio_candidates(guild_id, meta),
                name=f"tidalplayer-recommendations-{guild_id}-{source}",
            )

            def _consume_result(completed: asyncio.Task[list[Any]]) -> None:
                if not completed.cancelled():
                    completed.exception()
                if self._recommendation_tasks.get(guild_id) is completed:
                    self._recommendation_tasks.pop(guild_id, None)
                    self._recommendation_task_sources.pop(guild_id, None)

            task.add_done_callback(_consume_result)
            self._recommendation_tasks[guild_id] = task
            self._recommendation_task_sources[guild_id] = source

        failed = False
        try:
            recommendations = await _await_detached(task)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failed = True
            log.warning("Could not load recommendations for guild %s (%s)", guild_id, type(error).__name__)
            recommendations = []
        finally:
            if task.done() and self._recommendation_tasks.get(guild_id) is task:
                self._recommendation_tasks.pop(guild_id, None)
                self._recommendation_task_sources.pop(guild_id, None)

        if not failed and not self._closing:
            active_meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
            if self._recommendation_source(active_meta) == source:
                self._recommendation_cache[guild_id] = (source, recommendations)
        return recommendations

    def _schedule_controller_recommendations(self, guild_id: int) -> None:
        """Populate the controller suggestions after its first, immediate send."""
        meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
        source = self._recommendation_source(meta)
        if not source or self._recommendations_cached(guild_id, meta):
            return
        if not _tp_attr("TIDALAPI_AVAILABLE", True) or getattr(self.tidal, "cached_login_state", None) is False:
            return

        expected_name = f"tidalplayer-controller-recommendations-{guild_id}-{source}"
        existing = self._controller_recommendation_tasks.get(guild_id)
        if existing is not None and not existing.done():
            if existing.get_name() == expected_name:
                return
            existing.cancel()
        task = asyncio.create_task(
            self._refresh_controller_recommendations(guild_id, source),
            name=expected_name,
        )
        self._controller_recommendation_tasks[guild_id] = task

    async def _refresh_controller_recommendations(self, guild_id: int, source: str) -> None:
        import discord

        generation = self._stop_generations.get(guild_id, 0)
        entry = self._current_entries.get(guild_id)
        try:
            meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
            if self._recommendation_source(meta) != source or meta is None:
                return
            if not await self._get_recommendations(guild_id, meta):
                return
            current = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
            if self._recommendation_source(current) != source:
                return
            message = self._controller_messages.get(guild_id)
            if message is None:
                return

            async def still_current() -> bool:
                current_meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
                return (
                    not self._closing
                    and generation == self._stop_generations.get(guild_id, 0)
                    and self._current_entries.get(guild_id) is entry
                    and self._controller_messages.get(guild_id) is message
                    and self._recommendation_source(current_meta) == source
                )

            async with self._controller_lock(guild_id):
                if not await still_current():
                    return
                player = await self._get_session_for_guild(guild_id)
                snapshot = player.snapshot() if player else None
                view = await self._controller_view(
                    guild_id,
                    paused=snapshot.paused if snapshot else False,
                    snapshot=snapshot,
                )
                await self._activate_controller_view_locked(
                    guild_id, view,
                    lambda active_view: message.edit(view=active_view, allowed_mentions=discord.AllowedMentions.none()),
                    still_current=still_current,
                )
        except asyncio.CancelledError:
            raise
        except (discord.HTTPException, discord.Forbidden, discord.NotFound):
            log.debug("Could not update controller recommendations for guild %s", guild_id)
        except Exception as error:
            log.warning("Could not update controller recommendations for guild %s (%s)", guild_id, type(error).__name__)
        finally:
            task = asyncio.current_task()
            if task is not None and self._controller_recommendation_tasks.get(guild_id) is task:
                self._controller_recommendation_tasks.pop(guild_id, None)

    def _remember_track(self, guild_id: int, meta: TrackMeta) -> None:
        track_id = str(meta.get("track_id") or "")
        recent_ids = self._recent_track_ids[guild_id]
        if track_id and (not recent_ids or recent_ids[-1] != track_id):
            recent_ids.append(track_id)
        signature = self._meta_track_signature(meta)
        recent_signatures = self._recent_track_signatures[guild_id]
        if signature and (not recent_signatures or recent_signatures[-1] != signature):
            recent_signatures.append(signature)

    async def _autoplay_allowed(self, guild_id: int, session: PlaybackSession, generation: int) -> bool:
        if self._closing or generation != self._guild_generations.get(guild_id, 0):
            return False
        if not await self._get_autoplay_enabled(guild_id):
            return False
        if await self.backend.get(guild_id) is not session:
            return False
        snapshot = session.snapshot()
        return not snapshot.current and not snapshot.queued and generation == self._guild_generations.get(guild_id, 0)

    async def _run_autoplay(self, guild_id: int, previous: PlaybackEntry, generation: int) -> None:
        try:
            session = await self.backend.get(guild_id)
            if session is None or not await self._autoplay_allowed(guild_id, session, generation):
                return
            if not _tp_attr("TIDALAPI_AVAILABLE", True) or not await self.tidal.is_logged_in():
                return
            candidates = await self._get_recommendations(guild_id, previous.meta)
            for track in candidates:
                if not await self._autoplay_allowed(guild_id, session, generation):
                    return
                if self._is_recent_autoplay_track(guild_id, track):
                    continue
                try:
                    if callable(prime := getattr(self.tidal, "prime_track_cache", None)):
                        prime(track)
                    meta = await self._extract_meta(track)
                    entry = self._tidal_entry(track, meta, None)
                except (AttributeError, KeyError, TypeError, ValueError):
                    continue
                if await session.enqueue(entry):
                    return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _log_provider_failure("Tidal", "autoplay", error)
        finally:
            if self._autoplay_tasks.get(guild_id) is asyncio.current_task():
                self._autoplay_tasks.pop(guild_id, None)

    def _schedule_autoplay(self, guild_id: int, previous: PlaybackEntry, generation: int) -> None:
        if previous.primary.kind is SourceKind.ATTACHMENT:
            return
        candidate = self._autoplay_tasks.get(guild_id)
        if candidate is not None and not candidate.done():
            candidate.cancel()
        self._autoplay_tasks[guild_id] = asyncio.create_task(
            self._run_autoplay(guild_id, previous, generation),
            name=f"tidalplayerexp-autoplay-{guild_id}",
        )
