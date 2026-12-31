<p align="center"><img src="assets/XCstream-Logo.png" width="500" alt="XCstream"></p>

# XCstream v0.10.0-beta

**A continuity layer for MPEG-TS recording.** XCstream sits between a live source and your DVR. When a provider stalls, the recorder should not have to start a new recording just because the upstream connection needs replacing.

XCstream copies video and audio by default. It watches media progress, absorbs short interruptions when possible and can serve an outage Slate while it tries to restore the source. A Slate keeps the session useful; it cannot recover footage the provider never delivered.

XCstream runs independently of the player, DVR and playlist provider. Each accepted request occupies a tuner. The Watchdog looks for progress in the media itself: incoming bytes alone do not establish that a picture is advancing.

```text
Live source ──► FFmpeg ──► bounded MPEG-TS buffer ──► recorder or player
                                ▲
                outage Slate ───┘  (while the source reconnects)
```

## Connect a recorder

1. Follow [installation](docs/INSTALL.md) for a native package, source or container. Start the executable in a terminal, or run `python xcstream_main.py` from a prepared source environment.
2. Choose Standard M3U, HDHomeRun or Direct. Supply an M3U file, URL or Xtream Codes account for a lineup. Choose an independent guide or None.
3. Save and use the URLs shown by Setup. For a local M3U client the default playlist is `http://127.0.0.1:5005/playlist.m3u`. Follow the recording at [the local dashboard](http://127.0.0.1:5005/dashboard).

The default bind address listens on all IPv4 interfaces. Restrict access to trusted clients before starting, particularly when enabling Direct. Use only sources you are authorized to receive.

## In this beta

The transport-stream observer does less work per packet. Xtream authentication is separate from catalog quality: a usable lineup can survive malformed entries, and an unavailable provider can recover without restarting the application. See [changes](CHANGELOG.md) and [measured results](docs/QUALIFICATION.md).

| Goal | Start here |
|---|---|
| Make a first recording and understand its timeline | [User guide](docs/USER_GUIDE.md) |
| Add an alternate feed to a lineup | [Native backups](docs/FAILOVER.md) |
| Set up tuners, sources, guide and buffers | [Configuration](docs/CONFIGURATION.md) |
| Connect a recorder or send a stream URL directly | [Integrations](docs/INTEGRATIONS.md) |
| Interpret events and find failures | [Troubleshooting](docs/TROUBLESHOOTING.md) |
| Understand recovery and storage | [Architecture](ARCHITECTURE.md) · [Decisions](docs/DECISIONS.md) |
| Check a change | [Code map](docs/CODE-MAP.md) · [Contributing](CONTRIBUTING.md) |
| Review exposure and update trust | [Security](SECURITY.md) · [Updates](docs/UPDATES.md) |

## License and authorship

Copyright © 2026 PowerCC. XCstream is licensed under [GPL-3.0-only](LICENSE). PowerCC is the original author, creator and copyright holder. See [credits](docs/CREDITS.md) for AI assistance and third-party acknowledgments. Contributions require [DCO 1.1 sign-off](CONTRIBUTING.md).

[Published releases](https://github.com/Xboxilla/XCstream/releases) are versioned separately. See the [license](LICENSE-XCSTREAM.md) for scope and third-party terms.
