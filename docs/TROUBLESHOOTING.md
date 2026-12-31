# Diagnose a recording

Start with the time, tuner ID, active count and client. Compare the dashboard with the operational log (normally XCstream.log beside the installation). Recent Events consolidates related requests and acquisition stages; the log is the better timeline for a single recording.

| Observation | Interpretation and next check |
|---|---|
| Verified, no channels | Authentication succeeded but usable catalog data may be absent. Check the catalog advisory and scheduled refresh before changing credentials. |
| Guide stale or absent | Check XMLTV retrieval, timestamps and channel IDs independently of video. Repeated identical correction totals are suppressed. |
| STARTING or BUFFERED | Admission is not proof of a qualified upstream. Wait for READY and check media tool compatibility. |
| STALLED → ABSORBED | Media resumed without restarting the pipeline. Look for repeated intervals before concluding there was an outage. |
| SLATE ACTIVATED | The replacement was secured. A startup recovery ends in READY with Recovered; an established session can report RECOVERED. Check the log for preparation failures. |
| DENIED or 503 | Compare active sessions with capacity. Repeated DVR retries can be a single displayed event. Check the individual requests on disk. |
| Buffer pressure | Inspect free space, reader speed and simultaneous tuner load. The ring is not an unlimited recording store. |
| No update notice | A missing notice does not prove you have the newest release. See [update checks](UPDATES.md). |

Enable Verbose Diagnostics under Logging for short investigations. Observer queue pressure, invalidation or lost observation detail does not by itself prove a dropped recording packet. Disable verbose output afterwards. Provide a short redacted excerpt, not a complete log or configuration. Remove URLs, peer addresses, credentials and identifying programme data.

## Locate the break

**Source and guide.** A single channel URL is not a lineup. Verify the complete playlist or Xtream server and account from the service's network, not just a browser on another host. An unavailable refresh can leave an earlier usable lineup in memory. Check the file mount, service permissions, XMLTV dates, timezone offsets and matching identifiers. Check the log for download or parse errors; do not edit the generated files. A matching warning on a backup means some alternatives may be unavailable, not that the primary was rejected.

**Capacity.** Stop one disposable preview and try again. An XCstream denial means no local slot was available for that request; provider refusal can occur even with a free tuner. Include overlapping recordings and other applications in your provider count. Native backup limits are independent per configured backup. Do not count multiple names for one account as separate capacity.

**Upstream or downstream?** Find the first relevant event, not just the final stop. A stall and continuing downstream request point to the upstream path. A client-disconnected stop ends the session; look at recorder timeouts, proxy restarts, storage and the network to the recorder. It does not identify who initiated a TCP reset. A normal Mbps reading measures traffic, not decoder compatibility or A/V sync. If only one player freezes, try the same channel sequentially in another client and compare the saved recording. Avoid adding simultaneous provider connections.

**Safe continuity exercise.** Use a disposable channel and a controlled test origin, outside any recording window. Start one recording through XCstream. Pause only that origin, leave both XCstream and the recorder connected, then restore the origin. Check the same client request and tuner timeline, and play across the interruption in the saved file. Short pauses can be absorbed; a longer outage can show Slate and recovery. Stopping the player, restarting a container, or dropping the DVR's network or a shared VPN breaks the downstream path too. A new connection is not the recovery of the original one.

## Check the host

- **Tools:** run both executables with `-version` as the service user. Verify the same release, architecture and execution permissions. A tool can start but lack a required filter, font or encoder. Read the first compatibility or Slate creation error. Restore the full package or configure both paths in Setup.
- **CPU:** compare an idle interval with one active tuner and then the intended load. Distinguish the XCstream process from its media processes and the recorder. Check container quotas, host contention and disk wait. A brief matched-asset build differs from sustained load. Do not disable validation to diagnose CPU.
- **Storage:** check available scratch space, write permissions, log rotation and whether the recorder can keep up. On Linux, Prefer RAM checks available space in `/dev/shm` and then `/tmp`. The RAM label does **not** prove the chosen path is memory-backed. Inspect the actual mount inside the service environment. A small Docker shared-memory allocation can move writes to disk or the container layer. Size shared memory for the workload or leave Prefer RAM off and use a dedicated disk mount.
- **Network:** verify DNS, routing and the advertised host from the appropriate side. If a VPN is involved, check which side of the connection its route changes affect. On a suspected HLS request loop, stop the disposable tune. Record the playlist type, redirects and whether the origin supports byte ranges; never stress-test a public provider.

## Share a useful report

Include version, platform and architecture, deployment method, input type, player or DVR, approximate bitrate, number of sessions, time zone and a short timeline. State whether a single downstream request survived. Collect a short Verbose Diagnostics interval only if needed, then turn it off. Review the excerpt yourself: remove account names, tokens, query strings, stream paths, proxy details, local paths, IPs and channel identifiers. Never attach a real playlist, config, unreviewed screenshot or full log. Use [private reporting](../SECURITY.md) for security concerns.
