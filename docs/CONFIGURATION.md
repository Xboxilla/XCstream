# Configure XCstream

Run `python xcstream_main.py --setup` in a terminal. Select with arrows and Enter or use a row number. Esc goes back or cancels a check; wait for cleanup. In guided Setup use Space to continue. In full Setup use S for the summary and Enter to save, or Q to leave without saving. Changes take effect on the next launch.

## Decisions that matter

- **Integration:** Standard M3U starts enabled. HDHomeRun and Direct are independent, initially off. A lineup integration needs a configured source. Direct alone does not.
- **Source:** select a local M3U, playlist URL or Xtream Codes server and credentials. Authentication verifies the account, not every stream. A catalog can have no usable streams even after successful authentication. Continue Without Verification saves a configured input without claiming success. A missing required source is a different error. With [Coaxial](COAXIAL.md) you only type its address and the password of your players there.
- **Guide:** choose a file, URL, associated provider guide or None. A curated XMLTV file can accompany a remote playlist. Provider IDs must correspond for program matching. Large inputs can cost time and memory; the size advisory is not rejection.
- **Media and Slate:** Automatic searches for a usable pair. To override, provide both tools from one release. Choose a readable video if using a custom outage Slate. Compatible prepared assets take precedence; playback does not wait for them.
- **Tuners and Buffer:** five slots and a 512 MiB wrap target per session by default. Prefer RAM is off. Budget for simultaneous sessions, temporary media, cache and recordings separately. Never point the scratch directory at recordings, application data or provider files.
- **Network:** streaming port 5004 and dashboard port 5005 must differ. Bind to loopback for local-only use. For LAN use choose a reachable advertised address; do not advertise `0.0.0.0`. Automatic upstream User-Agent leaves FFmpeg's own default in effect.

## Configuration files and overrides

The default file is `XCstream.json` next to the launcher. To inspect defaults, use `python xcstream_main.py --generate-config new-example.json` with a **new** filename. A generated template still needs a source or a Direct-only configuration.

Runtime environment overrides include `XC_SERVER_HOST`, `XC_M3U_HOST`, `XC_PROXY_PORT`, `XC_DASHBOARD_PORT`, `XC_AVAILABLE_TUNERS`, `XC_M3U_PATH`, `XC_XML_PATH`, `XC_DIRECT_ENABLED`, `XC_BUFFER_DIR` and `XC_MAX_BUFFER_MB`. Setup edits the saved settings; check service overrides separately. See `Config.load` for the complete mapping. Avoid putting credentials in shell history.

Persistent data lives under XCstream in macOS Application Support, Windows Local AppData or Linux XDG data home (normally `~/.local/share`). Keep it distinct from temporary buffers. Do not use generated XCstream.m3u or XCstream.xml as inputs.

## Reference: names, defaults and units

For service launches the order is defaults → saved JSON → environment. Explicit launch options such as the paired `--ffmpeg-path` and `--ffprobe-path` take priority for that run. Reopen Setup to edit saved values, not to inspect a service's environment. Restart after changes. Provider and guide **contents** refresh independently of configuration edits.

The left column uses JSON keys. A dash means no corresponding setting in the runtime environment map. Use JSON booleans or, in the environment, `1/0`, `true/false`, `yes/no` or `on/off` without spaces. Remove unwanted variables instead of setting empty strings: a blank number or Boolean can fail startup. KB and MB controls use 1,024 and 1,048,576 bytes. Durations below are **seconds** unless specified. Use Setup for cross-field validation.

### Inputs and network

