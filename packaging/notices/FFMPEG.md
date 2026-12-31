# FFmpeg / ffprobe

Unmodified standalone executables from Jellyfin FFmpeg 7.1.3-4, GPL variant.
Copyright belongs to the FFmpeg authors and incorporated library authors.
XCstream invokes these as separate subprocesses, not linked libraries.

Publisher release and exact platform downloads:
https://github.com/jellyfin/jellyfin-ffmpeg/releases/tag/v7.1.3-4

Corresponding upstream source, patches, dependency recipes and build instructions:
https://github.com/jellyfin/jellyfin-ffmpeg/tree/v7.1.3-4

The upstream COPYING files describe GPL/LGPL components and exceptions.
Run bin/ffmpeg -L and bin/ffmpeg -buildconf for the exact executable's licensing
and configured libraries. BUILD.json records executable and archive SHA-256.

The tagged builder/ directory contains the platform recipes. These fetch
additional components; the tag alone is not the complete dependency source.
Use the matching media source download listed alongside the native release
at https://github.com/Xboxilla/XCstream/releases for the corresponding
sources, build scripts and notices. See FFMPEG-GPLv3.txt and
FFMPEG-LGPLv2.1.txt for license texts. XCstream's own grant is separate.
