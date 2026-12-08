<p align="center"><img src="https://raw.githubusercontent.com/Xboxilla/XCstream/main/assets/XCstream-Logo.png" alt="XCstream" width="600"></p>

# XCstream v0.9.12-beta

XCstream v0.9.12-beta introduces authenticated software updates and clearer
operational terminology. It remains standalone, proprietary, DVR-first MPEG-TS
continuity and recovery middleware, independent of upstream providers and
downstream players or media servers.

## Secure updates at startup

When an authenticated, compatible release is available, the Update Manager
offers **Update and launch** or **Launch current version** before streaming
starts. Launch current version is selected by default. Optional WHAT'S NEW
highlights come from authenticated release metadata.

Publisher signatures, package hashes, platform identity and release versions
are verified before installation. Updates preserve the installation's
configuration and persistent data, retain the previous application bundle,
and restore it if the new application's startup checks fail.

Nothing installs automatically. Headless, service and container launches never
prompt for or install updates. The Web Dashboard provides an informational
release link; it cannot install software or restart XCstream. Runtime checks
run in the background at startup and every 24 hours.

## Clearer operational information

- **Recovered** replaces Recovery/Recoveries in HUD and Dashboard metrics and
  session summaries. Recovery counts and behavior are unchanged.
- Routine **STALLED** records use INFO severity because an interruption can
  be absorbed without a downstream outage. **STALL PANIC** remains WARN.
- Existing acquisition, ABSORBED and RECOVERED event behavior is preserved.

Native video/audio stream-copy, the bounded MPEG-TS ring, Validator, Watchdog,
Slate selection and recovery behavior remain unchanged. Existing Source, Guide,
Standard M3U, Direct and HDHomeRun configurations remain supported.

## Upgrade and platform notes

Install this version manually when upgrading from v0.9.11-beta: earlier versions
do not contain the Update Manager. Finish recordings, stop XCstream, back up
your configuration and install the complete native package. Future compatible,
authenticated releases can be offered by this version's Update Manager.

Packages include matching FFmpeg/ffprobe tools for macOS, Linux and Windows on
AMD64 and ARM64. No customer Python installation is required. Keep the original
launch executable and the complete installation directory together after an
update; versioned application bundles are stored beneath that directory.

Update signatures authenticate XCstream release metadata; they are not Apple
notarization or Windows Authenticode certificates. macOS packages remain
non-notarized, and operating-system approval may still be required. See the
platform guidance in [README.md](README.md).

XCstream remains proprietary and closed-source. Copyright © 2026 Eyal Benedek.
All rights reserved. See [LICENSE-XCSTREAM.md](LICENSE-XCSTREAM.md) and bundled
third-party notices. Remove credentials and private information before
submitting [feedback](https://github.com/Xboxilla/XCstream/issues).
