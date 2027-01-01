"""frontdoor: one address for all providers. The user name says which one.

Every further provider is a process of its own (see providers.py), and listens on this computer only.
The two ports of the first one are the door to all of them:

    /live/second-one/any/71.ts             a login with the name of a provider: its own process answers
    /player_api.php?username=second-one    the same, also when the login is posted
    /p/second-one/playlist.m3u, epg.xml    short links. /p/second-one/watch/... and /piece/... are in its lists
    everything else                        the first provider, by the code that was there before

Each connection carries one request. Its head is looked at without taking it out of the socket, so the
first provider's own code finds it untouched. For another one the head is sent on with a few lines changed,
and from then on bytes are passed both ways as they come. Nobody here knows what they mean.

What is asked for by a name never goes to another provider: a request that cannot be told is not answered.

Standard library only."""
import http.client
import io
import json
import random
import re
import selectors
import socket
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlsplit, urlunsplit

from xcstream.passthrough import kind_of

PATIENCE = 15        # seconds in which a request has to be here, as in the handlers of the two ports
LONGEST = 128 << 10  # bytes of a head
FORM = 64 << 10      # bytes of a posted login, as in _answer_posted_login()
LOOK = 48 << 10      # bytes that can be looked at while they stay in the socket. Systems keep little more there
PART = 256 << 10     # bytes that are on their way here at most. What waits beyond that waits in the provider's process
WAITING = 128        # connections that may wait to be accepted. Players open many at once
FIRST = "xcstream"   # the user name in the first provider's own playlist, so no other can have it
FRONT = "XCstream-Front"   # tells a provider's process at which address and by which name players reach it
API = "/player_api.php", "/panel_api.php"
ASKED_BY_QUERY = {**{path: path for path in (*API, "/get.php", "/xmltv.php", "/streaming/timeshift.php")},
                  "/playlist.m3u": "/get.php", "/m3u": "/get.php", "/epg.xml": "/xmltv.php"}
OPEN = "/playlist.m3u", "/m3u", "/epg.xml"   # of the first provider without a login
SHORT = re.compile(r"/p/([^/?#]+)(?:(/(?:playlist\.m3u|epg\.xml))(?=[?#]|$)|(/(?:watch|piece)/.+|/dashboard$|/api/status\.json$))")
OURS = b"host", b"connection", b"x-forwarded-for", FRONT.lower().encode()   # lines of a head that are written anew
END = re.compile(rb"\n\r?\n")
HERE = "127.0.0.1", "::1"


# ---------------------------------------------------------------- names and ports
# What somebody can choose, and words that begin an address.
USER, WORDS = re.compile(r"[a-z0-9_-]{2,30}"), {"live", "engine", "movie", "series", "timeshift", "watch", "piece", "direct"}


def automatic_names(specs):
    """The user name that each provider in the list always has: the name of its folder. It counts beside a chosen one."""
    names = []
    for spec in specs:
        name = spec["folder"]
        while name == FIRST or name in names or name != spec["folder"] and any(name == s["folder"] for s in specs):
            name += "-tv"
        names.append(name)
    return names


def user_names(specs):
    """The one that is shown: what was chosen (see providers.with_users), unless that is another one's."""
    names, always = [], automatic_names(specs)
    for i, spec in enumerate(specs):
        user = str(spec.get("user") or "")
        taken = {FIRST, *names, *always[:i], *always[i + 1:]}
        names.append(user if re.fullmatch(r"[a-z0-9_-]{1,40}", user) and user not in taken else always[i])
    return names


def first_user(cfg, specs=None):
    """That of the first provider. Every name that is not another one's leads to it, so an old one still does."""
    from xcstream import providers
    specs = getattr(cfg, "providers", []) if specs is None else specs
    name, others = providers.slug(getattr(cfg, "provider_name", "")) or FIRST, {*automatic_names(specs), *user_names(specs)}
    chosen = getattr(cfg, "player_user", "")
    if re.fullmatch(r"[a-z0-9_-]{1,40}", chosen) and chosen not in others:
        return chosen
    while name in others:
        name += "-1"
    return name


def typed_user(text, main, specs, folder=""):
    """What somebody chose in Setup, "" for the automatic one. `folder`: of the provider, "" for the first.
    `main` has the settings of the first, and `specs` what was chosen for the others."""
    name = text.strip().lower()
    if name == "-":
        return ""
    if not USER.fullmatch(name):
        raise ValueError("Use 2 to 30 letters and numbers, - or _, without spaces.")
    taken = set()
    for spec, always, user in zip(specs, automatic_names(specs), user_names(specs)):
        if spec["folder"] != folder:
            taken |= {always, user}
        elif name == always:
            return ""
    if folder:
        taken |= {FIRST, first_user(main, specs), first_user(SimpleNamespace(provider_name=main.provider_name), specs)}
    if name in taken:
        raise ValueError("Another provider has this user name.")
    if name in WORDS:
        raise ValueError("This word has another meaning in a link. Choose another one.")
    return name


