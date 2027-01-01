# Connect a DVR

Use the addresses printed after Setup. Substitute the server's reachable hostname for `localhost` when the recorder is on another machine. These are the default ports.

| Client | Request | What to configure |
|---|---|---|
| Playlist DVR | `http://localhost:5005/playlist.m3u` | Use generated channel URLs; they point to port 5004 and include the encoded ID. |
| Guide reader | `http://localhost:5005/epg.xml` | Configure a guide independently. |
| HDHomeRun client | `http://localhost:5004` | Enable HDHomeRun and supply a lineup. Inspect `/discover.json` and `/lineup.json` on this port. Keep the device identity file when moving hosts. |
| Monitoring | `http://localhost:5005/dashboard` | Read-only presentation. The page polls `/api/status.json`. |

## Xtream players

A player with an Xtream login can use either port as its server, for example `http://localhost:5005`. It gets the channels, movies, series and catch-up of the source, whether that is an Xtream login or an M3U. The user name is the name of the provider, or `xcstream` when it has none. The password is made at random for each provider. Press `I` in the terminal to see it with the links, when the account expires and how many lines are in use. Change it in Setup: **Network**, **Player Password**. The playlist at `/playlist.m3u` has no login, because recorders ask for it without one, and the password is in its addresses. So keep both ports on a trusted network.

With [several providers](PROVIDERS.md#in-your-player) the server is the same for all, and the user name chooses the provider.

Movies, episodes and catch-up do not pass through FFmpeg, the ring or recovery. The player's request goes to the provider, with the part of the file it asks for, and the answer comes back unchanged. One thing is put right: when the clock inside an MPEG-TS recording jumps, the times after it are moved so that it goes on, and players show the right length. Sizes and places in the file stay the same. Each takes a tuner for as long as it plays and 3 seconds more, or 30 seconds after the last piece of HLS. Many players take a large part, close the connection and play from memory. So once 16 MB of a title went out, its tuner is kept until 60 seconds after the player has played what it took, at most 2 minutes after the last part, and no other player can take it. It is given back sooner when the same player goes on to something else. A player that is paused and takes nothing for 10 minutes is hung up on, and its tuner is given back. With all tuners in use the answer is 503 and the provider is not asked.

One player with one title has one connection to the provider. A new request closes the one before it first. Players behind a reverse proxy on the same machine are told apart by `X-Forwarded-For`.

Everyone who watches the same channel through the playlist, an Xtream login or HDHomeRun shares its tuner. One that joins starts about 10 seconds back.

Known limits:

- Two players on the same movie, or one on live and one on catch-up of that channel, have a connection and a tuner each.
- When a live source ends, as after each file of a 24/7 channel, the picture goes on at once if the provider sends some of the next one ahead, else after 1 to 2 seconds. Nothing is lost.
- A provider whose guide is packed with gzip sends it to players unchanged when no guide is set. Set one if that must not hold the login.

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
