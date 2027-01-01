# Coaxial as the source

Coaxial is a separate, free program that holds a VPN and the logins of your providers. XCstream can use it as its source. You type the address of Coaxial and the password of your players there, and nothing else. It works with Coaxial as it is, so Coaxial needs no update. This is optional. Without it XCstream works as before.

```text
provider -> Coaxial (VPN) -> XCstream (steady MPEG-TS) -> playlist manager or player
```

## Set it up

1. In Coaxial, add your providers, set live TV of each to **MPEG-TS**, and wait until the VPN is up.
2. Run `XCstream --setup` and open **Integration**, **Source**, **Coaxial**. Type the address of its page, such as `192.168.1.10:8195`. The port is only needed if it is not 8195. Then type the password you chose for your players on Coaxial's page. It is asked once for all providers.
3. Save, and start XCstream.

The first provider of Coaxial becomes the first one here. The others are added as [further providers](PROVIDERS.md), up to 20 in all, each with its own tab. All are at the same two ports. Type the same address again later to add new ones. Nothing is added twice or overwritten. In the Setup of a further provider you choose which one of Coaxial it is.

In Docker, `XC_COAXIAL=192.168.1.10:8195` and `XC_COAXIAL_PASSWORD` do the same without Setup, for the first provider only.

## Where things are set

| Set in Coaxial | Set in XCstream |
|---|---|
| Address and login of the provider, and the user name of players | Ports of XCstream, and its address |
| Name of the provider, unless you type another one in XCstream | M3U, HDHomeRun and Direct |
| Number of connections, which is the number of tuners | Guide and backup sources |
| App name sent to the provider (User-Agent) | Buffer, RAM, Slate, media tools and logs |

Setup shows the tuners and the User-Agent as **Set in Coaxial**. If Coaxial has no number of connections, the tuners of XCstream count. With another source, the tuners and User-Agent you had before count again.

If no app name is set in Coaxial, it passes on the name it gets. Live TV then has the name of FFmpeg, and movies have that of your player.

## Where it runs

Coaxial and XCstream can each be in Docker or native, on one machine or on two. They only have to reach each other. In Docker, `127.0.0.1` is the container itself, so type the address of the machine. XCstream needs to reach the port of Coaxial's page and the port of each provider.

Use this in your home network only. Coaxial's page has no login. XCstream only reads from it. It takes the user name of players, and the name, port, connections and live TV format of each provider. It drops the rest at once.

## When something changes in Coaxial

XCstream asks Coaxial at every start, and not in between. So restart XCstream after a change there.

- **Port, name, connections or user name of players:** the new ones are used. A renamed provider keeps its settings and user name here.
- **Password of players:** Coaxial does not give that out. Type the new one in the Setup of the first provider. All providers at this Coaxial get it. Until then the log says that the sign-in was refused.
- **No answer:** XCstream goes on with what it knew last, and the log says so. With `XC_COAXIAL` and no settings file it knows nothing, so it waits for a minute and then stops.
- **A provider was removed:** its tab says "Not in Coaxial any more". It is not deleted here, and nothing is played from it.
- **A new provider:** one line in the log. Add it in Setup.
- **Coaxial has another address:** type it in the Setup of each provider.

Names of further providers follow Coaxial when the first provider uses the same Coaxial.

## Guide and downloads

The guide comes from your provider, through Coaxial. If a playlist manager in front of XCstream has its own, choose **None** in **Guide**. Players that sign in with Xtream get the provider's.

Only what people watch goes through the VPN while something plays. So the hourly download of the lineup, guide and group names waits until no tuner of that provider has been in use for 10 minutes. The title of a catch-up show is only known if a guide is set.
