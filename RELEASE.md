<p align="center"><img src="https://raw.githubusercontent.com/Xboxilla/XCstream/main/assets/XCstream-Logo.png" alt="XCstream" width="600"></p>

# XCstream v0.10.0-beta

This beta reduces the CPU cost of observing MPEG-TS timing and separates provider authentication from catalog usability. Keep a backup of your configuration before upgrading. Source and guide health remain independent. A working provider connection does not guarantee that every channel will play.

macOS binaries are not Apple-notarized. Check the source of your download and the published checksums. Never disable system-wide security controls.

## A public source release

XCstream is standalone, DVR-first MPEG-TS continuity middleware. This release opens the application source under GPL-3.0-only. The source distribution includes installation and configuration guides, integration examples, architecture notes, regression fixtures and contribution instructions.

## Changes since v0.9.12-beta

- **Less work per stream.** In paired Apple Silicon HD and HEVC samples, observer optimizations reduced parent-process CPU by about two thirds. These measurements exclude FFmpeg and the recorder; they are not a host-wide performance guarantee.
- **More ways to stay on air.** Configure ordered native lineup backups with individual connection limits. XCstream can switch eligible feeds within the original recording session. Providers may differ in timing and content; missing footage cannot be reconstructed.
- **Clearer recovery.** Unknown codecs no longer exclude a session from health supervision. XCstream can prepare a match from the first established live profile after startup recovery. New matched assets report generation time; reuse stays quiet.
- **Source compatibility.** Xtream Codes authentication and catalog issues are reported separately. A configured offline source can retry after startup. Identifiable HTTP(S) HLS playlists ending in `.m3u8` no longer receive continuous-stream EOF reconnect handling.
- **Better visibility.** Recent Events distinguishes first readiness after recovery from later restorations. Improved multilingual alignment, idle tuner clearing and suppression of unchanged guide correction reports make long sessions easier to follow.

Retain the matching application source and media-source downloads with redistributed binaries. Thanks to [@mackid1993](https://github.com/mackid1993) for independent testing and reporting the HLS request behaviour.

## Downloads and verification

Choose the macOS (`darwin`), Linux or Windows ZIP for your processor. See the [installation guide](https://github.com/Xboxilla/XCstream/blob/v0.10.0-beta/docs/INSTALL.md) for package selection, checksums and first launch. Automatic Dispatcharr failover is disabled in this beta. Ordinary Direct integration and native lineup backups remain available.

[SHA-256 checksums](https://github.com/Xboxilla/XCstream/releases/download/v0.10.0-beta/SHA256SUMS) · [Application source](https://github.com/Xboxilla/XCstream/releases/download/v0.10.0-beta/XCstream-0.10.0-beta-source.zip) · [Corresponding media source](https://github.com/Xboxilla/XCstream/releases/download/v0.10.0-beta/XCstream-0.10.0-beta-media-source.zip) · [Build records](https://github.com/Xboxilla/XCstream/releases/download/v0.10.0-beta/BUILD.json)

The six native executables were qualified at source revision `01765caf12afaeb03d3f027e8815e20f47d250b8` with Jellyfin FFmpeg and ffprobe 7.1.3-4. The native ZIPs were repacked solely to update contributor credit in the release notes. The published application source differs from the build revision only in the credits, release notes and changelog heading.
