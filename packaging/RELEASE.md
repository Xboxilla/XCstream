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
