# Connect a DVR

Use the addresses printed after Setup. Substitute the server's reachable hostname for `localhost` when the recorder is on another machine. These are the default ports.

| Client | Request | What to configure |
|---|---|---|
| Playlist DVR | `http://localhost:5005/playlist.m3u` | Use generated channel URLs; they point to port 5004 and include the encoded ID. |
| Guide reader | `http://localhost:5005/epg.xml` | Configure a guide independently. |
| HDHomeRun client | `http://localhost:5004` | Enable HDHomeRun and supply a lineup. Inspect `/discover.json` and `/lineup.json` on this port. Keep the device identity file when moving hosts. |
| Monitoring | `http://localhost:5005/dashboard` | Read-only presentation. The page polls `/api/status.json`. |

## Direct

Any client able to send HTTP headers and read MPEG-TS can use Direct. Enable it and disable both lineup integrations for a Direct-only deployment. Example request (replace the reserved example host):

```http
GET /direct HTTP/1.1
Host: localhost:5004
XCstream-Source: https://media.example/live/42.ts
XCstream-Name: Example News
XCstream-XMLTV-ID: news.example
```

Only `XCstream-Source` is required (HTTP or HTTPS). The name labels the session; XMLTV ID associates a guide entry. Optional `XCstream-Proxy` accepts an HTTP, HTTPS or SOCKS5 proxy address without path or query. Supply each header at most once. Direct callers choose outbound destinations, so restrict them to trusted applications. Never post headers containing real credentials.

A disabled Direct endpoint returns 404; invalid headers return 400. A full tuner pool can return 503. Check the dashboard and log before retrying. Closing the client ends its request; configure your DVR to tolerate startup buffering.

## Choose a route

- **M3U:** XCstream supplies a generated lineup. Use its `/watch/<encoded-id>` links on the streaming port, not the original provider URL or a guessed display name. [Native backups](FAILOVER.md) apply to lineup requests.
- **HDHomeRun:** use manual tuner discovery at the streaming address where supported. This is emulation, not a physical device, an automatic guide match or a guarantee of discovery by every client.
- **Direct:** the calling application chooses the source for each request. There is no requirement to import that application's lineup. Keep the response open for the entire recording. The same source can be active only once: a second reader gets 409.

## Dispatcharr stream profile

Set the command to `curl` and the parameters to the following single line. Replace the destination with the XCstream address as seen by the process running curl:

```text
-fsSN -H "XCstream-Source: {streamUrl}" -H "XCstream-Name: {channelName}" -H "XCstream-XMLTV-ID: {tvgId}" http://xcstream:5004/direct
```

Use `xcstream` only if the services share a network where that name resolves. Enable Direct in XCstream and select the profile for the test channel in Dispatcharr. Inspect one tune in the dashboard. If the HTTP client rejects a Unicode display name, try the required source header alone and restore the optional headers individually. Never paste a populated profile trace into an issue.

This is an ordinary Direct connection. If the caller terminates curl or starts a new profile, the original HTTP session has ended. A replacement tune is not proof of continuity.

## Client starting points

The verified contracts are the HTTP endpoints and fixture behaviour described above. The following are **protocol-based starting points**, not certification of any client release. Check your client's tuner support and subscription requirements.

| Client | Start here |
|---|---|
| Emby or Jellyfin | Add the generated M3U as a live TV source and the XMLTV URL separately. Match guide IDs, then schedule a short recording. |
| Plex or Channels DVR | Try the emulated HDHomeRun endpoint when that device type is supported. For clients with custom playlist inputs, M3U is another option. |
| IPTV Deck | Use the generated playlist in a compatible playlist input. Point the guide input at the independent XMLTV feed. |
| Kernel Media Server | See the [Direct integration notes](../packaging/KERNEL-MEDIA-SERVER.md). Verify that the caller sends the headers and keeps reading the same response. |
| Other MPEG-TS consumers | Open a generated channel link, or use Direct if the application can supply headers. Check both live playback and the completed recording. |

Do not give an untrusted client arbitrary access to Direct. Keep both ports on a trusted network; the example is plain HTTP, not encrypted transport.
