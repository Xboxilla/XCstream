# Install and update XCstream

## Native package

Choose the ZIP for the **operating system and architecture running XCstream**, not the recorder. These are build targets; use only files actually listed for the desired version on [Releases](https://github.com/Xboxilla/XCstream/releases).

| Platform | Package suffix following `XCstream-0.10.0-beta-` |
|---|---|
| Mac with Apple silicon / Intel Mac | `darwin-arm64.zip` / `darwin-amd64.zip` |
| Windows x64 / Windows on ARM64 | `windows-amd64.zip` / `windows-arm64.zip` |
| Linux x86-64 / 64-bit ARM | `linux-amd64.zip` / `linux-arm64.zip` |

1. Compare the download's SHA-256 with the release checksum (`shasum -a 256` on macOS, `sha256sum` on Linux, `Get-FileHash` in PowerShell, each followed by the file path).
2. Extract everything into a writable, dedicated directory. Keep `bin`, notices and, on Linux, `_internal` with the executable. No separate Python environment is needed for a native package. On Linux, make a suitable font available and choose a writable buffer directory.
3. Open a terminal in that directory. Examples: `./XCstream-0.10.0-beta-darwin-arm64`, `./XCstream-0.10.0-beta-linux-amd64` or `.\XCstream-0.10.0-beta-windows-amd64.exe`. Substitute the actual target. macOS binaries are not Apple-notarized. Review the source and checksum before approving a download; do not disable system security.
4. Complete [Initial Setup](USER_GUIDE.md). For commands below, replace `python xcstream_main.py` with your executable when using a package.

## Run from source

Use CPython 3.14, a writable checkout and a matched FFmpeg/ffprobe pair. Source checkouts contain no media binaries. The reference pair is Jellyfin FFmpeg 7.1.3-4; see the [platform pins](../packaging/media-dependencies.json). Put the two executables in `bin/` beside the launcher, or on PATH. Linux needs a suitable installed font such as DejaVu Sans. XCstream tests capabilities, not just executable names.

From the source root, on macOS or Linux:

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python xcstream_main.py --help
python xcstream_main.py
```

On Windows, create the environment with `py -3.14 -m venv .venv`, then use `.venv\Scripts\python.exe` in place of `python`. No activation is required. Native distribution targets are macOS, Windows and Linux, each on ARM64 and AMD64. A target is not evidence that this revision has been built there.

## First launch and services

Interactive launch without a valid configuration opens Initial Setup. To do it again later, choose **Initial Setup** in Setup, or start with `--initial-setup`. Nothing changes until you save at its end, and `Q` leaves it. The settings from before stay beside the new ones as `XCstream.json.bak-DATE`. Use `python xcstream_main.py --setup` to edit and exit. Use `--config PATH` consistently when keeping JSON elsewhere. Protect the file, backups and working directory. Before upgrading, back up your installation and configuration. The previous source command `python XCstream_v0.9.13-beta.py` is a forwarding launcher, not an old engine.

For a service, first configure interactively and then run:

```sh
python xcstream_main.py --headless --config /path/to/XCstream.json
```

Headless mode never prompts. Missing configuration without a supported environment bootstrap, unavailable required tools or invalid settings can prevent startup. A configured but offline provider is different: XCstream can start and retry. Use the service account for Setup so it can read the same media and write the same storage. Stop normally with Ctrl+C or the service manager.

## Containers

Use the same headless command inside a compatible Python 3.14 Linux environment. Install requirements and a Linux media pair matching the container architecture, not the host's binaries. Mount the configuration and input files at their **container** paths. Provide writable space for the log, application data and scratch ring, with distinct persistent and temporary locations. Publish both configured ports only to trusted interfaces and advertise an address reachable from the DVR. A container loopback address is not the host's. See [configuration](CONFIGURATION.md).

For an image you maintain, run Setup with an interactive terminal and a writable configuration directory mounted at `/config`. For example, with the source installed at `/app`:

```sh
python /app/xcstream_main.py --setup --config /config/XCstream.json
python /app/xcstream_main.py --headless --config /config/XCstream.json
```

Use the first command once, then the second as the service command. Persist the service user's application data across replacements. Provide a dedicated writable buffer mount, and set the path in Setup. Map TCP 5004 and 5005 if using default ports. Give the process time to exit after SIGTERM. See [storage checks](TROUBLESHOOTING.md) before enabling Prefer RAM.

On a NAS, check architecture, runtime libraries, directory permissions and available space under the actual service account. A compatible Linux container may be more practical than installing directly on a constrained host. These instructions describe deployment, not a vendor certification, official container image or claim of Unraid support.

## Tools and upgrades

Automatic discovery tries the adjacent `bin`, then Linux's `/usr/lib/jellyfin-ffmpeg` or the macOS prefixes `/opt/homebrew/bin` and `/usr/local/bin`, then the directory of FFmpeg on PATH. The automatic pair comes from one directory. Explicit paths must be supplied together; the tools must report the same release and pass the media checks.

Wait for recordings to finish, stop normally and confirm exit before replacing files. Preserve the whole previous installation, configuration and persistent application data privately. Extract a new version separately, reuse the intended configuration path and confirm the lineup, guide, one test recording and normal disconnect. Never run both versions against the same state. If necessary, stop the new instance before restoring the previous installation and matching backup. See [update discovery](UPDATES.md) for the difference between notification and installation.