| Key | Environment | Default and valid input |
|---|---|---|
| `server_host` | `XC_SERVER_HOST` | `0.0.0.0`; local bind address. `::` accepts IPv4 and IPv6 |
| `player_password` | `XC_PLAYER_PASSWORD` | Made at random, 7 letters and numbers. What players sign in with. Setup only makes random ones, so that no two providers share one. `any` accepts every password: only for a single provider. The variable counts for the first provider only |
| `m3u_host` | `XC_M3U_HOST` | Empty: automatic advertised host; use a reachable host, not a URL |
| `proxy_port` | `XC_PROXY_PORT` | 5004; 1–65535 |
| `dashboard_port` | `XC_DASHBOARD_PORT` | 5005; 1–65535, different from streaming |
| `available_tuners` | `XC_AVAILABLE_TUNERS` | 5; 1–64 shared slots |
| `standard_m3u_enabled` | `XC_STANDARD_M3U_ENABLED` | true |
| `hdhomerun_enabled` | `XC_HDHOMERUN` | false |
| `direct_enabled` | `XC_DIRECT_ENABLED` | false |
| `live_source` | `XC_LIVE_SOURCE` | `auto` prefers M3U; alternatives `m3u`, `xtream`, `none` |
| `m3u_path` | `XC_M3U_PATH` | Empty; playlist file or HTTP(S) URL |
| `xtream_server` | `XC_XTREAM_SERVER` | Empty; HTTP(S) server URL |
| `xtream_username` | `XC_XTREAM_USERNAME` | Empty; account name |
| `xtream_password` | `XC_XTREAM_PASSWORD` | Empty; account password |
| `coaxial` | `XC_COAXIAL` | Empty; address of [Coaxial](COAXIAL.md), which then gives the server, user name and tuners. The variable is for the first provider only, and comes before the other source settings |
| `xtream_password` with `coaxial` | `XC_COAXIAL_PASSWORD` | Empty; the password of players in Coaxial |
| `coaxial_provider`, `coaxial_tuners` | — | What Coaxial said last; do not edit |
| `epg_source` | `XC_EPG_SOURCE` | `auto`, `xmltv`, `xtream` or `none` |
| `xmltv_path` | `XC_XML_PATH` | Empty; XMLTV file or HTTP(S) URL |
| `xtream_epg_enabled` | `XC_XTREAM_EPG_ENABLED` | false; provider guide in auto mode without an XMLTV path |
| `upstream_user_agent` | `XC_USER_AGENT` | Empty: default; custom HTTP User-Agent text |
| `failover_method`, `native_backups` | — | Empty string and empty list; use [Setup](FAILOVER.md) to select `native` and maintain 1–5 ordered backups with positive integer connection limits |

Keep at least one interface enabled. M3U and HDHomeRun require a lineup; Direct alone can use `none`. The compatibility name `XC_KMS_DIRECT_ENABLED` is ignored when the canonical Direct key is already saved or `XC_DIRECT_ENABLED` is set. Use `XC_HEADLESS=1` or `--headless` for a non-interactive launch. Without an explicit config path or existing default file, headless bootstrap requires at least one of the M3U path, Xtream server or Direct environment keys and a valid combination of settings. Prefer a saved file.

### Media, storage and monitoring

| Key | Environment | Default and valid input |
|---|---|---|
| `ffmpeg_path`, `ffprobe_path` | `XC_FFMPEG_PATH`, `XC_FFPROBE_PATH` | Empty: automatic; specify both executable paths together |
| `custom_slate_video` | — | Empty; readable video file for Custom Match |
| `buffer_dir` | `XC_BUFFER_DIR` | Empty: `xcstream_buffers` in `/private/tmp` on a Mac, else in the system's temporary folder; choose a writable, dedicated directory for your OS |
| `use_ramdisk` | `XC_USE_RAMDISK` | false; preference, not a guarantee |
| `max_buffer_bytes` | `XC_MAX_BUFFER_MB` | 536870912 bytes; **environment in MiB**, default 512, minimum 16 |
| `log_file` | `XC_LOG_FILE` | Empty: installation's `XCstream.log`; override file path |
| `log_max_bytes` | `XC_LOG_MAX_BYTES` | 10485760 bytes; minimum 65536 |
| `verbose_diagnostics` | `XC_VERBOSE_DIAGNOSTICS` | false |
| `hud_refresh_secs`, `web_refresh_secs` | —, `XC_WEB_REFRESH_SECS` | Both 1; 1–5 |
| `hud_recent_events_rows`, `web_recent_events_rows` | — | 11 (4–50), 21 (10–100) |
| `recent_events_consolidation` | — | true |
| `event_consolidation_minutes` | — | 1; 1–60 whole minutes of inactivity |

