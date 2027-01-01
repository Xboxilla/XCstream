# Changelog

## Unreleased

- Added Coaxial as a source: type its address and player password, and its providers and their number of connections are used. See [Coaxial](docs/COAXIAL.md).
- Added more than one provider in one XCstream, each with its own source, guide and tuners, and a tab for each in the terminal. See [several providers](docs/PROVIDERS.md).
- All providers are at the same address and ports. The user name chooses the provider. See [in your player](docs/PROVIDERS.md#in-your-player).
- A provider that answers a channel with text, an HLS list or a very short stream is no longer asked for it thousands of times a second. FFmpeg does not reconnect by itself. XCstream opens a source again at once when it ended after 10 seconds or more, else with its usual waits.
- No video is lost any more when the ring buffer starts over: the writer waits for the reader, for 2 seconds at most.
- A source that plays one file after another goes on without a pause, or after 1 to 2 seconds if the provider sends nothing ahead.
- A source is opened again within seconds when the provider numbers its streams anew, or when the picture stops and the sound goes on. If the picture does not come back, there is a Slate.
- HLS is recognized at any address. Of several qualities only the best is loaded.
- XCstream can listen on IPv6 addresses.
- A tuner is released when the player leaves while there is no video, also during tuning and Slate.
- Remote lineups and guides are downloaded once an hour instead of every two minutes, while the check interval is at its default.
- Added movies, episodes and catch-up, passed straight from the provider to the player with skipping. Each takes a tuner and has one connection to the provider, never two. See [integrations](docs/INTEGRATIONS.md#xtream-players).
- A movie, an episode or catch-up that a player takes in large parts counts as playing in between, and keeps its tuner, until 60 seconds after the player has played what it took. The position is where the player is in it, no longer how much of the file it took. A player that is paused for 10 minutes no longer keeps its tuner.
- Catch-up in MPEG-TS plays with one clock from start to end when the clock inside the provider's recording jumps. Players took the last time minus the first for the length and showed 14 hours for half an hour.
- Added an Xtream login for players, for an Xtream or an M3U source, on both ports.
- Everyone who watches the same lineup channel shares one tuner and one provider connection. This includes HDHomeRun. Direct is unchanged. A player that comes back at once, or changes the channel, does not open a second connection.
- Added terminal pages for live (`L`), VOD (`V`), catch-up (`C`) and login info (`I`).
- The playlist has the provider's own channel numbers and guide IDs, without `xc-`, and the names of Xtream groups. `/watch/xc-…` works as before. Channels of an M3U without a number or guide ID keep their ID when the list changes. **Those IDs change once.**
- The playlist has catch-up tags, and movies that play as movies. Commas and single quotes in M3U attributes are read.
- A downloaded lineup in which no channel has an address, only text such as "Account expired", no longer replaces the last good one.
- Live keeps every audio track that has sound, in the source's order, instead of one.
- Setup closes or launches by itself 20 seconds after saving, and stops on SIGINT.
- The start no longer waits for DNS, which took up to two minutes on some Macs.
- The Janitor leaves the FFmpeg processes of another running XCstream alone.
- Large guides get 300 seconds instead of 30, also in Setup.
- Empty `XC_` variables count as not set. More settings have a variable.
- On Linux and Windows the default buffer folder is in the system's temporary folder, not in `/private/tmp`.
- A warning when the Xtream account allows fewer connections than there are tuners. A provider that refuses is asked less and less often.
- The terminal and the dashboard show NO CHANNELS when the lineup is empty. A narrow terminal leaves out whole numbers instead of cutting them. Setup keeps a login that did not work, so that it can be corrected, and says when the guide goes with the old source.
- Every provider has one page in Setup with its name, source, guide, tuners, user name and password. The user name can be changed. A damaged `XCstream.json` is named, and kept when Setup replaces it.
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
