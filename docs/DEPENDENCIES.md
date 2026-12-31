# Source and dependency provenance

The application source is maintained by PowerCC. The historical timing oracle under tests/oracles is XCstream's own pre-optimization observer, verified by SHA-256 before use. Original ring references are structural digests, not a second implementation. The supplied engineering reports and recordings are not distributed here.

| Scope | Origin and pins |
|---|---|
| Python 3.14 source environment | [requirements.txt](../requirements.txt) includes psutil, [terminal dependencies](../packaging/requirements-setup.txt) and [update dependencies](../packaging/requirements-update.txt). |
| Terminal | prompt_toolkit and wcwidth. Fonts come from the host. |
| Trust and transport | tuf, securesystemslib, cryptography, cffi, pycparser, urllib3 and certifi. The standalone signing environment is separate. |
| Native builds | [Build requirements](../packaging/requirements-build.txt) add PyInstaller and its hooks. Review the [bootloader exception](https://pyinstaller.org/en/stable/license.html) for the version used. Direct pins are not a complete lock of transitive build dependencies. |
| Tests | Node.js executes dashboard JavaScript. The isolated Linux fullscreen PTY qualification additionally uses pyte 0.8.2. Neither is an end-user runtime requirement. |
| Media | External Jellyfin FFmpeg and ffprobe processes. [Manifest](../packaging/media-dependencies.json) records the release, download names and hashes for each platform. No executables are part of this source tree. |

The [component source guide](../packaging/notices/SOURCES.md) identifies upstream downloads and the [media notice](../packaging/notices/FFMPEG.md) identifies the matching Jellyfin recipes. [Preserved notices](../packaging/notices/) accompany the build recipes. Refer to the [certifi project](https://github.com/certifi/python-certifi) for CA bundle provenance and the [MPL FAQ](https://www.mozilla.org/en-US/MPL/2.0/FAQ/) for source availability considerations. Keep notices and matching source information with any redistributed components.

## Binary redistribution review

The pinned [Jellyfin 7.1.3-4 release](https://github.com/jellyfin/jellyfin-ffmpeg/releases/tag/v7.1.3-4) uses GPL builds. A matching archive hash identifies bytes, not all corresponding sources. For each target retain the build configuration, exact upstream revision, patches, linked component sources, build scripts and notices. Verify a durable source delivery arrangement against [GPLv3 §6](https://www.gnu.org/licenses/gpl-3.0.html#section6) and [FFmpeg guidance](https://ffmpeg.org/legal.html). A link to an upstream branch alone is not proof of completeness. These steps concern redistribution of binaries; the source tree does not include them.
