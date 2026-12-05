<p align="center"><img src="https://raw.githubusercontent.com/Xboxilla/XCstream/main/assets/XCstream-Logo.png" alt="XCstream" width="600"></p>

# XCstream v0.9.11-beta

**More ways to connect. Smarter outage protection. Clearer control.**

XCstream is standalone, proprietary, DVR-first MPEG-TS continuity and recovery
middleware. It sits between upstream providers and downstream players or media
servers, passing through native video and audio while protecting downstream
sessions during upstream interruptions. It is platform-agnostic—not tied to a
particular provider or media server, and not a recorder or playlist manager.

Version 0.9.11-beta brings native provider access, universal direct integration,
intelligent Slate preparation and a redesigned configuration experience.

## Native Xtream Codes (XCapi) support

Connect with your provider's server address, username and password. XCstream can
retrieve the Live TV lineup and associated TV Guide automatically, without an
external playlist manager.

Source and Guide remain independent: combine Xtream Codes, playlist or XMLTV
files, and HTTP/HTTPS URLs to suit your setup. Use a provider lineup with an
external guide, or a curated playlist with independently configured guide data.
The Guide is optional. Source verification, actionable failure messages and
cancellable checks make configuration clearer and safer.

XCapi support is for **Live TV input**; this release does not add Movies, Series,
catch-up playback or an Xtream-compatible output server.

## Universal Direct integration

The `/direct` interface is now explicitly product-independent. Any application
that can supply the supported HTTP headers and consume MPEG-TS can integrate
directly with XCstream.

Clients can select an upstream source dynamically and supply a channel name,
XMLTV identity and optional proxy. Direct sessions use the same tuner pool,
validation, outage protection and recovery engine as other integrations.
Direct-only operation needs no separately configured M3U playlist; a Guide can
be configured independently when wanted. Existing Direct configurations remain
compatible.

Standard M3U, Direct and HDHomeRun remain independently selectable. See the
[Direct integration contract](KERNEL-MEDIA-SERVER.md) for headers and responses.

## Intelligent Slate preparation

Default Slate remains the immediate fallback. Once a qualified media profile is
identified, Default Match Slate preparation takes priority over pending Custom
Match jobs across all tuners. Serialized preparation avoids unnecessary parallel
encoding, particularly useful in demanding multi-tuner and 4K environments.

Successfully generated and validated assets are cached on disk and reused across
restarts. Artificial asset-count, individual asset-size and aggregate cache-size
restrictions have been removed; available storage and filesystem permissions
still apply.

During an interruption, XCstream selects the best available compatible asset:
**Custom Match → Default Match → Default Slate**. Recovery never waits for a
matched asset to finish preparing. Normal video and audio continue to use native
stream-copy; preparing outage assets does not transcode the incoming programme.

## Redesigned Setup

A reorganized terminal interface brings consistent navigation to initial setup
and later configuration changes. Configure integrations, Source and Guide
independently, inspect and correct saved URLs, and verify inputs before saving.

Configuration summaries show relevant connection URLs without clutter from
disabled integrations. Clear verification states distinguish a missing source
from one that is configured but temporarily unavailable.

## Large playlists and resilient guides

Artificial download-size caps have been removed for M3U playlists, XMLTV guides
and XCapi catalogs. Setup provides an advisory for unusually large inputs while
preserving successful verification. Larger inputs can require more memory and
processing time, especially on slower systems.

XMLTV processing safely consolidates duplicate channel declarations and handles
conflicting metadata and invalid entries without discarding an otherwise usable
guide. Channel identities and programme associations are preserved; unusable
updates retain the last known good data. Guide failures remain independent of
streaming.

## Clearer monitoring and diagnostics

Terminal HUD and Web Dashboard Recent Events now present acquisition as an
evolving entry, show confirmed Slate activation and keep events chronological.
Repeated tuner denials and absorbed interruptions can be consolidated with a
configurable inactivity period, while individual disk-log records are retained.

Improved Slate preparation diagnostics distinguish pending work, incompatible
profiles, encoding and validation failures, and successful preparation—without
filling Recent Events with internal preparation details.

## Download and upgrade

Native packages are provided for macOS, Linux and Windows on AMD64 and ARM64.
Each includes the matching FFmpeg/ffprobe tools; Python and Docker are not
required. Choose the ZIP for your operating system and processor, verify it
against `SHA256SUMS`, and keep the extracted package together.

Back up your configuration before upgrading. Finish active recordings and stop
XCstream before replacing an installation. Existing configurations are supported;
use `--setup` to review the new options. These beta binaries are unsigned; follow
the platform guidance in [README.md](README.md).

XCstream remains proprietary and closed-source. Copyright © 2026 Eyal Benedek.
All rights reserved. See [LICENSE-XCSTREAM.md](LICENSE-XCSTREAM.md) and the bundled
third-party notices. Please remove credentials and private information before
submitting [feedback](https://github.com/Xboxilla/XCstream/issues).
