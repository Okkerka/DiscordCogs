"""
Phase-0 characterization tests: Config schema.

Captures the exact identifier, global defaults, guild defaults, and
migration behaviour as they exist today.  Any future refactor that silently
changes these values will fail here.
"""
from __future__ import annotations

import importlib
import sys

import pytest

MODULE_NAME = "TidalPlayerExp.tidalplayer"


@pytest.fixture()
def mod():
    sys.modules.pop(MODULE_NAME, None)
    return importlib.import_module(MODULE_NAME)


# --- Constants ---------------------------------------------------------------

def test_cog_identifier(mod):
    """Config identifier must be isolated for the experimental cog."""
    assert mod.COG_IDENTIFIER == 260904001


# --- Global schema defaults --------------------------------------------------

def test_global_defaults_token_fields(cog):
    """Global OAuth fields must default to None."""
    # register_global was called in __init__; verify via the FakeConfig values
    config = cog.config
    assert config.token_type._value is None
    assert config.access_token._value is None
    assert config.refresh_token._value is None
    assert config.expiry_time._value is None


def test_global_defaults_schema_version(cog):
    """_schema_version must default to None so the migration can detect it."""
    assert cog.config._schema_version._value is None


# --- Guild schema defaults ---------------------------------------------------

def test_guild_default_filter_remixes(cog):
    """filter_remixes must default to True."""
    from unittest.mock import MagicMock
    guild = MagicMock()
    guild.id = 999
    guild_cfg = cog.config.guild(guild)
    assert guild_cfg.filter_remixes._value is True


def test_guild_default_interactive_search(cog):
    """interactive_search must default to False."""
    from unittest.mock import MagicMock
    guild = MagicMock()
    guild.id = 998
    guild_cfg = cog.config.guild(guild)
    assert guild_cfg.interactive_search._value is False


# --- Schema version field presence ------------------------------------------

def test_oauth_field_names_present(mod):
    """OAuth field names referenced in schema/token/handler modules must match stored names."""
    from pathlib import Path

    pkg_root = Path(mod.__file__).resolve().parent
    expected_fields = {"token_type", "access_token", "refresh_token", "expiry_time"}
    for rel_path in ("config_schema.py", "providers/tokens.py", "providers/tidal_handler.py"):
        source = (pkg_root / rel_path).read_text(encoding="utf-8")
        for field in expected_fields:
            assert field in source, (
                f"OAuth field '{field}' missing from {rel_path} — "
                "rename without migration would silently lose credentials"
            )

# --- Migration ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_migration_sets_schema_v3_and_clears_legacy_keys(cog):
    """A never-migrated install (default None) must run the cleanup once."""
    cog.config._schema_version._value = None
    await cog._migrate_config()
    assert cog.config._schema_version._value == 3
    assert cog.config._cleared == [
        ("spotify_client_id",),
        ("spotify_client_secret",),
        ("youtube_api_key",),
    ]


@pytest.mark.asyncio
async def test_migration_is_idempotent(cog):
    """Running migration twice must not raise and must leave version at 3."""
    await cog._migrate_config()
    first_pass = list(cog.config._cleared)
    await cog._migrate_config()
    assert cog.config._schema_version._value == 3
    assert cog.config._cleared == first_pass


@pytest.mark.asyncio
async def test_migration_skips_clearing_for_current_install(cog):
    """An install already at the current schema must not touch stored keys."""
    cog.config._schema_version._value = 3
    await cog._migrate_config()
    assert cog.config._cleared == []
