"""Shared bounded child-process worker for isolated yt-dlp extraction."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib.metadata
import importlib.util
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from ..playback.errors import PlaybackUnavailable, SourceResolutionError
from ..playback.telemetry import PlaybackTelemetry, track_optional

MIN_YT_DLP_VERSION = "2026.8.19"
_VERSION_RE = re.compile(r"(\d+(?:\.\d+)*)")
_DENO_CACHE_TTL = 60.0


def _parse_version(raw: str) -> tuple[int, ...]:
    """Parse leading CalVer/SemVer numeric segments without external packaging deps."""
    match = _VERSION_RE.match(raw.strip())
    if match is None:
        raise ValueError("Invalid version")
    return tuple(int(part) for part in match.group(1).split("."))


_MIN_YT_DLP_TUPLE = _parse_version(MIN_YT_DLP_VERSION)
_GRACE_PERIOD = 0.25
_REAP_ATTEMPTS = 3
_CLOSE_DEADLINE = 1.0
_CLOSE_TOTAL_DEADLINE = 5.0
_READ_CHUNK = 4096
_YT_DLP_BOOTSTRAP = (
    "import runpy,sys; sys.path.insert(0,sys.argv[1]); "
    "sys.argv=['yt_dlp',*sys.argv[2:]]; runpy.run_module('yt_dlp',run_name='__main__')"
)
_CHILD_ENV_ALLOWLIST = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "DENO_DIR", "DENO_INSTALL", "DENO_NO_UPDATE_CHECK",
})


def _yr_attr(name: str, default: Any) -> Any:
    """Honor monkeypatches applied to providers.youtube_resolver in tests."""
    yr = sys.modules.get("TidalPlayerExp.providers.youtube_resolver")
    if yr is not None and hasattr(yr, name):
        return getattr(yr, name)
    return default

def child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an allowlisted environment dict for spawned helper binaries."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in _CHILD_ENV_ALLOWLIST
    }
    if extra:
        env.update(extra)
    return env


ProcessFactory = Callable[..., Awaitable[Any]]
log = logging.getLogger("red.tidalplayerexp.youtube")


class _SpawnedAfterClose(Exception):
    def __init__(self, child: Any) -> None:
        self.child = child


class _SpawnCancelled(asyncio.CancelledError):
    """The caller cancelled while the worker still owns a factory task."""


def _deno_path() -> str:
    try:
        import deno  # type: ignore[import-not-found,import-untyped]

        value = deno.find_deno_bin()
    except Exception:  # noqa: BLE001 - optional dependency can fail arbitrarily
        raise PlaybackUnavailable() from None
    if not isinstance(value, str) or not os.path.isabs(value) or not os.path.isfile(value):
        raise PlaybackUnavailable() from None
    if os.name != "nt" and not os.access(value, os.X_OK):
        raise PlaybackUnavailable() from None
    return value


def _validated_deno(value: object) -> str:
    if not isinstance(value, str) or not os.path.isabs(value) or not os.path.isfile(value):
        raise ValueError
    if os.name != "nt" and not os.access(value, os.X_OK):
        raise ValueError
    return value


def _yt_dlp_installation() -> tuple[str, str]:
    """Select the newest compatible installed code, including Downloader's lib."""
    candidates: list[Path] = []
    try:
        candidates.extend(
            Path(str(dist.locate_file("yt_dlp")))
            for dist in importlib.metadata.distributions(name="yt-dlp")
        )
    except Exception as error:  # noqa: BLE001 - allow normal discovery if optional metadata is broken
        log.debug("Extractor metadata discovery failed (%s); trying import path", type(error).__name__)
    try:
        import_mod = _yr_attr("importlib", importlib)
        spec = import_mod.util.find_spec("yt_dlp")
        locations = spec.submodule_search_locations if spec is not None else None
    except Exception:  # noqa: BLE001 - optional dependency discovery is untrusted
        locations = None
    if locations:
        candidates.extend(Path(location) for location in locations)

    selected: tuple[tuple[int, ...], str, Path] | None = None
    for package in dict.fromkeys(candidates):
        try:
            if not package.is_absolute() or not (package / "__main__.py").is_file():
                continue
            with (package / "version.py").open("rb") as stream:
                source = stream.read(16385)
            if len(source) > 16384:
                continue
            versions = [
                node.value.value
                for node in ast.parse(source.decode("utf-8")).body
                if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ]
            if len(versions) != 1:
                continue
            raw_version = versions[0]
            parsed = _parse_version(raw_version)
            if parsed >= _MIN_YT_DLP_TUPLE and (selected is None or parsed > selected[0]):
                selected = parsed, raw_version, package.parent
        except (OSError, ValueError, SyntaxError, UnicodeError):
            continue
    if selected is None:
        raise PlaybackUnavailable()
    return str(selected[2]), selected[1]


