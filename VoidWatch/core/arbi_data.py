"""Verified Arbitration tier rankings and VE/hr -> VE/min estimates.

Sources:
- `https://browse.wf/supplemental-data/arbyTiers.js` (Arbitration Goons tiers, S–D)
- `https://arbi.guide/` (Expected VE/hr ranges & tile difficulty notes)
- `https://browse.wf/warframe-public-export-plus/ExportRegions.json` (SolNode/ClanNode IDs)
"""

from __future__ import annotations

from dataclasses import dataclass

ARBI_TIERS: tuple[str, ...] = ("S", "A", "B", "C", "D", "F")

ARBI_TIER_COLORS: dict[str, int] = {
    "S": 0xF1C40F,
    "A": 0x2ECC71,
    "B": 0x3498DB,
    "C": 0x9B59B6,
    "D": 0x95A5A6,
    "F": 0x7F8C8D,
}

DEFAULT_F_TIER_VE_HR: tuple[int, int] = (200, 350)

INVASION_REWARD_OPTIONS: tuple[tuple[str, str], ...] = (
    ("catalyst", "Orokin Catalyst"),
    ("reactor", "Orokin Reactor"),
    ("forma", "Forma"),
    ("exilus", "Exilus Adapter"),
    ("mutalist_nav", "Mutalist Alad V Nav"),
)

INVASION_REWARD_LABELS: dict[str, str] = dict(INVASION_REWARD_OPTIONS)

CETUS_STATES: tuple[str, ...] = ("day", "night")
CAMBION_STATES: tuple[str, ...] = ("fass", "vome")
VALLIS_STATES: tuple[str, ...] = ("warm", "cold")
DUVIRI_STATES: tuple[str, ...] = ("joy", "anger", "envy", "sorrow", "fear")


@dataclass(frozen=True, slots=True)
class ArbiNodeMeta:
    """Metadata and expected Vitus Essence yield for an Arbitration node."""

    node_id: str
    name: str
    planet: str
    mission_type: str
    faction: str
    tier: str  # "S" | "A" | "B" | "C" | "D" | "F"
    ve_hr_min: int
    ve_hr_max: int
    difficulty: str = "Unknown"
    note: str = ""

    @property
    def ve_min_low(self) -> float:
        return self.ve_hr_min / 60.0

    @property
    def ve_min_high(self) -> float:
        return self.ve_hr_max / 60.0

    @property
    def ve_min_mid(self) -> float:
        return (self.ve_hr_min + self.ve_hr_max) / 120.0

    @property
    def ve_range_display(self) -> str:
        return f"{self.ve_min_low:.1f}–{self.ve_min_high:.1f} VE/min ({self.ve_hr_min}–{self.ve_hr_max}/hr)"