def own(settings):
    """Whether a provider has ports of its own. One from before there was this has those it was given."""
    if "own_ports" in settings:
        return str(settings["own_ports"]).lower() in ("true", "1", "yes", "on")
    return "proxy_port" in settings or "dashboard_port" in settings


def own_in(path):
    try:
        return own(json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError, TypeError):
        return False


_chosen, _choosing = {}, threading.Lock()


def private_ports(who, used):
    """Two that are free on this computer, below those that systems give out by themselves. No two providers
    get the same, also while one of them is still starting."""
    with _choosing:
        _chosen.pop(who, None)
        taken = {*used, *(port for pair in _chosen.values() for port in pair)}
        for port in random.sample(range(20000, 32000), 500):
            if not taken & {port, port + 1}:
                try:
                    with socket.socket() as a, socket.socket() as b:
                        a.bind((HERE[0], port)), b.bind((HERE[0], port + 1))
                except OSError:
                    continue
                _chosen[who] = port, port + 1
                return _chosen[who]
    raise OSError("no free ports")


# ---------------------------------------------------------------- the door
class Refused(Exception):
    """(status, text)"""


class FrontDoor:
    """`specs` is the list of the settings file, `processes` has the Provider of each, `ports` are the two
    that players know, and `host()` is the name of this computer for them.
    `first()` is the user name and the password of the first provider."""

    def __init__(self, specs, processes, ports, host, first=None):
        self.providers = {name: (name, p) for names in (automatic_names(specs), user_names(specs)) for name, p in zip(names, processes)}
        self.ports, self.host, self.first = ports, host, first

    def open(self, server):
        """Before `server`, one of the two, begins to answer."""
        plain = server.finish_request
        server.finish_request = lambda request, address: self.takes(request, address) or plain(request, address)
        server.socket.listen(WAITING)

    def takes(self, player, address):
        """Serves the request of another provider. False when it is the first one's. Nothing was read then."""
        until = time.monotonic() + PATIENCE
        try:
            try:
                found = self.whose(player, until)
                if not found:
                    player.settimeout(None)
                    return False
                self.carry(player, address, *found, until)
            except Refused as exc:
                refuse(player, *exc.args)
        except OSError:
            pass   # the player left, or its request never was whole
        return True

    def whose(self, player, until):
        """(provider, method, path, version) of a request with the name of another provider, else None."""
        line = peek(player, until, lambda data: data if b"\n" in data else None)
        words = line.partition(b"\n")[0].decode("latin-1").split()   # as http.server does it
        if len(words) != 3 or words[0] not in ("GET", "HEAD", "POST"):
            return None
        method, asked, version = words
        try:
            u = urlsplit("/" + asked.lstrip("/") if asked.startswith("//") else asked)
            path, query = u.path, parse_qs(u.query, keep_blank_values=True)
            if method == "POST" and (path not in API or "username" not in query):
                if path not in API:
                    return None   # nothing else is posted
                query = parse_qs((peek(player, until, form) or b"").decode("utf-8", "replace"), keep_blank_values=True)
        except (ValueError, http.client.HTTPException):
            return None   # the first one's code answers that as it always did
        there = asked if asked.startswith("/") else urlunsplit(u._replace(scheme="", netloc=""))
        there = "/" + there.lstrip("/")
        parts, short = path.split("/"), SHORT.match(there)
        if short:
            user, there = short[1], ASKED_BY_QUERY[short[2]] + there[short.end():] if short[2] else short[3]
        elif path in ASKED_BY_QUERY:
            user, there = query.get("username", [""])[0], ASKED_BY_QUERY[path] + there[len(path):]
        elif len(parts) > 4 and parts[1] in ("live", "movie", "series", "timeshift"):
            user = parts[2]
        else:
            user = parts[1] if kind_of(path) == "live" else ""
        found = self.providers.get((user if path in ASKED_BY_QUERY else unquote(user)).strip().casefold())
        if not found and user and self.first and path in OPEN:
            # These are open, and the first one's has its password in it. Who asks for somebody else by name must not get it.
            name, word = self.first()
            if user.strip().casefold() not in (name, FIRST) and word and query.get("password", [""])[0] != word:
                raise Refused(403, "No provider has this user name.")
        return found and (found, method, there, version)

    def carry(self, player, address, found, method, there, version, until):
        name, p = found
        data, whole = b"", form if method == "POST" else lambda data: END.search(data, max(0, len(data) - 65540))
        while whole(data) is None:
            if len(data) > LONGEST + FORM:
                raise Refused(431, "The request is too long.")
            player.settimeout(max(0.01, until - time.monotonic()))
            more = player.recv(65536)
            if not more:
                raise OSError("the player left")
            data += more
        end = END.search(data).end()
        sent = form(data) if method == "POST" else b""
        head = self.head(player, address, name, f"{method} {there} {version}", data[data.index(b"\n") + 1:end])
        # It has answered by its key since it was started, so what listens there is no stranger.
        if p.state not in ("Running", "No answer") or p.process.poll() is not None:
            raise Refused(503, f"{p.name} is not running.")
        try:
            child = socket.create_connection(p.address if there in ("/dashboard", "/api/status.json") else p.door, timeout=5)
        except OSError:
            raise Refused(503, f"{p.name} does not answer.") from None
        with child:
            child.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, PART)   # else the system keeps megabytes here for a slow player
            for s in (player, child):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            child.sendall(head + sent)
            pump(player, child)

    def head(self, player, address, name, line, rest):
        """What the provider's process is asked. The lines of this door come first, because the first of a kind counts."""
        kept, theirs, skip = [], {}, True   # a line that begins with a space belongs to the one before
        for one in re.findall(rb"[^\n]*\n", rest):
            if one[:1] not in (b" ", b"\t"):
                key, _, value = one.partition(b":")
                skip = key.strip().lower() in OURS
                if skip:
                    theirs.setdefault(key.strip().lower(), []).append(value.decode("latin-1").strip())
            if not skip:
                kept.append(one)
        who = address[0]
        if who in HERE:   # a proxy on this computer, as in players.py. Nobody else is believed
            said = ",".join(theirs.get(b"x-forwarded-for", [])).split(",")[-1].strip()
            who = said if re.fullmatch(r"[\w.:%\[\]-]{1,64}", said) else who
        lines = (line, f"Host: {self.reached(player, theirs.get(b'host', [''])[0])}", f"X-Forwarded-For: {who}",
                 f"{FRONT}: {name} {self.host()} {self.ports[0]} {self.ports[1]}", "Connection: close")
        return "".join(x + "\r\n" for x in lines).encode("latin-1", "replace") + b"".join(kept)

    @staticmethod
    def reached(player, host):
        """The address the player used. Without one the process would say its own."""
        try:
            u = urlsplit("//" + host)
            if re.fullmatch(r"[!-~]+", host) and u.hostname and u.port != 0:
                return host
        except ValueError:
            pass
        here, port = player.getsockname()[:2]
        here = here.removeprefix("::ffff:")
        return f"[{here}]:{port}" if ":" in here else f"{here}:{port}"


