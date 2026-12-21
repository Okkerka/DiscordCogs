"""Red-DiscordBot Config schema and constants for VoidWatch."""

from __future__ import annotations

from typing import Any

COG_IDENTIFIER = 95962205126657
SCHEMA_VERSION = 2

MIN_POLL_INTERVAL = 30
MAX_POLL_INTERVAL = 900
DEFAULT_POLL_INTERVAL = 60

MIN_MAX_RULES = 1
MAX_MAX_RULES = 25
DEFAULT_MAX_RULES = 10

MAX_CUSTOM_PRESETS_PER_GUILD = 15

DEFAULT_MIN_REMAINING_MINUTES = 15
DM_FAILURE_PAUSE_THRESHOLD = 2

# Global Config shape:
# allowed_guilds: dict[str, dict[str, Any]]
#   keyed by str(guild_id): {
#       "required_role_id": int | None,
#       "allowed_channel_ids": list[int],
#       "custom_presets": dict[str, {"label": str, "description": str, "code": str}],
#   }
# seen_fissures: dict[str, int]
#   keyed by fissure_id -> unix expiry timestamp
# seen_extras: dict[str, int]
#   keyed by event_key -> unix expiry timestamp
DEFAULT_GLOBAL: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "allowed_guilds": {},
    "poll_interval": DEFAULT_POLL_INTERVAL,
    "max_rules_per_user": DEFAULT_MAX_RULES,
    "seen_fissures": {},
    "seeded": False,
    "seen_extras": {},
    "extras_seeded": False,
}

# Per-user Config shape:
DEFAULT_USER: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "rules": [],
    "paused": False,
    "dm_paused": False,
    "dm_failures": 0,
    "snooze_until": 0,
    "rule_mutes": {},
    "dm_style": "detailed",  # "detailed" | "compact"
    "quiet_hours": {
        "enabled": False,
        "start_hour": 23,
        "start_minute": 0,
        "end_hour": 7,
        "end_minute": 0,
        "utc_offset_minutes": 0,
    },
    "extras": {
        "arbitration": {
            "enabled": False,
            "tiers": ["S", "A"],
            "min_ve_per_min": 0.0,
            "missions": [],
        },
        "invasions": {
            "enabled": False,
            "rewards": ["catalyst", "reactor", "forma", "exilus"],
        },
        "baro": {
            "enabled": False,
            "before_departure_hours": 2,
        },
        "cycles": {
            "enabled": False,
            "cetus_night_lead_minutes": 5,
            "cetus_night": False,
            "cetus_day": False,
            "cambion_states": [],
            "vallis_states": [],
            "duviri_states": [],
        },
    },
    "last_seen_eligible": 0,
    "first_alert_tested": False,
}
