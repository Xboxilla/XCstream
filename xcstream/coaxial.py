"""coaxial: Coaxial as the source, by its address alone.

Coaxial holds the VPN and the providers' logins. Each provider is an ordinary Xtream server on its own port
there, with one login made up for players. Its page answers /api/settings, from which come those ports, the names,
the numbers of connections and the user name of players. The rest of that answer is dropped at once. The password of
players is not in it, so Setup asks for that. What is set there is never set a second time here:

    provider -> Coaxial (VPN) -> XCstream -> playlist manager or player

The settings keep what it said last in the xtream_ and coaxial_ fields. The number of tuners and the user agent
that somebody chose here stay in the settings too, and count again with another source. It is asked in Setup and once at every start, and
at no other time. Only the address that was typed is ever asked. It is never sent on to another one.

Nothing but what people watch goes through its VPN while something plays. Quiet is for that.

Standard library only."""
from dataclasses import dataclass
import http.client
import ipaddress
import json
import re
import threading
import time
from typing import NamedTuple
from urllib.parse import urlsplit

PORT = 8195       # of Coaxial's page
SECONDS = 5       # for the whole answer
LARGEST = 1 << 20   # bytes of it
WAIT = 60         # seconds a start without any known login waits: Docker starts both at once
QUIET = 600       # seconds without a tuner in use before lists are downloaded again
MOST_TUNERS = 64
LEFT = dict(dict.fromkeys(("coaxial", "coaxial_provider", "xtream_server", "xtream_username", "xtream_password"), ""), coaxial_tuners=0)   # for another source

TYPE_IT = "Enter your Coaxial IP address and port. Example: 192.168.1.10:8195."
PASSWORD = "The password that players use for Coaxial. There is one for all of its providers. It is not the login of a provider."
SILENT = "Nothing answers there. Check the address and port of Coaxial's page."
SILENT_HERE = SILENT + " In Docker, 127.0.0.1 is the container itself, so use the address of the machine."
NOT_IT = "This is not the page of Coaxial. Check the address and port."
SOCKS5 = "This Coaxial runs in its SOCKS5 mode, which has no providers to offer."
EMPTY = "Coaxial has no providers yet. Add one on its page first."
ODD = "Coaxial sent something that cannot be used. Check its settings on its page."
REFUSED = "The sign-in was refused. Check the password, and the provider's account on Coaxial's page."
VPN = "Check on Coaxial's page that its VPN is up."
NO_PASSWORD = "Coaxial's player password is missing. Type it in Setup, or set XC_COAXIAL_PASSWORD."
GONE = "Not in Coaxial any more"
THERE = "Change this on Coaxial's page, then restart XCstream."


class NotYet(ValueError):
    """What can be different in a moment, when both have just been started."""


class Empty(NotYet):
    """It has no provider."""


def address(text):
    """"host:port" of what was typed: a host, host:port, http://host:port/ or an IPv6 address."""
    text = text.strip()
    try:
        if not text.isprintable():
            raise ValueError
        try:
            host, port = str(ipaddress.IPv6Address(text)), PORT   # without brackets it has no port
        except ValueError:
            u = urlsplit(text if "://" in text else "http://" + text)
            if u.scheme != "http" or u.path not in ("", "/") or u.query or u.fragment or "@" in u.netloc:
                raise ValueError
            host, port = u.hostname or "", PORT if u.port is None else u.port
            if ":" in host:
                host = str(ipaddress.IPv6Address(host))
            elif re.fullmatch(r"[0-9.]+", host):
                ipaddress.IPv4Address(host)
            elif not re.fullmatch(r"[a-z0-9_](?:[a-z0-9_.-]{0,251}[a-z0-9_])?", host):   # Docker allows _ in names
                raise ValueError
        if "%" in host or not port:
            raise ValueError
    except ValueError:
        raise ValueError(TYPE_IT) from None
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def used(cfg):
    return bool(getattr(cfg, "coaxial", "")) and cfg.live_source == "xtream" and (cfg.standard_m3u_enabled or cfg.hdhomerun_enabled)


def tuners(cfg):
    """As many as there are lines, when Coaxial has the number."""
    return used(cfg) and cfg.coaxial_tuners or cfg.available_tuners


def sets(cfg, key):
    """Whether this setting is Coaxial's. It names the app to the provider itself, or passes on what the player says."""
    return used(cfg) and (key == "upstream_user_agent" or key == "available_tuners" and cfg.coaxial_tuners > 0)


def port_at(server, where):
    """The port of an xtream_server if it is on the machine of this Coaxial, else None."""
    try:
        u = urlsplit(server)
        return u.port if u.scheme == "http" and u.hostname == where.rpartition(":")[0].strip("[]") else None
    except ValueError:
        return None


class Provider(NamedTuple):
    name: str
    port: int
    connections: int   # 0 when it is not known
    live_tv: str


@dataclass(frozen=True)
class Answer:
    where: str   # as address() gives it
    user: str
    providers: tuple

    def find(self, name, port=None, taken=()):
        """By its name, or by its port when it has another name now. One that is `taken` is not this one renamed."""
        return next((p for p in self.providers if p.name.casefold() == name.casefold()),
                    next((p for p in self.providers if p.port == port and p.name not in taken), None))

    def of(self, settings, taken=()):
        """The one that these settings, a dictionary, are about. None if they are about something else."""
        where, name, server = (str(settings.get(k) or "") for k in ("coaxial", "coaxial_provider", "xtream_server"))
        if not where or not name or settings.get("live_source") != "xtream":
            return None
        try:
            if address(where) == self.where:
                return self.find(name, port_at(server, self.where), taken)
            p = self.find(name)   # another address, and it can be the same Coaxial: a name, or the machine has moved
            return p if p and p.port == urlsplit(server).port else None
        except ValueError:
            return None

    def fields(self, p, password):
        return dict(live_source="xtream", coaxial=self.where, coaxial_provider=p.name,
                    xtream_server=f"http://{self.where.rpartition(':')[0]}:{p.port}", xtream_username=self.user, xtream_password=password,
                    coaxial_tuners=min(p.connections, MOST_TUNERS))


