# Recording with XCstream

XCstream supplies a live MPEG-TS response. The DVR decides when to start and stop a recording and where to save it. Keeping that response open gives the DVR a chance to continue **the same recording** after a problem upstream. It does not guarantee uninterrupted viewing or restore a missing part of the broadcast.

## Make a first recording

1. [Install XCstream](INSTALL.md). In Initial Setup choose M3U for a playlist client, HDHomeRun for a compatible network tuner client, or Direct for a client that supplies a stream URL in a header.
2. For a lineup, select a readable M3U file, a complete playlist URL (not one channel's URL), or Xtream Codes. For Xtream Codes, enter the server address and account details separately. Verification checks access, not playback of every channel. If a configured source is temporarily offline, continuing without verification lets the service retry.
3. Choose the TV Guide separately. Select an XMLTV file or URL, the associated Xtream Codes guide when available, or None. An incorrect guide association can leave NOW AIRING blank while video works. Check channel identifiers before changing stream settings.
4. Set the tuner count within your subscription limit. Start with disk storage in a dedicated writable directory. Choose an advertised address the recorder can reach. Save, start XCstream and use the addresses shown in the summary.
5. [Connect the client](INTEGRATIONS.md). Schedule a short test recording. Watch the active count rise, confirm data reaches the recorder and play the saved file. Stopping normally should release the tuner. Check the guide and a second simultaneous tune only if your provider allows it.

## Capacity, buffer and backups

An accepted playback or recording request gets one tuner. Clients on the same lineup channel share its tuner; with Direct a source can be active only once. Leave capacity for overlapping recordings, previews and applications accessing the provider elsewhere.

The bounded ring holds recently produced media for downstream delivery; it is neither a recording directory nor a rewind service. A slower reader has limited time to catch up. At five active sessions the default ring targets total 2,560 MiB, apart from application, cache and recorder storage. Higher bitrates consume the same capacity faster. Verify actual storage before choosing Prefer RAM, especially [on Linux and in containers](TROUBLESHOOTING.md).

For lineup channels, [configure backups](FAILOVER.md) only if you have suitable alternatives. Limits are local, not shared with other applications. An alternate feed can have different timing, codecs or programme content. Test the completed recording in the intended player.

## Read a session from left to right

Follow the tuner ID in the terminal HUD or at `/dashboard` on the dashboard port. A tuner ID can be reused. Use the request and stop times in the log to distinguish sessions.

| What you see | What happened |
|---|---|
| STARTING → BUFFERED → READY | One acquisition entry develops as XCstream obtains media and identifies the stream. A missing codec is shown as `---`; identity alone does not decide health. |
| STALLED | Upstream progress is suspect. Media-clock advancement means the stream's playback timeline is moving forward, not simply that bytes are arriving. An interruption need not become an outage. |
| ABSORBED | Progress returned without a pipeline restart. The displayed time describes the interruption, not necessarily missing footage. |
| OUTAGE — SLATE ACTIVATED | The outage stream has been secured. The log identifies the active Slate. A CREATED message alone only means an asset was prepared. |
| READY … Recovered | The first successful acquisition followed startup recovery. It is not a separate established-stream RECOVERED entry. |
| RECOVERED | An established pipeline was restored. The time measures recovery; a failover label identifies a successful route change. |
| STREAM STOPPED | That downstream session has ended. Read the reason before attributing the stop to a provider failure. |

Recent Events shows the newest changes at the bottom. With consolidation enabled, matching denials and absorbed interruptions can show a count; each qualifying occurrence resets the inactivity period. Established recoveries remain individual entries. Use the disk log for separate occurrences and detailed reasons. Top-line totals are not per-tuner counters.

## Intelligent Slate

The Default Slate is the fallback, including when no upstream profile is known. Once a usable live profile is identified, XCstream prepares a Default Match and, if configured, a Custom Match from your readable video. Default matches get preparation priority across tuners. Preparation runs separately from live delivery. Valid compatible assets can be reused from persistent storage after restart.

At an outage, preference is compatible Custom Match, Default Match, then Default. XCstream does not wait for a new match. A changed media profile can need a different asset. Keep the original custom video accessible and monitor disk space. A matched Slate reduces format changes; it does not guarantee every DVR accepts every transition.

## Routine changes

Check free space and recent warnings before long recording windows. To change settings, wait for active sessions to finish, stop normally, back up the configuration and reopen Setup. Save and relaunch with the same configuration path. Keep service overrides in mind. See [configuration](CONFIGURATION.md) and [diagnostics](TROUBLESHOOTING.md).
