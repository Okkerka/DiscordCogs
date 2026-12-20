"""Owner-only Spotify OAuth callback modal and login view."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from ..providers.tidal_handler import log_provider_failure
from .embeds import error_embed as _error_embed, success_embed as _success_embed
from .interactions import safe_defer, safe_send_response

if TYPE_CHECKING:
    from ..tidalplayer import TidalPlayerExp

SPOTIFY_LOGIN_TTL = 600.0


class SpotifyLoginError(ValueError):
    """A safe, user-facing Spotify OAuth validation error."""


class SpotifyCallbackModal(discord.ui.Modal):
    def __init__(self, cog: "TidalPlayerExp", owner_id: int):
        super().__init__(title="Complete Spotify login", timeout=SPOTIFY_LOGIN_TTL)
        self.cog = cog
        self.owner_id = owner_id
        self.callback_url = discord.ui.TextInput(
            label="Redirected URL",
            placeholder="http://127.0.0.1:2402/callback?code=...&state=...",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=2000,
        )
        self.add_item(self.callback_url)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if (
            interaction.user.id != self.owner_id
            or not await self.cog.bot.is_owner(interaction.user)
        ):
            await safe_send_response(
                interaction,
                "Only the bot owner who started this login can complete it.",
                ephemeral=True,
            )
            return

        if not await safe_defer(interaction, ephemeral=True, thinking=True):
            return
        try:
            await self.cog._complete_spotify_login(
                self.owner_id,
                str(self.callback_url.value),
            )
        except SpotifyLoginError as error:
            embed = _error_embed(str(error))
        except Exception as error:
            log_provider_failure("Spotify", "OAuth completion", error)
            embed = _error_embed("Spotify authentication failed. Start the login again.")
        else:
            embed = _success_embed("Spotify authentication successful!")
        try:
            await interaction.edit_original_response(embed=embed)
        except (discord.NotFound, discord.HTTPException):
            pass


class SpotifyLoginView(discord.ui.View):
    def __init__(self, cog: "TidalPlayerExp", owner_id: int, state: str):
        super().__init__(timeout=SPOTIFY_LOGIN_TTL)
        self.cog = cog
        self.owner_id = owner_id
        self.state = state
        self.message: discord.Message | None = None
        button = discord.ui.Button(
            label="Finish Spotify login",
            style=discord.ButtonStyle.primary,
            custom_id="tidalplayer:spotify-login:v1",
        )
        button.callback = self._open_modal
        self.add_item(button)

    async def _open_modal(self, interaction: discord.Interaction) -> None:
        if (
            interaction.user.id != self.owner_id
            or not await self.cog.bot.is_owner(interaction.user)
        ):
            await safe_send_response(
                interaction,
                "Only the bot owner who started this login can complete it.",
                ephemeral=True,
            )
            return
        pending = self.cog._spotify_login_states.get(self.owner_id)
        if (
            self.cog._spotify_login_views.get(self.owner_id) is not self
            or pending is None
            or pending[0] != self.state
        ):
            await safe_send_response(
                interaction,
                "This Spotify login has expired. Start a new one.",
                ephemeral=True,
            )
            return
        try:
            await interaction.response.send_modal(
                SpotifyCallbackModal(self.cog, self.owner_id)
            )
        except (discord.NotFound, discord.InteractionResponded, discord.HTTPException):
            pass

    async def on_timeout(self) -> None:
        if self.cog._spotify_login_views.get(self.owner_id) is self:
            self.cog._spotify_login_views.pop(self.owner_id, None)
            pending = self.cog._spotify_login_states.get(self.owner_id)
            if pending is not None and pending[0] == self.state:
                self.cog._spotify_login_states.pop(self.owner_id, None)
        for child in self.children:
            if isinstance(discord.ui.Button, type) and isinstance(child, discord.ui.Button):
                child.disabled = True
        msg = self.message
        self.message = None
        if msg is not None:
            try:
                await msg.edit(view=self)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        self.stop()
