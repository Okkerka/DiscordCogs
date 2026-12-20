"""Guards for component callbacks that must survive a stale interaction token."""
from __future__ import annotations

from typing import Any

import discord

__all__ = ["safe_defer", "safe_followup", "safe_send_response"]


def _already_acknowledged(error: BaseException) -> bool:
    return isinstance(error, discord.InteractionResponded) or (
        isinstance(error, discord.HTTPException) and getattr(error, "code", None) == 40060
    )


async def safe_defer(interaction: discord.Interaction, **kwargs: Any) -> bool:
    """Acknowledge an interaction; return False when its token is already gone."""
    response = getattr(interaction, "response", None)
    if response is None:
        return True
    is_done = getattr(response, "is_done", None)
    if callable(is_done):
        try:
            if is_done():
                return True
        except Exception:
            pass
    defer = getattr(response, "defer", None)
    if defer is None:
        return True
    try:
        await defer(**kwargs)
    except discord.NotFound:
        return False
    except (discord.InteractionResponded, discord.HTTPException) as error:
        if _already_acknowledged(error):
            return True
        return False
    return True


def _stop_attached_view(kwargs: dict[str, Any]) -> None:
    view = kwargs.get("view")
    if view is not None and hasattr(view, "stop"):
        view.stop()


async def _send_followup_status(interaction: discord.Interaction, *args: Any, **kwargs: Any) -> bool:
    followup = getattr(interaction, "followup", None)
    send = getattr(followup, "send", None) if followup is not None else None
    if send is None:
        _stop_attached_view(kwargs)
        return False
    try:
        await send(*args, **kwargs)
    except (discord.NotFound, discord.HTTPException):
        _stop_attached_view(kwargs)
        return False
    return True


async def safe_send_response(interaction: discord.Interaction, *args: Any, **kwargs: Any) -> bool:
    """Send an initial interaction response, absorbing stale tokens and HTTP errors."""
    response = getattr(interaction, "response", None)
    if response is None:
        _stop_attached_view(kwargs)
        return False
    is_done = getattr(response, "is_done", None)
    if callable(is_done):
        try:
            if is_done():
                return await _send_followup_status(interaction, *args, **kwargs)
        except Exception:
            pass
    send_message = getattr(response, "send_message", None)
    if send_message is None:
        _stop_attached_view(kwargs)
        return False
    try:
        await send_message(*args, **kwargs)
    except (discord.InteractionResponded, discord.HTTPException) as error:
        if _already_acknowledged(error):
            return await _send_followup_status(interaction, *args, **kwargs)
        _stop_attached_view(kwargs)
        return False
    except discord.NotFound:
        _stop_attached_view(kwargs)
        return False
    return True


async def safe_followup(interaction: discord.Interaction, *args: Any, **kwargs: Any) -> Any | None:
    """Send a followup message safely, stopping any attached view on failure."""
    followup = getattr(interaction, "followup", None)
    send = getattr(followup, "send", None) if followup is not None else None
    if send is None:
        view = kwargs.get("view")
        if view is not None and hasattr(view, "stop"):
            view.stop()
        return None
    try:
        return await send(*args, **kwargs)
    except (discord.NotFound, discord.HTTPException):
        view = kwargs.get("view")
        if view is not None and hasattr(view, "stop"):
            view.stop()
        return None
