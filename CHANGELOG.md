# Changelog

## Unreleased

- A provider that answers a channel with text, an HLS list or a very short stream is no longer asked for it thousands of times a second. FFmpeg does not reconnect by itself. XCstream opens a source again at once when it ended after 10 seconds or more, else with its usual waits.
- No video is lost any more when the ring buffer starts over: the writer waits for the reader, for 2 seconds at most.
- A source that plays one file after another goes on without a pause, or after 1 to 2 seconds if the provider sends nothing ahead.
- A source is opened again within seconds when the provider numbers its streams anew, or when the picture stops and the sound goes on. If the picture does not come back, there is a Slate.
- HLS is recognized at any address. Of several qualities only the best is loaded.
- XCstream can listen on IPv6 addresses.
- A tuner is released when the player leaves while there is no video, also during tuning and Slate.
- Remote lineups and guides are downloaded once an hour instead of every two minutes, while the check interval is at its default.
- A downloaded lineup in which no channel has an address, only text such as "Account expired", no longer replaces the last good one.
- Commas and single quotes in M3U attributes are read, and `#EXTGRP` groups. A logo is kept when the login is only part of a word in its address.
- Live keeps every audio track that has sound, in the source's order, instead of one.
- Setup closes or launches by itself 20 seconds after saving, and stops on SIGINT.
- The start no longer waits for DNS, which took up to two minutes on some Macs.
- The Janitor leaves the FFmpeg processes of another running XCstream alone.
- Large guides get 300 seconds instead of 30, also in Setup.
- Empty `XC_` variables count as not set. More settings have a variable.
- On Linux and Windows the default buffer folder is in the system's temporary folder, not in `/private/tmp`.
- A warning when the Xtream account allows fewer connections than there are tuners. A provider that refuses is asked less and less often.
- The terminal and the dashboard show NO CHANNELS when the lineup is empty. A narrow terminal leaves out whole numbers instead of cutting them. Setup keeps a login that did not work, so that it can be corrected, and says when the guide goes with the old source.
- Direct accepts UTF-8 names. The RAM buffer never uses a `/tmp` that is on disk.

## XCstream v0.10.0-beta

- Reduced CPU work in the MPEG-TS timing observer while preserving the existing recovery decisions. See [paired measurements](docs/QUALIFICATION.md).
- Separated Xtream Codes authentication from catalog quality. Usable entries survive malformed neighbours; repeated identical advisories are suppressed. An offline configured source can recover on a scheduled refresh.
- Improved matched Slate preparation after startup recovery. The first successful READY can show Recovered, while later recoveries remain separate events.
- Improved multilingual display, idle tuner cleanup and guide correction reporting.
- Added optional [native lineup backups](docs/FAILOVER.md), per-backup connection limits and failover labels on successful acquisition or recovery.
- Kept health supervision active during asynchronous retries for unknown codecs. Matched Slate creation now reports elapsed time instead of announcing pending work.
- Changed HTTP(S) inputs with a `.m3u8` path to let the HLS reader handle playlist endings. Continuous MPEG-TS retains EOF reconnects.
- Opened the application source under GPL-3.0-only. See the [operator guide](docs/USER_GUIDE.md) and [contribution policy](CONTRIBUTING.md).
- Added a stable source launcher, a portable source verification gate and contributor documentation. The earlier source launcher remains available for compatibility.

See [previous binary releases](https://github.com/Xboxilla/XCstream/releases) for version-specific notes.