# All 38 ranked nodes from browse.wf arbyTiers.js + arbi.guide VE/hr & difficulty notes,
# plus additional notable nodes referenced on arbi.guide.
ARBI_NODE_META: dict[str, ArbiNodeMeta] = {
    # --- S-Tier ---
    "SolNode450": ArbiNodeMeta("SolNode450", "Tyana Pass", "Mars", "Mirror Defense", "Corpus/Grineer", "S", 700, 1000, "Hard", "Gas comp ideal; avoid solo-looting void section"),
    "SolNode106": ArbiNodeMeta("SolNode106", "Alator", "Mars", "Interception", "Grineer", "S", 800, 1000, "Hard", "Camp C or D point; avoid gas"),
    "SolNode25": ArbiNodeMeta("SolNode25", "Callisto", "Jupiter", "Interception", "Corpus", "S", 800, 1000, "Hard", "Camp B or C; avoid solo-looting starting door"),
    "SolNode719": ArbiNodeMeta("SolNode719", "Munio", "Deimos", "Mirror Defense", "The Murmur", "S", 600, 900, "Hard", "Loot fast; prebuff motes on both sides"),
    "SolNode64": ArbiNodeMeta("SolNode64", "Umbriel", "Uranus", "Interception", "Grineer", "S", 400, 700, "Hard", "Cave network tile; avoid gas"),
    # --- A-Tier ---
    "SolNode147": ArbiNodeMeta("SolNode147", "Cinxia", "Ceres", "Interception", "Grineer", "A", 600, 800, "Easy", "Very consistent; avoid gas"),
    "SolNode23": ArbiNodeMeta("SolNode23", "Cytherean", "Venus", "Interception", "Corpus", "A", 800, 1000, "Very Hard", "Peak VE/min but demanding; Boar host recommended"),
    "SolNode172": ArbiNodeMeta("SolNode172", "Xini", "Eris", "Interception", "Infested", "A", 800, 1000, "Very Hard", "Peak VE/min but demanding; Boar host recommended"),
    # --- B-Tier ---
    "SolNode167": ArbiNodeMeta("SolNode167", "Oestrus", "Eris", "Infested Salvage", "Infested", "B", 500, 700, "Hard", "Gas ideal; keep A point alive"),
    "ClanNode24": ArbiNodeMeta("ClanNode24", "Sechura", "Pluto", "Defense", "Infested", "B", 450, 550, "Easy", "Avoid gas; protect operative in upper room"),
    "SolNode149": ArbiNodeMeta("SolNode149", "Casta", "Ceres", "Defense", "Grineer", "B", 450, 550, "Easy", "Smooth Grineer tile; avoid gas"),
    "ClanNode22": ArbiNodeMeta("ClanNode22", "Seimeni", "Ceres", "Defense", "Infested", "B", 450, 550, "Easy", "Avoid gas"),
    "ClanNode18": ArbiNodeMeta("ClanNode18", "Akkad", "Eris", "Defense", "Infested", "B", 450, 550, "Easy", "Loot fast; Infested drops despawn quickly"),
    "SolNode164": ArbiNodeMeta("SolNode164", "Kala-azar", "Eris", "Defense", "Infested", "B", 450, 550, "Easy", "Loot fast; avoid gas"),
    "SolNode707": ArbiNodeMeta("SolNode707", "Hyf", "Deimos", "Defense", "Infested", "B", 450, 600, "Easy", "Avoid gas (pops pods); mind 2F doorway"),
    "SolNode211": ArbiNodeMeta("SolNode211", "Ose", "Europa", "Interception", "Corpus", "B", 600, 800, "Easy", "Strong fallback interception; avoid gas"),
    "SolNode42": ArbiNodeMeta("SolNode42", "Helene", "Saturn", "Defense", "Grineer", "B", 400, 550, "Easy", "Easy tile to learn; avoid gas"),
    "SolNode195": ArbiNodeMeta("SolNode195", "Hydron", "Sedna", "Defense", "Grineer", "B", 400, 550, "Easy", "Easy tile to learn; avoid gas"),
    "SolNode408": ArbiNodeMeta("SolNode408", "Belenus", "Void", "Defense", "Corrupted", "B", 450, 550, "Medium", "Avoid gas; drop icons may offset"),
    "SolNode402": ArbiNodeMeta("SolNode402", "Taranis", "Void", "Defense", "Corrupted", "B", 450, 550, "Medium", "Avoid gas; drop icons may offset"),
    # --- C-Tier ---
    "SolNode412": ArbiNodeMeta("SolNode412", "Mithra", "Void", "Interception", "Corrupted", "C", 600, 750, "Easy", "Camp below or atop bridge; avoid gas"),
    "ClanNode2": ArbiNodeMeta("ClanNode2", "Coba", "Earth", "Defense", "Infested", "C", 400, 550, "Hard", "Large tile; parkour helps; avoid gas"),
    "SolNode46": ArbiNodeMeta("SolNode46", "Spear", "Mars", "Defense", "Grineer", "C", 450, 550, "Hard", "Roll smaller starting room; operative fragile"),
    "ClanNode8": ArbiNodeMeta("ClanNode8", "Kadesh", "Mars", "Defense", "Infested", "C", 450, 550, "Hard", "Roll smaller starting room; avoid gas"),
    "SolNode212": ArbiNodeMeta("SolNode212", "Paimon", "Europa", "Defense", "Corpus", "C", 450, 550, "Easy", "Avoid gas"),
    "SolNode22": ArbiNodeMeta("SolNode22", "Tessera", "Venus", "Defense", "Corpus", "C", 450, 550, "Easy", "Avoid gas"),
    "SolNode224": ArbiNodeMeta("SolNode224", "Odin", "Mercury", "Interception", "Grineer", "C", 500, 700, "Easy", "Best tile to learn Cyte-09; avoid gas"),
    "SolNode26": ArbiNodeMeta("SolNode26", "Lith", "Earth", "Defense", "Grineer", "C", 400, 550, "Hard", "Large tile; avoid gas"),
    "ClanNode6": ArbiNodeMeta("ClanNode6", "Larzac", "Europa", "Defense", "Infested", "C", 450, 550, "Easy", "Avoid gas"),
    "SolNode122": ArbiNodeMeta("SolNode122", "Stephano", "Uranus", "Defense", "Grineer", "C", 450, 550, "Easy", "Sealab tile; avoid gas"),
    "SolNode72": ArbiNodeMeta("SolNode72", "Outer Terminus", "Pluto", "Defense", "Corpus", "C", 450, 550, "Easy", "Avoid gas"),
    # --- D-Tier ---
    "SolNode130": ArbiNodeMeta("SolNode130", "Lares", "Mercury", "Defense", "Infested", "D", 550, 625, "Very Easy", "Low active spawns (slow waves); avoid gas"),
    "ClanNode15": ArbiNodeMeta("ClanNode15", "Sangeru", "Sedna", "Defense", "Infested", "D", 550, 625, "Very Easy", "Low active spawns (slow waves); avoid gas"),
    "SolNode85": ArbiNodeMeta("SolNode85", "Gaia", "Earth", "Interception", "Grineer", "D", 400, 500, "Easy", "Avoid gas; delay kills on standard tile"),
    "SolNode18": ArbiNodeMeta("SolNode18", "Rhea", "Saturn", "Interception", "Grineer", "D", 550, 625, "Very Easy", "Low active spawns; avoid gas"),
    "SolNode305": ArbiNodeMeta("SolNode305", "Stöfler", "Lua", "Defense", "Grineer", "D", 400, 500, "Very Hard", "Map shifts twice; fast despawns"),
    "ClanNode4": ArbiNodeMeta("ClanNode4", "Sinai", "Jupiter", "Defense", "Infested", "D", 400, 500, "Very Hard", "Avoid solo-looting starting door"),
    "SolNode125": ArbiNodeMeta("SolNode125", "Io", "Jupiter", "Defense", "Corpus", "D", 400, 500, "Very Hard", "Avoid solo-looting starting door"),
    # --- Extra nodes documented on arbi.guide (unranked in arbyTiers.js) ---
    "SolNode17": ArbiNodeMeta("SolNode17", "Proteus", "Neptune", "Defense", "Corpus", "D", 400, 500, "Very Hard", "Hard defense tile"),
    "SolNode28": ArbiNodeMeta("SolNode28", "Cerberus", "Pluto", "Interception", "Corpus", "C", 450, 550, "Easy", "Cannot roll small Corpus outpost tile"),
    "SolNode172_alt": ArbiNodeMeta("SolNode172_alt", "Berehynia", "Sedna", "Interception", "Grineer", "F", 200, 400, "Easy", "Poor VE/hr for an interception tile"),
    "SolNode21_alt": ArbiNodeMeta("SolNode21_alt", "Gulliver", "Phobos", "Defense", "Corpus", "D", 400, 500, "Very Hard", "Hard defense tile"),
    "ClanNode10_alt": ArbiNodeMeta("ClanNode10_alt", "Romula", "Venus", "Defense", "Infested", "D", 400, 500, "Very Hard", "Hard defense tile"),
}

