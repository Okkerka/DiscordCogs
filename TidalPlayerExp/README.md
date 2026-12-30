# TidalPlayerExp

Experimental TIDAL, YouTube, SoundCloud, and Bandcamp playback through native Discord voice. No Java,
Lavalink server, or Red Audio cog is needed. The original `TidalPlayer` folder
is unchanged; this cog has its own configuration and TIDAL login.

## Requirements

- Red 3.5.24 or newer on Python 3.11 or newer. Red owns its `discord.py` version;
  do not install a separate Discord library for this cog.
- The cog requirements from `info.json`, including PyNaCl, davey (Discord DAVE,
  pinned to `davey>=0.1.0,<0.2` for compatibility with Red's `discord.py 2.7.0–2.7.1` —
  `davey 0.2.x` breaks DAVE E2EE and causes silent audio; `setup doctor` flags
  incompatible versions), imageio-ffmpeg, yt-dlp with EJS, and Deno. Downloader
  installs these. Load or reload the cog after installation; it recovers voice
  dependencies that Discord missed before Red made Downloader's library directory
  visible.
- A host with compatible dependency wheels/binaries, permission to run FFmpeg
  and Deno, and outbound Discord voice and media access. No Lavalink host access
  is required. Some restricted hosting plans cannot run native voice.

FFmpeg is initially supplied by imageio-ffmpeg. An administrator may select a
local executable with `IMAGEIO_FFMPEG_EXE`; otherwise an explicitly repaired
cog-local runtime takes precedence over the packaged binary, Conda location,
and `PATH`. Playback never installs or updates binaries.

## Install, switch, and test

Replace `[p]` with your bot prefix and `<repo-name>` with the name you gave the
Downloader repository:

```text
[p]cog install <repo-name> TidalPlayerExp
[p]unload TidalPlayer
[p]unload audio
[p]load TidalPlayerExp
[p]setup doctor
```

No server restart is needed. If doctor reports a dependency as installed but
unavailable, update/reinstall that dependency and reload the cog. A broken or
incompatible native library still needs a working wheel for the host; the cog
never enables voice by skipping crypto imports or encryption checks.
The old and experimental cogs cannot be loaded together. The experiment's new
generic commands also overlap Red Audio. This cog refuses to share voice ownership with another
cog; it never unloads other cogs for you.

If `load`/`reload` keeps the bot typing, do not repeatedly issue the command.
Startup logs identify import, construction, voice, runtime cleanup, configuration,
provider initialization, and registration stages. Cog initialization has a
90-second cancellation deadline (including a bounded 5-second non-fatal
concurrent warmup of FFmpeg, `yt-dlp`, and Deno discovery) and failed loads
release their resources;
shutdown also logs each cleanup stage. A blocked OS/native filesystem operation
can still delay cancellation while its worker safely stops. If the final log is
`startup: cog registered`, the cog's setup returned and Red is still finishing its
own loader bookkeeping. Existing stuck tasks from older code may need one **bot
process restart**, not a server restart, after the update is installed.

Join a voice channel and try:

```text
[p]play <YouTube video URL>
[p]play <SoundCloud track/set or Bandcamp track/album URL>
[p]setup login
[p]play <TIDAL URL or song search>
[p]queue
```

The bot needs Connect and Speak permissions. Playback controls require you to be
in its voice channel. `setup doctor` is owner-only and checks local versions,
voice readiness, FFmpeg features, YouTube dependencies, cached TIDAL login state,
and voice ownership. It does not connect, fetch media, or revalidate credentials.
`setup stats [export|reset]` (owner-only) reports in-memory runtime analytics:
live in-flight/stuck operations, per-stage min/avg/p50/p90/p95/p99/max latencies
and histograms, event-loop lag, cache/prefetch/coalesce hit rates, FFmpeg
copy/encode counts, voice/provider retries, worker slot usage, process resource
metrics, a rolling 60-minute timeline, and recent slow, timeout, or error events.
Run `setup stats export` (or `/setup stats action:export`) to download a full
sanitized JSON report file (no URLs, tokens, guild IDs, track titles, or raw
exceptions).

