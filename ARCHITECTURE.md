# How XCstream keeps a recording open

A DVR owns an HTTP request. A provider owns neither that request nor the tuner slot. This distinction lets XCstream replace an upstream process without asking the DVR to start another recording.

## Trace one request

1. The streaming listener resolves a playlist channel, HDHomeRun request or Direct source. Admission claims a tuner and a session generation. Settings belong to that session.
2. FFmpeg reads the upstream and normally copies the audio and video. The drain path queues output. One session-owned public writer validates generation and ownership before making bytes visible in the bounded ring.
3. A generation boundary can require clock translation. The publication timeline latches one translation for that boundary; it does not smooth a missing interval into invented footage. Only acknowledged writes advance committed coverage.
4. The HTTP handler reads the ring and writes to the DVR. A slow client, blocked socket and stalled upstream are distinct conditions. The writer wraps by returning to the start of the file. A reader that falls too far behind cannot rely on historical bytes remaining available.
5. Cleanup uses the captured tuner object and session generation. A late disconnect must not stop the next occupant of the same numbered slot.

## Observation is not authority

A live process need not deliver valid media. Conversely, a slow observation does not prove a dead process. StreamValidator compares generation-scoped evidence, including committed progress and media liveness. The Watchdog evaluates the current session and applies recovery policy. The MPEG-TS coverage worker inspects container timing, not decoded pictures, and cannot order a restart.

The registry lock protects membership. Session locks protect ownership and transitions. Reader and worker results are meaningful only for the generation that produced them. Never wait on a stale worker and then assume its former session still owns the slot.

## Two interruptions, two outcomes

A short stall can clear without replacing the producer: ABSORBED. If the source cannot sustain delivery, the engine can serve Slate while it attempts re-entry. SLATE ACTIVATED refers to secured replacement output, not process creation. For a qualified profile the selection order is compatible custom match, default match, then default. Preparation favors a default match globally and does not wait in the recovery path.

During initial acquisition there may be no trusted source profile. A temporary Slate must not train the matcher. A successful first acquisition following recovery ends in READY · Recovered; a later outage on an established stream has its own RECOVERED record. These are presentation distinctions, not new recovery decisions.

## Inputs are independent

Setup verifies disposable inputs. Runtime refresh works against the configured source. Authentication, catalog usability, XMLTV availability and a particular channel's playability are different facts. Usable data is published as a replacement, not incrementally exposed while parsing. On failure, retain the last good data when available. NOW AIRING can be rebuilt from an existing guide; that alone does not mean a failed guide download has recovered.

See [implementation map](docs/CODE-MAP.md), [decisions](docs/DECISIONS.md) and [qualification](docs/QUALIFICATION.md).