def peek(player, until, whole):
    """What whole() makes of the request, looked at while it stays in the socket."""
    before, wait = 0, 0.002
    while True:
        player.settimeout(max(0.01, until - time.monotonic()))
        data = player.recv(LOOK, socket.MSG_PEEK)
        found = whole(data)
        if found is not None or not data:
            return data if found is None else found
        if len(data) == LOOK:
            raise Refused(431 if b"\n" in data else 414, "The request is too long.")
        if time.monotonic() > until:
            raise TimeoutError
        wait = 0.002 if len(data) > before else min(0.05, wait * 2)   # recv() does not wait for more than is there
        before = len(data)
        time.sleep(wait)


def form(data):
    """The posted form, b"" when there is none or nobody reads it, None while it is not whole."""
    end = END.search(data)
    if not end:
        return None
    headers = http.client.parse_headers(io.BytesIO(data[data.index(b"\n") + 1:end.end()]))
    if headers.get("Transfer-Encoding"):
        raise Refused(411, "Send the login with its length.")   # nobody reads it, so nobody would know whose it is
    size = headers.get("Content-Length") or "0"
    size = int(size) if size.isdigit() and int(size) <= FORM else 0
    return data[end.end():end.end() + size] if len(data) >= end.end() + size else None


def refuse(player, code, text):
    body = (text + "\n").encode("utf-8", "replace")
    player.setblocking(False)
    try:
        while player.recv(65536):   # what was not read would cut the answer off
            pass
    except BlockingIOError:
        pass
    player.settimeout(5)
    player.sendall(f"HTTP/1.1 {code} {http.client.responses[code]}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                   f"Content-Length: {len(body)}\r\nRetry-After: 5\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n".encode() + body)


def pump(player, child):
    """Until one of them is done. No more is taken from the process while the player has not got the last of it."""
    room, at, end, stays = memoryview(bytearray(PART)), 0, 0, True
    player.setblocking(False), child.setblocking(False)
    now = {player: 0, child: 0}
    with selectors.DefaultSelector() as both:
        while True:
            for s, want in ((player, stays * selectors.EVENT_READ | (at < end) * selectors.EVENT_WRITE), (child, (at == end) * selectors.EVENT_READ)):
                if want != now[s]:
                    both.modify(s, want) if want and now[s] else both.register(s, want) if want else both.unregister(s)
                    now[s] = want
            ready = {key.fileobj: events for key, events in both.select()}
            try:
                if ready.get(player, 0) & selectors.EVENT_READ and not player.recv(65536):   # anything else is a second request, which nobody gets
                    stays = False
                    try:
                        child.shutdown(socket.SHUT_WR)   # it sees what this one saw, and ends when it likes
                    except OSError:
                        pass
                if child in ready:
                    at, end = 0, child.recv_into(room)
                    if not end:
                        return
                if at < end:
                    at += player.send(room[at:end])
            except BlockingIOError:
                pass


# ---------------------------------------------------------------- in the provider's process
def real_player(h):
    """The address of the player, when a proxy on this computer or the door says so."""
    if h.client_address[0] in (*HERE, h.connection.getsockname()[0]) and h.headers.get("X-Forwarded-For"):
        h.client_address = h.headers["X-Forwarded-For"].split(",")[-1].strip(), h.client_address[1]


def through(h):
    """How players reach this provider, of a request that came through the door, else None."""
    said = (h.headers.get(FRONT) or "").split()
    return SimpleNamespace(name=said[0], stream=f"http://{said[1]}:{said[2]}", lists=f"http://{said[1]}:{said[3]}") if len(said) == 4 else None


def pieces_at(h, here):
    """What the addresses of pieces of HLS begin with."""
    door = through(h)
    return f"{here}/p/{door.name}" if door else here


def playlist_for(h, data, word=""):
    """The playlist, with the addresses and the name that lead through the door."""
    door = through(h)
    if not door:
        return data
    guide = f"{door.lists}/p/{door.name}/epg.xml" + (f"?password={quote(word, safe='')}" if word else "")
    data = re.sub(rb"(?m)^http://[^/\r\n]+/(live|movie|series)/[^/\r\n]+/", rf"{door.stream}/\1/{door.name}/".encode(), data)
    data = re.sub(rb"(?m)^http://[^/\r\n]+/watch/", f"{door.stream}/p/{door.name}/watch/".encode(), data)
    return f'#EXTM3U url-tvg="{guide}" x-tvg-url="{guide}"\n'.encode() + data.partition(b"\n")[2]


# ---------------------------------------------------------------- in Setup
NEEDS_PORTS = "HDHomeRun and Direct need ports of this provider's own. Turn on Own Ports in Network."
NETWORK = {False: "It uses the ports of the first provider, and its user name leads to it.",
           True: "It has open ports of its own. It can be reached at those of the first provider too, by its user name. Press I while XCstream runs to see its links."}


def network_rows(cfg):
    from xcstream.setup import SECTIONS, Setting
    fields = [Setting("own_ports", "Own Ports", ""), *(f for f in SECTIONS["Network"][1] if cfg.own_ports or f.key in ("upstream_user_agent", "player_password"))]
    return [(f.label, f.display(cfg), f) for f in fields]


def links(here, name, word, *, lists, guide):
    """[(label, text)] for one provider. `here` is http://host:port of the first one."""
    key = f"?password={quote(word, safe='')}" if word else ""
    rows = [("Xtream server", here), ("User name", name), ("Password", word or "any"), ("M3U", f"{here}/p/{name}/playlist.m3u{key}")] if lists else []
    return rows + ([("EPG", f"{here}/p/{name}/epg.xml{key}")] if guide else []) + [("Dashboard", f"{here}/p/{name}/dashboard")]


LOGINS = 8   # more do not fit on a small screen


def logins(here, people):
    """[(label, text)] of how to sign in. `people`: (provider, user name, password or "") of every provider."""
    rows = [("Xtream server", here)] + [(name, f"user name {user}, password {word or 'any'}") for name, user, word in people[:LOGINS]]
    return rows + ([("And", f"{len(people) - LOGINS} more")] if len(people) > LOGINS else [])