def fetch(where):
    """(status, body) of /api/settings. A redirect is not followed, and proxies of the system are not used."""
    host, _, port = where.rpartition(":")
    connection, got = http.client.HTTPConnection(host.strip("[]"), int(port), timeout=SECONDS), []

    def ask():
        try:
            connection.request("GET", "/api/settings", headers={"Connection": "close"})
            answer = connection.getresponse()
            got.append((answer.status, answer.read(LARGEST + 1)))
        except http.client.HTTPException:
            got.append((0, b""))   # something that does not speak HTTP
        except (OSError, ValueError):
            pass
        finally:
            connection.close()
    # Beside this, because a name that is not found or an answer that comes in drops can take minutes.
    thread = threading.Thread(target=ask, daemon=True, name="coaxial")
    thread.start()
    thread.join(SECONDS)
    if not got:
        raise NotYet(SILENT_HERE if host in ("127.0.0.1", "localhost", "[::1]") else SILENT)
    return got[0]


def ask(where):
    """What Coaxial offers at an address() now. ValueError says in plain words why there is nothing."""
    status, body = fetch(where)
    try:
        d = json.loads(body) if status == 200 and len(body) <= LARGEST else None
    except (ValueError, RecursionError):
        d = None
    if not isinstance(d, dict) or not isinstance(d.get("providers"), list) or not all(isinstance(d.get(k), dict) for k in ("player", "ui", "vpn")):
        raise ValueError(NOT_IT)
    return read(d, where)


def read(d, where):
    """Only what is named here is taken. The providers' own addresses and user names are in there as well."""
    if d.get("mode") == "socks5":
        raise ValueError(SOCKS5)
    if not d["providers"]:
        raise Empty(EMPTY)
    user, found = d["player"].get("user"), []
    if not isinstance(user, str) or not 0 < len(user) <= 256 or not user.isprintable():
        raise ValueError(ODD)
    for p in d["providers"]:
        if not isinstance(p, dict):
            raise ValueError(ODD)
        name, port, live = p.get("name"), number(p.get("port")), p.get("live_tv")
        if not isinstance(name, str) or not name.strip() or len(name) > 40 or not name.isprintable() \
                or not 0 < port < 65536 or not isinstance(live, str):
            raise ValueError(ODD)
        found.append(Provider(name, port, number(p.get("connections")), live))
    if len({p.name.casefold() for p in found}) < len(found) or len({p.port for p in found}) < len(found):
        raise ValueError(ODD)
    return Answer(where, user, tuple(found))


def number(value):
    """A number, a number in quotes, or 0 for "" and null: it is not filled in there."""
    if value is None or value == "":
        return 0
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value):
        return int(value)
    raise ValueError(ODD)


def at_start(cfg, taken=(), password="", first=False):
    """(its answer, which provider this is, what has changed in the settings, [(level, what to say in the log)]),
    before the first lineup. `taken`: the names that other providers of this XCstream have there.
    `password`: of players, if it comes from the environment. `first`: this is the first provider.
    Without an answer, what was known stays in use. Without a provider, it has been removed in Coaxial.
    ValueError when it does not answer and nothing is known from before."""
    where = address(cfg.coaxial)
    port = port_at(cfg.xtream_server, where)
    # A login of another server is none of Coaxial's: going on with that one would go around the VPN.
    known = bool(cfg.coaxial_provider and port and cfg.xtream_username and cfg.xtream_password)
    password = password or (cfg.xtream_password if known else "")
    if not password:
        raise ValueError(NO_PASSWORD)
    until = time.monotonic() + WAIT
    while True:
        try:
            answer = ask(where)
            break
        except ValueError as exc:
            if known and isinstance(exc, Empty):
                answer = Answer(where, "", ())
                break
            if known:
                return None, None, {}, [("WARN", f"Coaxial: {exc} Going on with the last known port and login of {cfg.coaxial_provider}.")]
            if not isinstance(exc, NotYet) or time.monotonic() > until:
                raise
        time.sleep(3)
    p = answer.find(cfg.coaxial_provider, port, taken)
    if p is None and known:
        return answer, None, {}, [("WARN", f"{cfg.coaxial_provider}: {GONE}. " + (
            "Choose another source for it in Setup, Integration, Source." if first else "Remove it in Setup, or choose another source for it."))]
    p = p or answer.providers[0]
    changes, said = {k: v for k, v in answer.fields(p, password).items() if getattr(cfg, k) != v}, []
    if known and changes.keys() - {"coaxial"}:
        said.append(("NOTE", f"Coaxial has something else for {p.name} now. It is on port {p.port}."))
    return answer, p, changes, said


class Quiet:
    """Whether downloads have to wait: a tuner is in use, or was in the last QUIET seconds."""

    def __init__(self, in_use, stopped):
        self.in_use, self.last = in_use, None

        def watch():
            while not stopped.wait(1):
                self.waits()
        threading.Thread(target=watch, daemon=True, name="coaxial-quiet").start()

    def waits(self):
        now = time.monotonic()
        if self.in_use():
            self.last = now
        return self.last is not None and now - self.last < QUIET
