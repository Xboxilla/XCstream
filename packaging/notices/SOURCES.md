# Source downloads and notices

Match the version and platform in BUILD.json to the [XCstream release](https://github.com/Xboxilla/XCstream/releases). The source archive for that version includes the application, XCstream.spec, packaging scripts, dependencies manifest and tests. The media source download must accompany the native downloads; retain the version-specific sources when mirroring binaries.

- **XCstream** — Copyright © 2026 PowerCC, GPL-3.0-only. The full GPL v3 text is in FFMPEG-GPLv3.txt. See LICENSE-XCSTREAM.md for the application grant.
- **Jellyfin FFmpeg and ffprobe** — standalone executables. See FFMPEG.md for versioned upstream sources, build instructions and license texts. Users may configure their own compatible pair.
- **Python** — see PYTHON-LICENSE.txt and the [CPython sources](https://www.python.org/downloads/source/) for the interpreter version in BUILD.json.
- **PyInstaller** — the unmodified bootloader is distributed under its license with the bootloader exception; see PYINSTALLER-COPYING.txt and PYINSTALLER-HOOKS-LICENSE.txt.
- **certifi** — the unmodified CA bundle is available in the [2026.11.20 source distribution](https://pypi.org/project/certifi/2026.11.20/#files) as certifi/cacert.pem under [MPL 2.0](https://www.mozilla.org/MPL/2.0/). See CERTIFI-LICENSE.txt.
- **Other runtime components** — psutil, prompt_toolkit, wcwidth, TUF, securesystemslib, cryptography, cffi, pycparser and urllib3 retain the credits and terms in the adjacent license files. See the source archive's packaging/requirements-*.txt for the pinned versions.
