"""Shared pytest fixtures using real discord.py and lightweight redbot stubs."""

from __future__ import annotations

import asyncio
import copy
import inspect
import sys
import types
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
import pytest_asyncio
from discord.ext import commands as dpy_commands


class MemoryValue:
    def __init__(self, data: dict[str, Any], key: str) -> None:
        self._data = data
        self._key = key

    def __call__(self):
        return self

    def __await__(self):
        async def _read():
            await asyncio.sleep(0)
            return copy.deepcopy(self._data[self._key])

        return _read().__await__()

    async def set(self, value: Any) -> None:
        await asyncio.sleep(0)
        self._data[self._key] = copy.deepcopy(value)


class MemoryGroup:
    def __init__(self, data: dict[str, Any], defaults: dict[str, Any]) -> None:
        self._data = data
        self._defaults = defaults

    async def all(self) -> dict[str, Any]:
        await asyncio.sleep(0)
        return copy.deepcopy(self._data)

    async def set(self, value: dict[str, Any]) -> None:
        await asyncio.sleep(0)
        self._data.clear()
        self._data.update(copy.deepcopy(value))

    async def clear(self) -> None:
        await asyncio.sleep(0)
        self._data.clear()
        self._data.update(copy.deepcopy(self._defaults))

    def __getattr__(self, key: str) -> MemoryValue:
        return MemoryValue(self._data, key)


class MemoryConfig:
    def __init__(self) -> None:
        self._global_defaults: dict[str, Any] = {}
        self._user_defaults: dict[str, Any] = {}
        self._global_data: dict[str, Any] = {}
        self._users: dict[int, dict[str, Any]] = {}

    def register_global(self, **defaults: Any) -> None:
        self._global_defaults.update(copy.deepcopy(defaults))
        for k, v in defaults.items():
            self._global_data.setdefault(k, copy.deepcopy(v))

    def register_user(self, **defaults: Any) -> None:
        self._user_defaults.update(copy.deepcopy(defaults))

    def user_from_id(self, user_id: int) -> MemoryGroup:
        uid = int(user_id)
        if uid not in self._users:
            self._users[uid] = copy.deepcopy(self._user_defaults)
        return MemoryGroup(self._users[uid], self._user_defaults)

    def user(self, user: Any) -> MemoryGroup:
        return self.user_from_id(user.id)

    async def all_users(self) -> dict[int, dict[str, Any]]:
        await asyncio.sleep(0)
        return copy.deepcopy(self._users)

    def __getattr__(self, key: str) -> MemoryValue:
        if key in self._global_data or key in self._global_defaults:
            self._global_data.setdefault(key, copy.deepcopy(self._global_defaults.get(key)))
            return MemoryValue(self._global_data, key)
        raise AttributeError(key)


def _install_redbot_stub() -> None:
    if "redbot.core" in sys.modules:
        return

    redbot = types.ModuleType("redbot")
    redbot_core = types.ModuleType("redbot.core")
    redbot_core_bot = types.ModuleType("redbot.core.bot")
    redbot_core_commands = types.ModuleType("redbot.core.commands")

    class _StubConfig:
        @classmethod
        def get_conf(cls, cog: Any, identifier: int, force_registration: bool = False) -> MemoryConfig:
            return MemoryConfig()

    redbot_core.Config = _StubConfig
    redbot_core_bot.Red = dpy_commands.Bot

    # Mirror discord.ext.commands decorators/types for Red unit tests
    for attr in dir(dpy_commands):
        setattr(redbot_core_commands, attr, getattr(dpy_commands, attr))
    redbot_core_commands.Context = dpy_commands.Context
    redbot_core.commands = redbot_core_commands

    sys.modules.setdefault("redbot", redbot)
    sys.modules.setdefault("redbot.core", redbot_core)
    sys.modules.setdefault("redbot.core.bot", redbot_core_bot)
    sys.modules.setdefault("redbot.core.commands", redbot_core_commands)


_install_redbot_stub()

from VoidWatch.commands.cog import VoidWatch  # noqa: E402


class FakeBot:
    """Minimal bot double supporting guild/member/user RAM lookups and DynamicItems."""

    def __init__(self) -> None:
        self.guilds_map: dict[int, SimpleNamespace] = {}
        self.users_map: dict[int, SimpleNamespace] = {}
        self.cogs_map: dict[str, Any] = {}
        self.dynamic_items: list[type] = []
        self.owner_ids: set[int] = {999}
        self.fetch_user = AsyncMock(side_effect=lambda uid: self.users_map.get(uid))

    def get_guild(self, guild_id: int):
        return self.guilds_map.get(guild_id)

    def get_user(self, user_id: int):
        return self.users_map.get(user_id)

    def get_cog(self, name: str):
        return self.cogs_map.get(name)

    def add_dynamic_items(self, *items: type) -> None:
        for item in items:
            if item not in self.dynamic_items:
                self.dynamic_items.append(item)

    def remove_dynamic_items(self, *items: type) -> None:
        for item in items:
            if item in self.dynamic_items:
                self.dynamic_items.remove(item)

    async def add_cog(self, cog: Any) -> None:
        self.cogs_map[type(cog).__name__] = cog

    async def is_owner(self, user: Any) -> bool:
        return getattr(user, "id", None) in self.owner_ids

    def make_guild(self, guild_id: int, name: str = "Test Guild", members: dict[int, Any] | None = None):
        members_dict = dict(members or {})
        guild = SimpleNamespace(
            id=guild_id,
            name=name,
            get_member=lambda uid, _m=members_dict: _m.get(uid),
            _members=members_dict,
        )
        self.guilds_map[guild_id] = guild
        return guild

    def make_user(self, user_id: int, *, send: Any = None, role_ids: tuple[int, ...] = ()):
        send_mock = send if send is not None else AsyncMock()
        user = SimpleNamespace(
            id=user_id,
            name=f"User{user_id}",
            send=send_mock,
            roles=[SimpleNamespace(id=rid) for rid in role_ids],
        )
        self.users_map[user_id] = user
        return user


@pytest.fixture
def fake_bot() -> FakeBot:
    return FakeBot()


@pytest_asyncio.fixture
async def cog(fake_bot: FakeBot, monkeypatch: pytest.MonkeyPatch):
    mem_config = MemoryConfig()
    monkeypatch.setattr(
        "VoidWatch.commands.cog.Config.get_conf",
        lambda *a, **kw: mem_config,
    )
    instance = VoidWatch(fake_bot)
    fake_bot.cogs_map["VoidWatch"] = instance
    # Keep background poller deterministic and offline during unit tests
    from VoidWatch.services.poller import PollResult

    monkeypatch.setattr(
        instance.poller,
        "poll",
        AsyncMock(return_value=PollResult(fissures=[], not_modified=True, source="test", latency_ms=0.0)),
    )
    monkeypatch.setattr(
        instance.extras_poller,
        "poll_needed",
        AsyncMock(return_value=[]),
    )
    await instance.cog_load()
    yield instance
    result = instance.cog_unload()
    if inspect.isawaitable(result):
        await result