If voice connects but a track is skipped, run `setup doctor` immediately
after the failure, without reloading. `FFmpeg last failure` gives the most recent
startup failure across the cog's sessions (for example `http_403`, `tls_error`,
or `process_signal_11`) and its exit code. The same safe category is logged;
raw FFmpeg output, signed stream URLs, and request headers are never logged or
saved. Executable availability and encoder support alone do not prove that the
host can reach a media server or decode that particular source.

### Repair without server access

Bot owners can install a persistent FFmpeg/Deno pair entirely through Discord:

```text
[p]setup repair
```

Wait for the success message, then run:

```text
[p]reload TidalPlayerExp
[p]setup doctor
[p]play <YouTube or TIDAL URL>
```

This is intended for a crashing bundled FFmpeg (such as
`process_signal_11 (exit=-11)`) or a Deno executable that disappears after cog
updates. Red's pip target updates can replace Downloader's shared `bin` folder;
the repaired pair lives separately in this cog's persistent data folder and
survives code updates and reloads. No SSH, root access, server restart, or extra
`pipinstall` command is needed for these two binaries.

Repair uses pinned [BtbN FFmpeg 8.1 builds](https://github.com/BtbN/FFmpeg-Builds/releases/tag/autobuild-2026-08-31-13-27)
and [official Deno 2.9.6 builds](https://github.com/denoland/deno/releases/tag/v2.9.6).
It verifies SHA-256 checksums before extraction or execution, checks FFmpeg Opus
encoding and Deno execution, and activates the pair only after validation.
Failed or cancelled repairs leave the previously active pair unchanged. Normal
playback and `doctor` never download, install, or change executable permissions.

Supported repair platforms are Linux x86-64/ARM64 with glibc 2.28 or newer and
Windows x86-64. Other platforms retain normal dependency discovery. Allow
outbound HTTPS to GitHub release downloads, permission to execute files in cog
data, and enough disk space for staging (roughly 150 MB of downloads on Linux,
190 MB on Windows; leave about 1 GB free). A matching healthy runtime is reused.
At cog startup, cleanup retains the active runtime and one backup, and removes
obsolete owned generations and staging files older than 24 hours. Repair itself
does not remove previous generations while the cog may be using their binaries.
An explicit `IMAGEIO_FFMPEG_EXE` setting still takes precedence and is not changed
by repair. Local validation does not guarantee the host can reach every media
provider; retry playback after reloading to verify the original problem.

To return to the original cog:

```text
[p]unload TidalPlayerExp
[p]load audio
[p]load TidalPlayer
```

The original cog's saved configuration remains separate. Do not log out merely
to switch cogs. Update this experiment with `[p]cog update TidalPlayerExp`, update
its requirements when needed, then `[p]reload TidalPlayerExp`. The extractor uses
the newest compatible installed yt-dlp, including Downloader's copy, without
reordering the bot's global import path. Doctor reports that selected version,
not an older shadowing global installation. yt-dlp must be 2026.8.19 or newer.

## Sources and controls

The player uses explicit provider adapters, not arbitrary website extraction.
YouTube Music links use the YouTube adapter. Spotify links are catalog imports,
not direct Spotify audio. Apple Music, Deezer, and Amazon Music are not yet
implemented: adding them requires a catalog-link adapter and playable matching,
not treating subscription streams or short previews as full-song audio.

Provider limitations are distinct from the native voice engine. For example,
[SoundCloud documents off-platform streaming restrictions](https://developers.soundcloud.com/docs/api/),
and [Apple distinguishes subscription playback from preview assets](https://developer.apple.com/documentation/applemusicapi/songs/attributes-data.dictionary).
The [yt-dlp supported-sites list](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md)
is not a guarantee that every site or individual track currently works.

- YouTube video links work without a YouTube API key or TIDAL login. With TIDAL
  authentication, the cog tries a confident catalog match; otherwise it plays
  the original video's audio. If the TIDAL source cannot start, it falls back to
  that same YouTube video. A fallback displays the YouTube title and link.
  Matching requires the complete song title, explicit artist identity, and
  matching recording variants; a shorter title such as "Love" cannot substitute
  for "Love Song", and large duration mismatches against the video are rejected.
  YouTube videos longer than 15 minutes (`> 900s`), explicit mix/compilation
  titles (such as `1 hour`, `full album`, `music mix`, or `DJ set`), and titles
  consisting only of invisible/filler characters skip TIDAL matching and
  recommendations to play directly from YouTube. Duration-based matching and
  skip guards apply when metadata includes duration (YouTube Data API or
  `yt-dlp`); keyless `oEmbed` and flat playlist metadata omit duration until
  audio resolution. Uncertain matches stay on
  YouTube. Use `[p]yplay` to force that outcome deliberately: it searches
  YouTube (or takes one YouTube video link) and never tries the TIDAL catalog.
- TIDAL media links accept `/browse/`, a trailing `/u` share suffix, and ordinary
  trailing slashes. YouTube watch, `youtu.be`, mobile, Music, Shorts, Live and
  embed links are supported, including `youtube-nocookie.com` video embeds.
  Time/tracking parameters do not change which video is queued; they do not
  seek playback. Channel/profile pages and arbitrary redirect links are not media
  links, and unavailable or region-restricted content can still fail.
- YouTube metadata uses a lightweight keep-alive `aiohttp` YouTube Data API v3
  client (no `google-api-python-client` dependency) when a key is configured,
  reading duration from `contentDetails` in the same request. Without an API
  key, it tries YouTube's fast keyless `oEmbed` endpoint first and falls back to
  `yt-dlp` when needed. If flat playlist metadata lacks duration, it is filled
  in when audio is resolved. Unknown/live duration displays `Unknown`, not
  `00:00`; hour-long recordings use `h:mm:ss`.
- A video URL containing `list=` still plays that video only. Use an explicit
  YouTube `/playlist?list=...` URL to request playlist import. Keyless imports
  are capped at 100 items; the optional Data API path supports up to 1,000.
- Public SoundCloud tracks/sets and Bandcamp tracks/albums play their original
  audio without TIDAL login or additional API keys. Collections are capped at
  100 entries and skip malformed/unavailable metadata. Use full `soundcloud.com`
  or `artist.bandcamp.com` links; shortened SoundCloud links and custom Bandcamp
  domains are not supported. SoundCloud private **track** share links ending in
  `/s-...` are supported when SoundCloud grants access through the supplied token.
  The token stays in the in-memory playback reference, is omitted from logs and
  object representations, and is never included in queue/controller links.
  Your original Discord message still contains whatever link you submitted.
  Private playlists, premium-only, DRM-protected, and identified preview formats
  remain unsupported; the cog cannot recover audio a provider withholds.
  Flat collections can have sparse metadata: SoundCloud set titles may use
  track URL slugs, and entries without public track URLs are skipped.
- TIDAL links/search and Spotify-to-TIDAL imports require TIDAL authentication.
  Spotify setup is optional: `[p]setup spotify` and
  `[p]setup spotifylogin`. An optional YouTube Data API key can be configured
  with `[p]setup youtube`.
- Slash `/play` takes only `query`, keeping the existing TIDAL text search.
  Use `/playfrom platform:<tidal|youtube|soundcloud> query:<search>` or
  `[p]playfrom <platform> <search>` to choose a search platform. Explicit
  YouTube/SoundCloud searches queue the top result from that platform, without
  TIDAL login or extra API keys. The choice affects search text only; supplied
  links keep their provider routing, including TIDAL-first YouTube link matching.
  Explicit YouTube/SoundCloud searches are bounded to 300 characters, one
  result, and a 30-second deadline.
- Use the now-playing panel to pause/resume, skip, stop, choose a suggestion, or
  toggle autoplay. Autoplay generates TIDAL tracks only and needs TIDAL login.
- Slash `/play` acknowledges queue admission even for the first song, clearing
  Discord's thinking indicator; the player panel is published separately when
  audio starts. The short acknowledgement is deleted after one minute.
- `[p]stop`, `/stop`, and the controller's **Stop** button share one implementation:
  stop audio, clear the waiting queue, and cancel pending lookups/imports.
  The old `tstop` command has been removed, with no alias.

### Commands

All commands below have prefix and slash versions. The renamed commands do not
keep the old `tplay`, `tqueue`, `tsearch`, `tnowplaying`, `tpl`, or `tidalsetup` aliases.

| Command | Behavior |
| --- | --- |
| `play <link/search>` | Play supported media or search TIDAL. Slash `/play` takes only `query`. |
| `playfrom <platform> <search>` | Search TIDAL, YouTube, or SoundCloud explicitly. Slash `/playfrom` takes `platform` and `query`. |
| `yplay <link/search>` | Force YouTube: search YouTube or play one YouTube video, never a TIDAL catalog match. Rejects playlists and other sites. |
| `playfile` | Attach one audio/video file to the prefix message, or use `/playfile file:<attachment>`. |
| `playnext <link/search>` | Put one track next, without interrupting the current song. Collections use `play`. |
| `queue` | Components V2 panel with current song, numbered waiting songs, durations, requester IDs, paging and refresh. |
| `now` | Resend the now-playing controls. |
| `pause`, `resume`, `skip`, `stop` | Control playback; stop also clears the queue and cancels imports. |
| `remove <index>` | Remove a waiting song. **1 is the next song**, never the current song. Slash: `/remove track index:1`. |
| `remove all`, `clear` | Clear waiting songs and cancel imports without interrupting current audio. Slash: `/remove all` or `/clear`. |
| `move <index> <destination>`, `shuffle` | Reorder waiting songs using the queue's one-based numbers. |
| `volume [0–150]` | Show/set the saved server volume. 0 mutes; 100 is normal. Amplification is peak-limited. |
| `repeat off/track/queue` | Repeat successful playback; skips and failures do not repeat. |
| `seek <seconds or MM:SS or HH:MM:SS>`, `replay` | Seek/restart a finite track, keeping its queue and paused state. |
| `retry` | Resume waiting tracks after the consecutive-failure safeguard halts playback. |
| `autoplay [on/off]` | Show/set automatic TIDAL recommendations; requires Manage Server. |
| `tidalsearch <query>` | Choose from TIDAL search results. |
| `tplaylist list/create/add/remove/play` | Manage the owner's TIDAL playlists (bot owner only). |
| `setup` | Provider login/configuration, doctor, stats, repair and status (bot owner only). |
| `tfilter`, `tinteractive` | Toggle search filtering/interactive selection; requires Manage Server. |
| `musichelp` | Show compact usage guidance. |

Volume changes briefly rebuffer at the current position, using FFmpeg rather than
adding Python-side audio encoding. Live/unknown-length streams return to their
live edge; seek/replay are unavailable for unknown-length sources. At volume 100,
compatible unseeked Opus streams retain the low-CPU copy path. Stop leaves the
idle voice connection for the existing two-minute automatic disconnect.

Uploaded media is limited to **50 MiB** per file (Discord may impose a lower
upload limit). Accepted extensions include MP3, M4A, FLAC, WAV, OGG, Opus, AAC,
AIFF, WMA, MP4, WebM, MKV, MOV, AVI, M4V, MPEG/MPG, MKA, and 3GP. Missing or
generic MIME labels are accepted for these extensions; explicit non-media
labels and unknown extensions are rejected. Video files must contain a decodable
audio track: FFmpeg extracts audio and converts it to Discord Opus, discarding
video, subtitles, and data streams. Uploaded content is restricted to media
container demuxers; embedded network playlists such as DASH/HLS are rejected
even when renamed to a media extension. Only Discord-hosted attachments are accepted,
not arbitrary file URLs.
Signed attachment URLs are private in memory, capped at 1,000 records, expire
after at most 12 hours or their earlier CDN expiry, and are cleared on unload.
Finished, failed, skipped, or removed uploads release their records as soon as
no queued or playing copy needs them. Repeat and seek retain the reference
without extending its signed expiry.
Re-upload an expired file. Files are streamed through FFmpeg, never downloaded
to a song-cache directory. Duration is extracted from the playback process's
input header before showing the controller, without a separate metadata probe;
files whose duration FFmpeg cannot determine still display `Unknown`.
Uploaded files do not trigger autoplay or recommendation searches, and their
controllers omit those controls. The server's autoplay setting for regular music
is unchanged; manually queued tracks still play normally after an upload.
The player panel displays a visual progress bar and a live Discord countdown
(`Ends <t:...:R>`), refreshes in place on an adaptive 10–30 second interval based
on track length (`max(10s, min(30s, duration / 16))`) while playing, and freezes
while paused. Track transitions reuse the existing panel in place when it is
still the latest channel message; seek, replay, and volume rebuffering also
update it in place without reposting.

After updating, reload `TidalPlayerExp` and synchronize this cog's slash commands
using your bot's normal Red slash-command setup. Command names such as `play`,
`stop`, and `setup` must not be registered by another loaded cog.

## Reliability and resource use

Queues hold stable track/video identifiers and display metadata, not expiring
media URLs. A source is resolved lazily when it is about to play; while a track
is playing, the single next queued track may be speculatively prefetched roughly
15 seconds before the current track ends, and prefetch automatically updates or
cancels on mid-song `enqueue`, `playnext`, `remove`, `move`, `shuffle`,
`repeat`, and `pause`/`resume` changes. Each guild has
one serial playback worker and one active FFmpeg process; YouTube, SoundCloud,
and Bandcamp extraction share at most two isolated child processes across the cog.
To cut redundant provider round-trips without inflating memory, TIDAL track
objects are primed into the cache on direct queueing, YouTube matches,
recommendations, and autoplay; background recommendation searches and Last.fm
lookups use separate bounded TTL caches isolated from foreground searches; full
cache buckets purge expired entries before evicting live ones; TIDAL pagination
bounds fetches with known item counts (`num_tracks`/`num_videos`) and uses 2-way concurrent page loads when the
total count is known; and external bulk imports resolve through ordered sliding
windows (up to 8 in-flight), cancelling remaining tasks on stop or a full queue.
No songs are downloaded or cached to disk: yt-dlp runs with downloads and caching
disabled, and FFmpeg outputs audio through a pipe to Discord. There is no song
download folder to periodically clear. FFmpeg's small diagnostic temporary file
is automatically deleted; repair archives are also removed after installation or
failure. This avoids Java/Lavalink overhead but still uses CPU for audio encoding,
RAM for buffers, and network bandwidth per playing guild. It is not a benchmark
claim: test concurrent guilds on your actual host.

Compatible 20 ms stereo 48 kHz Opus packets can be passed through. Other inputs
are encoded to 128 kbps Discord Opus. TIDAL catalog quality labels describe
availability, **not measured source quality or lossless Discord delivery**.
The existing tidalapi source-request default is preserved.

Startup retries use fresh source resolution; a primary gets one retry before
its optional YouTube fallback. Three consecutive failed entries stop automatic
queue progression. Idle empty sessions disconnect after approximately two
minutes. Source startup, extraction, and cleanup have bounded deadlines.
Cancelled voice handshakes retain ownership for cleanup, and stop/close waits
for pending source creation to finish cleaning up before disconnecting.
Late controller updates cannot restore a panel after its queue ends.
Collection imports refresh the controller once after admission rather than
editing it for every queued song. Interactive search prompts bound and escape
catalog text and release their views when cancelled.

OAuth credential fields are saved together in one Config group update, without
changing the stored schema. Login checks discard results from replaced TIDAL
sessions; Spotify callbacks recheck pending state and expiry after token exchange.
TIDAL device-login results cannot restore credentials after logout or unload.
Error logs identify the failing operation and exception type without formatting
provider exceptions.

Private YouTube, age/login-restricted, removed, region-blocked, or rate-limited videos
can still fail. Provider changes may require owner-driven dependency updates.
There is no cookie/login restriction bypass or DRM decryption. Encrypted or
segmented TIDAL track manifests are unsupported by the direct-stream adapter.
Use sources you are authorized to play and respect provider terms.

## Development checks

Use a dedicated Python 3.11+ environment with Red 3.5.24, the cog requirements,
and `tests/requirements-dev.txt` installed:

```text
python -m pytest TidalPlayerExp/tests -q
python -m compileall -q TidalPlayerExp
```

Tests include deterministic voice/provider doubles and local FFmpeg checks.
They do not establish successful playback on a real Discord hosting machine;
the owner must run the voice smoke test above before wider use.
