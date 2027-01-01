# Several providers

One XCstream can run up to 20 providers. Each has its own login or M3U, guide, tuners, log and buffer. Players reach all of them at one address. Trouble with one does not affect the others. With one provider nothing is different.

## Add one

Run `XCstream --setup`, choose **Add Provider**, and enter a name. Its page opens. Choose its source, guide and tuners there, and press S to save. Every provider has such a page. With more than one, Setup begins with the list of them, the first too. Changes apply at the next start.

With [Coaxial](COAXIAL.md) as the source of the first, all providers it has are added at once.

**Remove** on that page takes a provider off the list when you save. Its folder with its settings and login stays, so delete that yourself if you do not want to keep it.

## In your player

All providers are at the two ports of the first one. The user name says which one you get. Add each to your player by itself, because their lists are not mixed.

| | First provider | A provider named "Second One" |
|---|---|---|
| Xtream server | `http://HOST:5005` | `http://HOST:5005` |
| User name | Its name, such as `first-one` | `second-one` |
| Password | Its own, made at random in Setup | Its own, made at random in Setup |
| Playlist | `http://HOST:5005/playlist.m3u` | `http://HOST:5005/p/second-one/playlist.m3u?password=PASSWORD` |
| Guide | `http://HOST:5005/epg.xml` | `http://HOST:5005/p/second-one/epg.xml?password=PASSWORD` |
| Dashboard | `http://HOST:5005/dashboard` | `http://HOST:5005/p/second-one/dashboard` |

The user name is the name of the provider's folder, and stays when you rename the provider. You can choose another one on the provider's page (`player_user` in its settings file), and the automatic one goes on working beside it. Capital letters do not matter. `/get.php?username=second-one&password=PASSWORD&type=m3u_plus` works too. Change a password on the provider's page: **Password**. `any` accepts every password. If a provider is not running, its players get the answer 503, never another provider's channels.

## Ports of its own

A provider from an earlier version keeps its two ports and its old addresses, and can be reached at the shared ports as well. To open ports for another one, turn on **Own Ports** in its **Network** (`own_ports` in its settings file). HDHomeRun and Direct of a further provider need this.

Own ports also keep its video apart from the first provider. Through the shared ports it passes through the first one's process. While that loads a very large guide, a stream can pause for about a second. Nothing is lost, and the buffer of most players covers it.

## In the terminal

Each provider has a tab with its name and its tuners in use. Press its number for the first nine. The right and left arrow keys reach all of them. In a narrow terminal the tabs far from the one you see are left out. `L`, `V` and `C` open live, VOD and catch-up of that provider.

## Where it is

```text
XCstream.json                      the first provider, and the list of the others
providers/<folder>/XCstream.json   another one, with the same settings as in CONFIGURATION.md
```

`provider_name` is the name of the first. `providers` is a list such as `[{"name": "Second", "folder": "second"}]`. If something in `XCstream.json` is wrong while it lists others, Setup does not open, because saving would lose them. It says so, and you correct the file by hand.

## With environment variables

These are for the first provider only: `XC_COAXIAL`, `XC_COAXIAL_PASSWORD`, `XC_M3U_PATH`, `XC_XML_PATH`, `XC_XMLTV_PATH`, `XC_LIVE_SOURCE`, `XC_EPG_SOURCE`, all `XC_XTREAM_…`, `XC_PROXY_PORT`, `XC_DASHBOARD_PORT`, `XC_PLAYER_PASSWORD`, `XC_AVAILABLE_TUNERS`, `XC_BUFFER_DIR`, `XC_LOG_FILE`, `XC_DIRECT_ENABLED`, `XC_HDHOMERUN`, `XC_HDHOMERUN_ENABLED` and `XC_STANDARD_M3U_ENABLED`. All others are for every provider.

## How it works

Every further provider is another XCstream process, started by the first and without a terminal. It uses about 60 MB of memory and listens on this computer only, at free ports that are chosen at each start. The first one passes requests and video on without changing them. One that stops is started again after 5, 15 and then 60 seconds. When the first one ends, also when it is killed, the others end. The first has to be able to start: if its port is taken, none of them runs. In a container use an init process, such as `init: true` in Docker Compose, and publish the two ports of the first provider. Publish others only for a provider with ports of its own.
