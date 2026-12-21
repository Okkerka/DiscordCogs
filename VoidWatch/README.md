# VoidWatch

High-efficiency **Red-DiscordBot** cog (`3.5.24+`, Python `3.11+`, zero extra pip dependencies) for **DM-only Warframe alerting** (Void Fissures, Arbitrations, Rare Invasions, Baro Ki'Teer, and Open-World/Duviri cycles), strictly gated by owner-configured Discord servers.

## Key Features

- **Strict Server Gate & Server-Only Setup:** Stays completely dormant (0 HTTP requests) until the owner adds at least one allowed server with `[p]vwset addserver`. Users configure alerts exclusively inside an allowed server using `/voidwatch` (aliases: `vw`, `fissure`; ephemeral on slash), while alerts arrive strictly via DM.
- **O(1) RAM Membership & Optional Role/Channel Gates:** Eligibility is checked in memory via `guild.get_member(user_id)` with zero Discord REST calls. Optionally require a specific role (`[p]vwset role`) or restrict setup commands to specific channels (`[p]vwset channel`).
- **Dual-Source Resilient Poller:** Polls `https://api.warframestat.us/pc/fissures` with conditional `ETag`/`If-None-Match` (`304 Not Modified`) and automatically falls back to official DE `https://api.warframe.com/cdn/worldState.php` (both `ActiveMissions` and `VoidStorms`) on HTTP errors, timeouts, or stale snapshots.
- **Expiry-Aligned Adaptive Polling & Cold-Start Safety:** Aligns polls ~15s after the earliest active fissure expiry, makes 0 requests when idle, and cold-seeds active fissures and world events on first boot.
- **In-Memory Inverted-Index Matcher:** Indexes active rules by `(mode, tier, mission_type)` with wildcards and write-through persistence to Red `Config`. Zero disk reads during polling.
- **Smart Coalesced DMs + Zero-RAM Buttons:** Multiple matching fissures are batched into one Components V2 DM with `<t:EXPIRY:R>` live timestamps, Compact/Detailed styles, Quiet Hours (with Missed Recap buffer), Auto-Test DM on first rule save, a closed-DM (`50007`) circuit breaker, and stateless `discord.ui.DynamicItem` buttons (`Snooze 1h`, `Snooze 4h`, `Mute Rule 2h`, `Pause All`) that use **0 bytes** of `ViewStore` memory per DM and survive restarts.
- **Arbitrations & World Alerts (DM-Only):**
  - **Arbitrations:** Parses `browse.wf/arbys.txt` (with `warframestat.us` fallback), `arbyTiers.js` tiers (`S`–`F`), and `arbi.guide` expected **Vitus Essence/min** & difficulty notes — filter by tier, min VE/min, or mission.
  - **Rare Invasions:** Orokin Catalyst, Orokin Reactor, Forma, Exilus Adapter, Mutalist Alad V Nav Coordinate.
  - **Baro Ki'Teer:** Arrival alert + configurable departure reminder (default 2h before exit).
  - **Open-World & Duviri Cycles:** Plains of Eidolon (`Day` + `Night` with configurable lead-time warning), Cambion Drift (`fass`/`vome`), Orb Vallis (`warm`/`cold`), and Duviri Spirals (`joy`/`anger`/`envy`/`sorrow`/`fear`).
- **Meta Presets, Server Preset Packs & `VW1:` Share Codes:** One-click starter rules plus owner-curated `[p]vwset preset` packs and bomb-safe `VW1:` import/export codes.

## Folder Structure

```text
VoidWatch/
├── info.json
├── __init__.py          # Cog setup entrypoint
├── README.md
├── core/                # Config schema, Warframe/Arbi lookup data, models, inverted-index matcher
├── services/            # Dual-source fissure poller, extras/arbi poller, gated DM notifier
├── ui/                  # Components V2 views, modals, and zero-RAM DynamicItem DM buttons
├── commands/            # Cog lifecycle/orchestration + user & owner command mixins
└── tests/               # pytest + pytest-asyncio suite
```

## First-Time Setup

1. Load the cog and enable slash commands:
   ```text
   [p]load VoidWatch
   [p]slash enablecog VoidWatch
   [p]slash sync
   ```
2. Inside the Discord server you want to enable, run:
   ```text
   [p]vwset addserver
   ```
3. *(Optional)* Restrict to a role or channel in that server:
   ```text
   [p]vwset role @Warframe
   [p]vwset channel #bot-commands
   ```

## Commands

### User (Allowed Servers Only)
- `/voidwatch settings` (prefix: `[p]voidwatch`, aliases: `vw`, `fissure`) — Open the interactive Components V2 alert dashboard (rules, World Alerts, Missed Recap, presets).
- `/voidwatch now` — Browse currently active fissures from RAM cache (0 API calls).
- `/voidwatch arbi` — View live Arbitration & upcoming S/A-tier schedule with estimated VE/min.
- `/voidwatch reset` — Clear all saved rules and preferences.

### Owner (`[p]vwset`, alias: `wfset`)
- `[p]vwset addserver` — Add the current server (server-only; warns if `members` intent is disabled).
- `[p]vwset removeserver [guild_id]` — Remove an allowed server.
- `[p]vwset servers` — List allowed servers, gates, and preset counts.
- `[p]vwset role [role]` — Set or clear the required role for the current server.
- `[p]vwset channel [channel]` — Toggle or clear allowed setup channels for the current server.
- `[p]vwset preset add <label> <VW1:...> [description]` / `remove <label>` / `list` — Manage custom server preset packs.
- `[p]vwset why <user>` — Debug why a user did or did not receive alerts.
- `[p]vwset interval <seconds>` — Set polling interval (`30–900`, default `60`).
- `[p]vwset maxrules <count>` — Set max rules per user (`1–25`, default `10`).
- `[p]vwset status` — View poller telemetry, world feed stats, `304` hit rate, and intents health.
- `[p]vwset poll` — Force an immediate fissure & world-alert poll (bypassing ETag).
- `[p]vwset prune [days]` — Delete saved records for ineligible users older than `days` days (default `30`).
- `[p]vwset testmatch <mode> <tier> <mission> [node]` — Dry-run match simulation (no DMs sent).

## Running Tests

From the repository root:

```text
python -m compileall -q VoidWatch
python -m pytest VoidWatch/tests --import-mode=importlib -q -o asyncio_default_fixture_loop_scope=function
```