def _yt_dlp_root() -> str:
    return _yt_dlp_installation()[0]


def _validated_dependency_root(value: object) -> str:
    if not isinstance(value, str) or not os.path.isabs(value) or not os.path.isdir(value):
        raise ValueError
    package = Path(value) / "yt_dlp"
    if not package.is_dir() or not (package / "__main__.py").is_file():
        raise ValueError
    return value


def _signal_process_group(pid: int, name: str) -> bool:
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    value = getattr(signal, name, None)
    if callable(killpg) and callable(getpgid) and isinstance(value, int):
        try:
            killpg(getpgid(pid), value)
        except OSError:
            return False
        return True
    return False


class SubprocessExtractorWorker:
    """Own bounded, isolated yt-dlp child processes shared across provider adapters."""

    def __init__(
        self,
        *,
        process_factory: ProcessFactory | None = None,
        deno_locator: Callable[[], str] | None = None,
        yt_dlp_locator: Callable[[], str] | None = None,
        telemetry: PlaybackTelemetry | None = None,
    ) -> None:
        self._process_factory = process_factory or asyncio.create_subprocess_exec
        self._deno_locator = deno_locator or _deno_path
        self._yt_dlp_locator = yt_dlp_locator or _yt_dlp_root
        self._telemetry = telemetry
        self._dependency_root_cache: str | None = None
        self._deno_cache: str | None = None
        self._deno_cache_at: float = 0.0
        self._discovery_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(2)
        self._batch_slots = asyncio.Semaphore(1)
        self._children: set[Any] = set()
        self._reapers: dict[Any, asyncio.Task[None]] = {}
        self._cleanup_futures: dict[Any, asyncio.Future[bool]] = {}
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        self._factory_tasks: set[asyncio.Task[Any]] = set()
        self._late_factory_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._state_lock = asyncio.Lock()

    def dependency_root(self) -> str:
        """Locate and validate the extractor package root once per instance."""
        cached = self._dependency_root_cache
        if cached is None:
            cached = _validated_dependency_root(self._yt_dlp_locator())
            self._dependency_root_cache = cached
        return cached

    async def resolve_dependency_root(self) -> str:
        """Offload yt-dlp discovery off the event loop, re-validating if removed."""
        cached = self._dependency_root_cache
        if cached is not None:
            if os.path.isdir(cached):
                return cached
            self._dependency_root_cache = None
        async with self._discovery_lock:
            cached = self._dependency_root_cache
            if cached is None:
                cached = await asyncio.to_thread(
                    lambda: _validated_dependency_root(self._yt_dlp_locator())
                )
                self._dependency_root_cache = cached
            return cached

    def deno_executable(self) -> str:
        """Locate and validate Deno, reusing a healthy cached path."""
        cached = self._deno_cache
        if cached is not None:
            try:
                return _validated_deno(cached)
            except ValueError:
                self._deno_cache = None
        located = _validated_deno(self._deno_locator())
        self._deno_cache = located
        return located

    async def resolve_deno(self) -> str:
        """Offload Deno discovery/validation off the event loop with a 60s TTL."""
        cached = self._deno_cache
        if cached is not None:
            if (time.monotonic() - self._deno_cache_at) < _DENO_CACHE_TTL:
                return cached
            try:
                validated = await asyncio.to_thread(_validated_deno, cached)
                self._deno_cache_at = time.monotonic()
                return validated
            except ValueError:
                self._deno_cache = None
                self._deno_cache_at = 0.0
        async with self._discovery_lock:
            cached = self._deno_cache
            if cached is not None:
                if (time.monotonic() - self._deno_cache_at) < _DENO_CACHE_TTL:
                    return cached
                try:
                    validated = await asyncio.to_thread(_validated_deno, cached)
                    self._deno_cache_at = time.monotonic()
                    return validated
                except ValueError:
                    self._deno_cache = None
                    self._deno_cache_at = 0.0
            located = await asyncio.to_thread(
                lambda: _validated_deno(self._deno_locator())
            )
            self._deno_cache = located
            self._deno_cache_at = time.monotonic()
            return located

    def common_args(self, deno: str | None, dependency_root: str) -> list[str]:
        runtime = ["--no-js-runtimes"]
        if deno:
            runtime += ["--js-runtimes", f"deno:{deno}"]
        return [
            sys.executable,
            "-I",
            "-c",
            _YT_DLP_BOOTSTRAP,
            dependency_root,
            "--ignore-config",
            "--no-plugin-dirs",
            *runtime,
            "--no-cache-dir",
            "--no-update",
            "--no-download",
            "--output-na-placeholder",
            "null",
            "--quiet",
            "--no-warnings",
            "--no-progress",
            "--socket-timeout",
            "15",
            "--extractor-retries",
            "1",
            "--fragment-retries",
            "0",
            "--file-access-retries",
            "0",
        ]

    @staticmethod
    def _child_env() -> dict[str, str]:
        return child_env({"YTDLP_NO_PLUGINS": "1"})

    async def _spawn(self, args: list[str]) -> Any:
        async with self._state_lock:
            if self._closed:
                raise PlaybackUnavailable() from None
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.DEVNULL,
            "env": self._child_env(),
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            )
        else:
            kwargs["start_new_session"] = True

        async def _invoke_factory() -> Any:
            return await self._process_factory(*args, **kwargs)

        factory_task = asyncio.create_task(_invoke_factory())
        self._factory_tasks.add(factory_task)
        try:
            child = await asyncio.shield(factory_task)
        except asyncio.CancelledError:
            self._late_factory_tasks.add(factory_task)
            factory_task.add_done_callback(self._adopt_late_factory_child)
            if factory_task.done():
                self._adopt_late_factory_child(factory_task)
            raise _SpawnCancelled() from None
        except Exception:  # noqa: BLE001 - process factories expose platform errors
            raise PlaybackUnavailable() from None
        finally:
            if factory_task.done() and factory_task not in self._late_factory_tasks:
                self._factory_tasks.discard(factory_task)
        registration_task = asyncio.create_task(self._register_spawned_child(child))
        self._track_cleanup_task(registration_task)
        try:
            await asyncio.shield(registration_task)
        except asyncio.CancelledError:
            adoption_task = asyncio.create_task(self._adopt_after_registration(child, registration_task))
            self._track_cleanup_task(adoption_task)
            raise _SpawnCancelled() from None
        return child

    async def _register_spawned_child(self, child: Any) -> None:
        async with self._state_lock:
            if self._closed:
                self._children.add(child)
                raise _SpawnedAfterClose(child)
            self._children.add(child)

    async def _adopt_after_registration(self, child: Any, registration_task: asyncio.Task[Any]) -> None:
        try:
            await asyncio.shield(registration_task)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - registration failure must still clean up the child
            registration_task.exception()
        await self._cleanup_child(child, release_slot=True)

    def _adopt_late_factory_child(self, factory_task: asyncio.Task[Any]) -> None:
        self._factory_tasks.discard(factory_task)
        if factory_task not in self._late_factory_tasks:
            return
        self._late_factory_tasks.discard(factory_task)
        if factory_task.cancelled():
            self._slots.release()
            return
        try:
            child = factory_task.result()
        except Exception:  # noqa: BLE001 - late factory failures are sanitized
            self._slots.release()
            return
        cleanup_task = asyncio.create_task(self._adopt_and_cleanup_child(child))
        self._track_cleanup_task(cleanup_task)

    async def _adopt_and_cleanup_child(self, child: Any) -> None:
        async with self._state_lock:
            self._children.add(child)
        await self._cleanup_child(child, release_slot=True)

    def _track_cleanup_task(self, task: asyncio.Task[Any]) -> None:
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    @staticmethod
    async def _read_stdout(child: Any, ceiling: int) -> bytes:
        stream = getattr(child, "stdout", None)
        if stream is None:
            raise ValueError
        output = bytearray()
        while True:
            chunk = await stream.read(min(_READ_CHUNK, ceiling + 1 - len(output)))
            if not chunk:
                break
            if not isinstance(chunk, bytes) or len(output) + len(chunk) > ceiling:
                raise ValueError
            output.extend(chunk)
        return bytes(output)

    async def run_child(
        self, args: list[str], *, deadline: float, ceiling: int, batch: bool = False,
    ) -> bytes:
        if batch:
            return await self._run_child(args, deadline=deadline, ceiling=ceiling, batch=True)
        return await self._run_child(args, deadline=deadline, ceiling=ceiling)

    async def _run_child(
        self, args: list[str], *, deadline: float, ceiling: int, batch: bool = False,
    ) -> bytes:
        child: Any | None = None
        slot_acquired = False
        slot_handed_off = False
        batch_acquired = False

        try:
            with track_optional(self._telemetry, "extractor_child", "batch" if batch else "single"):
                async with asyncio.timeout(deadline):
                    if batch:
                        await self._batch_slots.acquire()
                        batch_acquired = True
                    await self._slots.acquire()
                    slot_acquired = True
                    try:
                        child = await self._spawn(args)
                    except _SpawnCancelled:
                        # Late factory/registration owns the slot. Let asyncio.timeout
                        # translate timeout-induced cancellation while preserving an
                        # external caller cancellation via task.uncancel().
                        slot_handed_off = True
                        raise
                    output = await self._read_stdout(child, ceiling)
                    returncode = await child.wait()
                    if returncode != 0:
                        raise RuntimeError
                    return output
        except asyncio.TimeoutError:
            raise PlaybackUnavailable() from None
        except _SpawnedAfterClose as error:
            child = error.child
            raise PlaybackUnavailable() from None
        except asyncio.CancelledError:
            raise
        except (PlaybackUnavailable, SourceResolutionError):
            raise
        except Exception:  # noqa: BLE001 - child/process output is untrusted
            raise SourceResolutionError() from None
        finally:
            try:
                if child is not None:
                    reaped = await self._cleanup_child(child, release_slot=True)
                    slot_handed_off = slot_handed_off or not reaped
                if slot_acquired and not slot_handed_off and child is None:
                    self._slots.release()
            finally:
                if batch_acquired:
                    self._batch_slots.release()

    async def _cleanup_child(self, child: Any, *, release_slot: bool) -> bool:
        async with self._state_lock:
            if child in self._reapers:
                return False
            if self._closed and child not in self._children:
                return False
            existing = self._cleanup_futures.get(child)
            if existing is None:
                existing = asyncio.get_running_loop().create_future()
                self._cleanup_futures[child] = existing
                owner = True
            else:
                owner = False
        if not owner:
            return await asyncio.shield(existing)
        reaped = False
        try:
            reaped = await self._terminate(child)
            if reaped:
                async with self._state_lock:
                    self._children.discard(child)
                if release_slot:
                    self._slots.release()
                return True
            self._register_reaper(child, release_slot=release_slot)
            return False
        except asyncio.CancelledError:
            self._register_reaper(child, release_slot=release_slot)
            raise
        finally:
            async with self._state_lock:
                current = self._cleanup_futures.pop(child, None)
            if current is not None and not current.done():
                current.set_result(reaped)

    def _register_reaper(self, child: Any, *, release_slot: bool) -> None:
        if child in self._reapers:
            return
        task = asyncio.create_task(self._reap_owned(child, release_slot=release_slot))
        self._reapers[child] = task
        self._track_cleanup_task(task)

    async def _reap_owned(self, child: Any, *, release_slot: bool) -> None:
        reaped = False
        pid = getattr(child, "pid", None)
        os_mod = _yr_attr("os", os)
        attempts = _yr_attr("_REAP_ATTEMPTS", _REAP_ATTEMPTS)
        for _ in range(attempts):
            if await self._wait_bounded(child):
                reaped = True
                break
            if isinstance(pid, int) and pid > 0 and os_mod.name != "nt":
                with contextlib.suppress(OSError):
                    _signal_process_group(pid, "SIGKILL")
            elif isinstance(pid, int) and pid > 0 and os_mod.name == "nt":
                await self._force_windows_tree(pid)
            force = getattr(child, "kill", None)
            if callable(force):
                with contextlib.suppress(Exception):
                    force()
        if not reaped and await self._wait_bounded(child):
            reaped = True
        if not reaped:
            log.warning("Reaped child did not exit within the attempt cap")
        async with self._state_lock:
            self._children.discard(child)
            self._reapers.pop(child, None)
        if release_slot:
            self._slots.release()

    async def _terminate(self, child: Any) -> bool:
        pid = getattr(child, "pid", None)
        os_mod = _yr_attr("os", os)
        try:
            if getattr(child, "returncode", None) is not None:
                return True
            if isinstance(pid, int) and pid > 0 and os_mod.name != "nt":
                with contextlib.suppress(OSError):
                    signaled = _signal_process_group(pid, "SIGTERM")
                    if not signaled:
                        terminate = getattr(child, "terminate", None)
                        if callable(terminate):
                            terminate()
            elif isinstance(pid, int) and pid > 0 and os_mod.name == "nt":
                signal_value = getattr(signal, "CTRL_BREAK_EVENT", None)
                send_signal = getattr(child, "send_signal", None)
                if callable(send_signal) and isinstance(signal_value, int):
                    with contextlib.suppress(Exception):
                        send_signal(signal_value)
                else:
                    terminate = getattr(child, "terminate", None)
                    if callable(terminate):
                        with contextlib.suppress(Exception):
                            terminate()
            else:
                terminate = getattr(child, "terminate", None)
                if callable(terminate):
                    with contextlib.suppress(Exception):
                        terminate()
            if await self._wait_bounded(child):
                return True
            helper_reaped = True
            if isinstance(pid, int) and pid > 0 and os_mod.name != "nt":
                with contextlib.suppress(OSError):
                    _signal_process_group(pid, "SIGKILL")
            elif isinstance(pid, int) and pid > 0 and os_mod.name == "nt":
                helper_reaped = await self._force_windows_tree(pid)
            kill = getattr(child, "kill", None)
            if callable(kill):
                with contextlib.suppress(Exception):
                    kill()
            child_reaped = await self._wait_bounded(child)
            return child_reaped and helper_reaped
        except asyncio.CancelledError:
            raise

    @staticmethod
    async def _wait_bounded(child: Any) -> bool:
        try:
            await asyncio.wait_for(child.wait(), timeout=_yr_attr("_GRACE_PERIOD", _GRACE_PERIOD))
        except (asyncio.TimeoutError, OSError):
            return False
        except Exception:  # noqa: BLE001 - process wait failures are sanitized
            return False
        return True

    async def _force_windows_tree(self, pid: int) -> bool:
        os_mod = _yr_attr("os", os)
        system_root = os_mod.environ.get("SystemRoot") or os_mod.environ.get("WINDIR") or r"C:\Windows"
        taskkill = os_mod.path.join(system_root, "System32", "taskkill.exe")
        if not os_mod.path.isabs(taskkill) or not os_mod.path.isfile(taskkill):
            return True
        helper: Any | None = None
        helper_reaped = False
        asyncio_mod = _yr_attr("asyncio", asyncio)
        try:
            helper = await asyncio_mod.create_subprocess_exec(
                taskkill,
                "/PID",
                str(pid),
                "/T",
                "/F",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os_mod.name == "nt" else 0,
            )
            helper_reaped = await self._wait_bounded(helper)
            if not helper_reaped:
                force = getattr(helper, "kill", None)
                if callable(force):
                    with contextlib.suppress(Exception):
                        force()
                helper_reaped = await self._wait_bounded(helper)
            if not helper_reaped:
                self._register_reaper(helper, release_slot=False)
            return helper_reaped
        except Exception:  # noqa: BLE001 - cleanup helper failures are sanitized
            return True
        finally:
            if helper is not None and getattr(helper, "returncode", None) is None:
                force = getattr(helper, "kill", None)
                if callable(force):
                    with contextlib.suppress(Exception):
                        force()
                if not helper_reaped:
                    self._register_reaper(helper, release_slot=False)

    @staticmethod
    def parse_document(output: bytes) -> object:
        text = output.decode("utf-8")
        decoder = json.JSONDecoder()
        trimmed = text.lstrip()
        value, end = decoder.raw_decode(trimmed)
        if trimmed[end:].strip():
            raise ValueError
        return value

    async def close(self) -> None:
        async with self._state_lock:
            self._closed = True
        try:
            close_total = _yr_attr("_CLOSE_TOTAL_DEADLINE", _CLOSE_TOTAL_DEADLINE)
            close_deadline = _yr_attr("_CLOSE_DEADLINE", _CLOSE_DEADLINE)
            async with asyncio.timeout(close_total):
                while True:
                    async with self._state_lock:
                        children = tuple(
                            child
                            for child in self._children
                            if child not in self._reapers and child not in self._cleanup_futures
                        )
                        reapers = tuple(self._reapers.values())
                        factories = tuple(self._factory_tasks)
                        late_factories = tuple(self._late_factory_tasks)
                        cleanup = tuple(self._cleanup_tasks)
                        terminating = tuple(self._cleanup_futures.values())
                    if children:
                        cleanup_tasks = [
                            asyncio.create_task(self._cleanup_child(child, release_slot=True))
                            for child in children
                        ]
                        for task in cleanup_tasks:
                            self._track_cleanup_task(task)
                        await asyncio.shield(asyncio.gather(*cleanup_tasks, return_exceptions=True))
                        continue
                    pending = tuple(
                        item
                        for item in dict.fromkeys((*reapers, *factories, *late_factories, *cleanup, *terminating))
                        if not item.done()
                    )
                    if not pending:
                        # Yield once if any done late-factory callback is queued.
                        if self._late_factory_tasks:
                            await asyncio.sleep(0)
                            continue
                        return
                    _, still_pending = await asyncio.wait(pending, timeout=close_deadline)
                    if still_pending:
                        raise PlaybackUnavailable() from None
        except asyncio.TimeoutError:
            raise PlaybackUnavailable() from None
