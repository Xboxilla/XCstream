<p align="center"><img src="https://raw.githubusercontent.com/Xboxilla/XCstream/main/assets/XCstream-Logo.png" alt="XCstream" width="600"></p>

# XCstream v0.9.12-beta

**Standalone, DVR-first MPEG-TS continuity and recovery middleware.**

XCstream connects upstream Live TV sources to downstream players and media
servers, preserving sessions through upstream interruptions. Native video and
audio use stream-copy, with intelligent validation, automatic recovery and
codec-matched outage protection. Lightweight, multi-tuner operation is independent
of any particular provider or media server.

XCstream is proprietary and closed-source. Copyright © 2026 Eyal Benedek.
All rights reserved. See [LICENSE-XCSTREAM.md](LICENSE-XCSTREAM.md).

## What's new

- **Authenticated updates:** an optional startup Update Manager verifies release
  signatures and complete native packages before an explicitly approved update.
- **Release information:** authenticated WHAT'S NEW highlights in the Update
  Manager and a nonblocking update notification in the Web Dashboard.
- **Clearer monitoring:** Recovered terminology and INFO-level routine STALLED
  records, with STALL PANIC still WARN. Streaming and recovery are unchanged.

Read the [release notes](RELEASE.md) for details.

## Download and install

Download [v0.9.12-beta](https://github.com/Xboxilla/XCstream/releases/tag/v0.9.12-beta)
and `SHA256SUMS`. Select the native ZIP matching your operating system and processor:

| Operating system | AMD64 / Intel | ARM64 |
|---|---|---|
| macOS | `darwin-amd64` | `darwin-arm64` (Apple Silicon) |
| Linux | `linux-amd64` | `linux-arm64` |
| Windows | `windows-amd64` | `windows-arm64` |

Verify the ZIP checksum before extracting. Keep the executable, `bin`,
documentation, license and notices together. Linux also requires the included
`_internal` directory beside the executable, glibc 2.35 or newer, and a system
font usable by Fontconfig (for example Ubuntu's `fonts-dejavu-core`).

Packages include matching Jellyfin FFmpeg and ffprobe. No separate Python
installation or Docker environment is required.

```sh
# Linux AMD64, inside the extracted package
chmod +x XCstream-0.9.12-beta-linux-amd64 bin/ffmpeg bin/ffprobe
./XCstream-0.9.12-beta-linux-amd64
```

On Apple Silicon, run `./XCstream-0.9.12-beta-darwin-arm64`; use `darwin-amd64`
on Intel Macs. On Windows, run `XCstream-0.9.12-beta-windows-amd64.exe` or the
matching `windows-arm64.exe`.

These beta binaries are unsigned and not notarized. After verifying the package,
macOS may require approval in System Settings → Privacy & Security for XCstream
and its bundled tools. Windows may display SmartScreen. Do not disable system
security globally. Trusted macOS packages may have quarantine removed **only from
inside the verified, extracted package directory**:

```sh
xattr -dr com.apple.quarantine .
```

## Configure and connect

First interactive launch opens Setup. Use `--setup` to edit an existing
configuration. Configuration defaults to `XCstream.json` beside the executable;
use a writable location or specify `--config /path/XCstream.json`.

- **Source:** Xtream Codes credentials, an M3U file, or an HTTP/HTTPS playlist URL.
- **Guide:** optional XMLTV file or URL, or the associated provider Guide.
- **Integration:** independently enable Standard M3U, Direct or HDHomeRun.

Standard M3U and HDHomeRun require a Source. Direct-only operation does not
require a playlist or Guide. All integrations share XCstream's tuner pool.
XCapi is a Live TV input—not a VOD, Series or catch-up service.

Setup displays the applicable connection URLs. Standard output uses
`/playlist.m3u` and `/epg.xml`; `/dashboard` provides browser-based monitoring.
The Web Dashboard is not a configuration editor.

Any application that can send the supported headers and consume MPEG-TS can use
`/direct`. See the [Direct integration contract](KERNEL-MEDIA-SERVER.md).
Keep listeners on a trusted network; Direct is not a public authenticated ingest
endpoint.

For unattended operation:

```sh
./XCstream-0.9.12-beta-linux-amd64 --headless --config /path/XCstream.json
```

Headless mode never prompts. Run under a dedicated user and allow graceful
shutdown. XCstream protects downstream DVR sessions but does not itself schedule
or store recordings. Do not upgrade or replace an installation during recordings.

## Software updates

The Update Manager defaults to **Launch current version**. It never updates an
active streaming session. Updates retain the previous application bundle and
preserve configuration, logs, Guide data and Slate cache. Keep the original
launch executable and its `.xcstream-updates` directory together; do not move a
versioned executable out of that directory or remove bundles during operation.

Headless, service and Docker deployments never prompt, install or restart
automatically. Continue updating containers through their existing deployment
mechanism. The Dashboard notification links to release information only.

Upgrades from v0.9.11-beta require manual installation because that version has
no Update Manager. The packages remain non-notarized on macOS and are not
Windows Authenticode-signed; authenticated update metadata does not bypass
operating-system security checks.

## Media tools and storage

Automatic media discovery prefers the package's adjacent `bin` pair, then
supported installed locations and PATH. Custom FFmpeg/ffprobe paths must be
configured as a compatible pair. Configuration precedence remains explicit CLI
overrides, environment, saved JSON, then defaults; CLI overrides are not saved.

Existing Direct configurations remain compatible. The canonical setting is
`direct_enabled` (`XC_DIRECT_ENABLED`); legacy Direct aliases remain supported.

Use Setup to select RAM-preferred or disk buffering. Validated Slate assets are
cached on disk for reuse across restarts; keep sufficient free space available.
A custom Slate video is optional. Normal incoming video and audio are not
transcoded.

## Notices and support

`BUILD.json` identifies the source revision and native architecture and records
bundled-tool checksums. `SHA256SUMS` verifies the release files. Third-party
components retain their own licenses; see `notices/` for license and source
information. No XCstream application source is distributed.

Report problems or feature requests through
[GitHub Issues](https://github.com/Xboxilla/XCstream/issues). Include the version,
operating system and steps to reproduce. Remove provider credentials, tokens and
other private information from logs or screenshots before posting. Compatibility
also depends on the upstream source and downstream client; beta status is not a
promise of universal client compatibility or uninterrupted service.