### Advanced timing and validation

Leave these values at their defaults unless diagnosing a specific condition. Checks, seconds and byte thresholds are not interchangeable. Crossing a single threshold does not by itself promise recovery at a particular second.

| Key | Environment | Default; minimum or constraint |
|---|---|---|
| `check_interval` | — | 2; ≥0.25 |
| `stall_detect_ticks` | — | 25 checks; ≥1 |
| `stall_active_restart` | — | 45 seconds; Setup requires a value greater than the stall check count |
| `drop_retry_delay` | — | 3; ≥0 |
| `process_terminate_timeout_secs` | `XC_PROCESS_TERMINATE_TIMEOUT` | 3; ≥0.5 |
| `min_serve_bytes` | — | 131072 bytes; 1 through ring capacity |
| `buffer_gate_timeout` | — | 90; ≥1 |
| `codec_max_strikes` | — | 3 attempts; ≥1 |
| `cornered_reprobe` | — | 60; ≥1, retry unknown codec identification |
| `stream_map_timeout` | — | 15; ≥1 |
| `ffprobe_min_bytes` | — | 500000 bytes; ≥1 |
| `provider_name`, `providers` | — | Empty; [several providers](PROVIDERS.md) |
| `epg_poll_interval` | `XC_EPG_POLL_INTERVAL` | 120; ≥5 seconds (Setup displays minutes). At 120 a remote lineup or guide is downloaded once an hour, and sooner after a failure: after 2 minutes at first, then less often, up to 10 minutes, or 30 when the login was refused. Any other value is the time between downloads |
| `epg_parse_deadline` | `XC_EPG_PARSE_DEADLINE` | 300; ≥1, runtime XMLTV parsing. A saved 30, the earlier default, counts as 300 |
| `epg_stop_title_grace_secs` | — | 15; ≥0, stop message only |
| `file_settle_secs` | `XC_SETTLE_SECS` | 3; ≥0 |
| `file_settle_poll` | `XC_SETTLE_POLL` | 0.5; ≥0.05 |
| `file_settle_max_wait` | `XC_SETTLE_WAIT` | 180; ≥1 and ≥poll interval |
| `janitor_interval_secs` | `XC_JANITOR_INTERVAL` | 21600 (6 hours); ≥60 |
| `validator_enabled` | `XC_VALIDATOR` | true |
| `validator_settle_secs` | `XC_VALIDATOR_SETTLE` | 4; ≥0 |
| `validator_min_growth_bytes` | `XC_VALIDATOR_MIN_GROWTH` | 32768 bytes; ≥1 |
| `validator_dead_air_ticks` | `XC_VALIDATOR_DEAD_TICKS` | 2 checks; ≥1 |
| `validator_probe_interval` | `XC_VALIDATOR_PROBE_INTERVAL` | 30; ≥1 |
| `validator_probe_timeout` | `XC_VALIDATOR_PROBE_TIMEOUT` | 8; ≥0.5 |
| `validator_max_concurrent_probes` | `XC_VALIDATOR_PROBE_SLOTS` | 1; 1 through tuner count |
| `validator_progress_period` | `XC_VALIDATOR_PROGRESS_PERIOD` | 1; ≥0.25 |
| `validator_progress_stale_secs` | `XC_VALIDATOR_PROGRESS_STALE` | 3.5; ≥2 × progress period |

Transport output is MPEG-TS. Legacy video-transcoding fields do not enable provider video transcoding. Do not edit generated identity or cache files to change settings.