# Remove synthetic _alt IDs from node_id lookups; index by normalized node name for warframestat/HTML matching
NAME_TO_ARBI_META: dict[str, ArbiNodeMeta] = {
    meta.name.lower().replace("ö", "o"): meta
    for meta in ARBI_NODE_META.values()
}
NAME_TO_ARBI_META.update({meta.name.lower(): meta for meta in ARBI_NODE_META.values()})


def lookup_arbi_meta(
    *,
    node_id: str | None = None,
    node_name: str | None = None,
    overrides: dict[str, ArbiNodeMeta] | None = None,
) -> ArbiNodeMeta | None:
    """Look up Arbitration metadata by SolNode/ClanNode ID or display node name."""
    if node_id:
        if overrides and node_id in overrides:
            return overrides[node_id]
        if node_id in ARBI_NODE_META and not node_id.endswith("_alt"):
            return ARBI_NODE_META[node_id]
    if node_name:
        key = node_name.strip().lower()
        key_ascii = key.replace("ö", "o")
        if overrides:
            for meta in overrides.values():
                m_key = meta.name.lower()
                if m_key == key or m_key.replace("ö", "o") == key_ascii:
                    return meta
        return NAME_TO_ARBI_META.get(key) or NAME_TO_ARBI_META.get(key_ascii)
    return None
