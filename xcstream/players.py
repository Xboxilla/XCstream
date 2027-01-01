"""players: what XCstream offers to players besides the playlist of live channels.

    /player_api.php, /panel_api.php      signing in with Xtream, and all lists
    /get.php, /xmltv.php                 the same playlist and guide, where Xtream players look for them
    /movie/, /series/, /timeshift/       movies, episodes and catch-up, straight from the provider
    /piece/                              the pieces of those that are HLS
    /live/, /USER/PASS/ID, /watch/       live, from the engine. Everyone on a channel shares one tuner

A movie, an episode or a catch-up show takes one of the tuners while it plays, with the status PASS.
It has no engine: no FFmpeg, no ring, no recovery. The rules are in tunercount.py, and the video is
in passthrough.py. Lists come from catalog.py.

The channels keep the IDs XCstream gives them. Players that sign in ask by the number in the provider's
address, so refresh() notes which channel each number is.

Players sign in with the password of login.py."""
from collections import deque
from contextlib import contextmanager
import hashlib
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qs, quote, unquote, urlsplit
from weakref import WeakValueDictionary

from xcstream import coaxial, frontdoor
from xcstream import login
from xcstream.catalog import M3U, Xtream, clean, ending, login_in, media, open_source, spelled
from xcstream.input_sources import has_guide, live_source
from xcstream.passthrough import kind_of, live_channel, open_piece, pass_through, piece_address, what_is
from xcstream.sharedlive import SharedLive
from xcstream.tunercount import LINGER, PIECES, SWITCH, NoTuner, TunerCount

API = "/player_api.php", "/panel_api.php"
RENAMED = 6 * 3600   # seconds before the provider is asked again for the names of its groups
SAME = 1.5      # seconds a player may take to close live when it opens catch-up of the channel, and the other way around
COAXIAL_KEEPS = 6, 0.6   # Coaxial keeps a channel that played for less than 5 seconds open at the provider, for 0.4 after the last reader left
CLOSING = 8     # seconds to wait at most until the engine has closed a channel that was left
OF_CATCHUP = {"catchup", "catchup-type", "catchup-days", "catchup-source", "timeshift", "tvg-rec"}


def private(path):
    """Whether an address can have a login in it, so that the log leaves it out."""
    path = path.split("?", 1)[0]
    return path in (*API, "/get.php", "/xmltv.php") or path.startswith(("/p/", "/piece/", "/live/", "/movie/", "/series/", "/timeshift/", "/streaming/")) or kind_of(path) is not None


def live_number(numbers, channel):
    """The number catch-up of this channel is asked for by."""
    return next((n for n, c in numbers.items() if c == channel), "")


def path_of(url):
    try:
        return urlsplit(url).path
    except ValueError:   # one bad line of a playlist
        return ""


def same(url):
    """What two spellings of one channel have in common: 71.ts and 71.m3u8, with one key or another."""
    return re.sub(r"\.\w+$", "", url.partition("?")[0])


class Playing:
    """What one player has of a movie, an episode or a catch-up show, for the pages of the terminal."""
    WINDOW = 5   # seconds the speed is taken over
    NEAR = 4 << 20   # bytes. Parts overlap a little. The end of a file that is only looked at is smaller than this
    USUAL = 1_000_000   # bytes a second of video, when nothing says how long it is. Players ask again long before they have none
    MOST = 60        # seconds of it that count for keeping the tuner. Measured: 31 between two parts as a rule, 95 once, and STAYS comes on top

    def __init__(self, player, kind, item):
        self.player, self.kind, self.item, self.title, self.show, self.channel, self.aired = player, kind, item, item, "", "", ""
        self.at = self.size = self.sent = 0   # bytes
        self.pieces = False   # HLS
        self.seconds = self.ends = 0   # how long it is, when known, and when the player has played all it got
        self.looks = False   # at the end, to find out how long it is
        self.lock, self.times = threading.Lock(), deque()

    @property
    def page(self):
        return "CATCH-UP" if self.kind == "catch-up" else "VOD"

    def named(self, title):
        self.title = str(title)
        self.show, self.channel, self.aired = (getattr(title, k, "") for k in ("show", "channel", "aired"))

    def header(self, name, value):
        """Where in the file an answer begins, and how large the file is."""
        if name == "Content-Range":
            span, _, size = value.removeprefix("bytes ").partition("/")
            begin = span.partition("-")[0]
            if begin.isdigit() and size.isdigit() and not self.pieces:
                begin, self.size = int(begin), int(size)
                self.looks = self.size - begin <= self.NEAR and begin - self.at > self.NEAR
                if not self.looks:
                    if abs(begin - self.at) > self.NEAR:   # a skip: what it had is thrown away
                        self.ends = 0
                    elif begin < self.at:   # what was still on its way when it hung up comes again
                        self.ends -= (self.at - begin) / self.rate()
                    self.at = begin
        elif name == "Content-Type" and "mpegurl" in value.lower():   # a list, and the length is that of the list
            self.pieces, self.size = True, 0
        elif name == "Content-Length" and not self.pieces and value.isdigit() and not self.size:
            self.at, self.size = 0, int(value)

    def wrote(self, n):
        now = time.monotonic()
        with self.lock:
            self.sent += n
            if not self.looks:
                self.at += n
                self.ends = max(now, self.ends) + n / self.rate()
            if not self.times or now - self.times[-1][0] > 0.25:
                self.times.append((now, self.sent - n))
            while self.times and now - self.times[0][0] > self.WINDOW:
                self.times.popleft()

    def rate(self):
        """Bytes of a second of video."""
        return self.size / self.seconds if self.size and self.seconds else self.USUAL

    def lasts(self, seconds):
        """Its length, which for a movie is learned while it plays already."""
        with self.lock:
            now, rate, self.seconds = time.monotonic(), self.rate(), seconds
            if self.ends > now:
                self.ends = now + (self.ends - now) * rate / self.rate()

    def ahead(self):
        """Seconds of video that the player has and did not play yet. It asks for no more until then."""
        return 0 if self.pieces else min(self.MOST, max(0, self.ends - time.monotonic()))

    def speed(self):
        """Bytes a second."""
        now = time.monotonic()
        with self.lock:
            old = next(((t, n) for t, n in self.times if now - t <= self.WINDOW), None)
            return (self.sent - old[1]) / max(1, now - old[0]) if old else 0

    def part(self):
        """0 to 1: where the player is in it, which is what it got without what it did not play yet. Nobody
        tells when it is paused, so then this goes on to what it got. None when the length is not known, as with HLS."""
        if not self.size or not self.seconds:
            return None
        return min(1, max(0, self.at / self.size - max(0, self.ends - time.monotonic()) / self.seconds))


class Name(str):
    """The name of a row. `playing` is what its page shows."""
    playing = None


class Censored:
    """A player's connection for a text of the provider: its login becomes as many x."""

    def __init__(self, file, source):
        self.file, self.rest = file, b""
        logins = [(source.user, source.word)] if isinstance(source, Xtream) else [(unquote(u), unquote(w)) for u, w in source.logins]
        parts = []
        for login in logins:
            user, word = (spelled(x).replace("|" + re.escape("&"), "|&amp;|&") for x in login)
            parts += [f"{user}[:/]{word}"] + ([f"={word}"] if len(login[1]) > 2 else [])
        self.pattern = re.compile("|".join(parts).encode("utf-8") or b"(?!)")
        self.longest = max((5 * len((u + w).encode()) + 1 for u, w in logins), default=1)
        self.begun = self.packed = False

    def write(self, data):
        if not self.begun:
            self.begun, self.packed = True, bytes(data[:2]) == b"\x1f\x8b"
        if self.packed:   # a file that is packed: nothing can be seen in it, and it has to stay whole
            self.file.write(data)
            return len(data)
        text = self.pattern.sub(lambda m: b"x" * len(m[0]), self.rest + bytes(data))
        keep = min(len(text), self.longest - 1)   # it can be cut in two
        self.rest = text[len(text) - keep:]
        self.file.write(text[:len(text) - keep])
        return len(data)

    def flush(self):
        self.file.write(self.rest)
        self.rest = b""
        self.file.flush()

    def __getattr__(self, name):
        return getattr(self.file, name)


class Meter:
    """A player's connection that notes what goes out."""

    def __init__(self, file, playing):
        self.file, self.playing = file, playing

    def write(self, data):
        n = self.file.write(data)
        self.playing.wrote(len(data))
        return n

    def __getattr__(self, name):
        return getattr(self.file, name)


class Players:
    """One for the program. `take`, `give` and `rename` are those of TunerCount, `free()` says whether a
    tuner is, `guide()` returns the published XMLTV, `rewrite()` writes the playlist again, and `engine` is the address of the stream port."""

    def __init__(self, cfg, folder, engine, *, take, give, rename, free, guide, rewrite=lambda: None, log=lambda message: None, wait=lambda: False):
        self.cfg, self.folder, self.engine_at, self.free, self.guide, self.rewrite, self.log = cfg, Path(folder), engine.rstrip('/'), free, guide, rewrite, log
        self.wait = wait   # whether lists must not be asked for now, see coaxial.Quiet
        self.count, self.shared = TunerCount(take, give, rename), SharedLive()
        self.source, self.numbers, self.places = None, {}, {}   # number -> channel, address -> number
        self.ready, self.films, self.urls = ({}, {}, {}), {}, {}   # channel -> the address of what is a movie, or -> its own
        self.renamed = threading.Event()
        self.engines, self.engines_lock = [], threading.Lock()   # addresses of /engine/ that the engine has now
        self.short = {}   # with Coaxial: what was on a channel that was closed early -> when that was
        self.first = {}   # what is on a channel -> the first channel with it
        self.streams, self.learning = {}, None   # channel -> what is on it, whatever its ID is now
        self.playing = WeakValueDictionary()   # each is kept by the tuner that has it
        self.groups = {}   # of an Xtream login: number -> name. By number, players would sort them and lose the provider's order

    # ---------------------------------------------------------------- the source
    def refresh(self, path, lineup):
        """Before a new lineup is used. `path` is the file it came from, so nothing is fetched twice."""
        try:
            self.source = self.opened(path) or self.source
        except Exception as exc:   # what was read before stays, and live does not need it
            self.log(f"Movies and catch-up not available: {type(exc).__name__}")
        source, places, numbers, streams, channels = self.source, {}, {}, {}, {}
        items = source.items if isinstance(source, M3U) else {}
        for n, e in items.items():
            places.setdefault(e["url"], n)   # one address can be there twice, in two groups
        self.places = places
        lineup = self.renumber(lineup, items)
        owners = self.owners(lineup)
        for channel, entry in lineup.items():
            number = ending_in = self.number(channel, entry["url"])
            if number and owners.get(number, same(entry["url"])) != same(entry["url"]):
                number = None
            channels.setdefault(entry["url"], channel)
            # Who watches one stream is on one tuner, and it is opened again at the address it has then. So this
            # must never become another channel's. The number in an address of a get.php link is not sure enough.
            sure = ending_in and (isinstance(source, M3U) or live_source(self.cfg) == "xtream")
            what = ending_in if sure else same(entry["url"]) if ending_in else entry["url"]
            streams[channel] = hashlib.sha256(what.encode("utf-8", "replace")).hexdigest()[:16]
            if number:
                numbers.setdefault(number, channel)
        for n, e in items.items():
            if e["kind"] == "live" and e["url"] in channels:
                numbers.setdefault(str(n), channels[e["url"]])
        self.ready = numbers, streams, {channel: e["url"] for channel, e in lineup.items()}
        self.films = {channel: path for channel, e in lineup.items() if not (path := self.entry(channel, e, {})[1]).startswith(("/live/", "/watch/"))}
        if live_source(self.cfg) == "xtream" and source and lineup:
            self.learn_groups()
        return lineup

    def renumber(self, lineup, items):
        """In a playlist that numbers nothing itself, a channel had its place in the list as its ID. That is another
        channel's as soon as one is added above it. Those get the number that catalog.py keeps for them."""
        named, new = {(e["url"], e["name"]): n for n, e in items.items()}, {}
        for channel, entry in lineup.items():
            if entry.get("by_place"):
                number = named.get((entry["url"], entry["name"])) or self.number(channel, entry["url"])
                if number:
                    channel = f"xc-{number}"
            while channel in new:
                channel += "_2"
            new[channel] = entry
        return new

    def use(self):
        """What refresh() read, from now on. For the moment in which the lineup is changed, under its lock."""
        self.numbers, self.streams, self.urls = self.ready
        self.first = {}
        for channel, mark in self.streams.items():
            self.first.setdefault(mark, channel)

    def owners(self, lineup):
        """number -> the address it is for, of those that several channels end in, on other servers or in other
        folders. The one with the login on the provider's server has it, and nobody when that is not clear."""
        found, out = {}, {}
        for channel, entry in lineup.items():
            number = self.number(channel, entry["url"])
            if number:
                found.setdefault(number, set()).add(same(entry["url"]))
        for number, addresses in found.items():
            if len(addresses) > 1:
                own = [a for a in addresses if isinstance(self.source, Xtream) and self.source.hide(a) != a]
                own = [a for a in own if a.startswith(self.source.server + "/")] or own[:len(own) == 1]
                out[number] = min(own, key=lambda a: (len(a), a), default="")   # of two on that server both are the same stream
        return out

    def current(self, mark):
        """The address that a stream has in the lineup now, for one that plays and has to be opened again."""
        return self.urls.get(self.first.get(mark))

    def learn_groups(self):
        """The names of the groups, beside everything else: a provider that is silent must not hold up the start."""
        done, late = threading.Event(), threading.Event()

        def learn():
            wait = 60
            while True:
                try:
                    groups = {str(c.get("category_id")): clean(c.get("category_name") or "") for c in self.source.ask("get_live_categories")}
                    changed, self.groups = groups != self.groups, groups
                    if late.is_set() and changed:
                        self.rewrite()
                    wait = RENAMED
                except Exception as exc:   # numbered groups are better than none
                    self.log(f"Names of groups not available yet: {type(exc).__name__}")
                    wait = min(2 * wait, RENAMED)
                late.set()
                done.set()
                self.renamed.wait(wait)
                self.renamed.clear()
                while self.wait():
                    time.sleep(5)
        if self.learning:   # it is there already: now, for the new lineup
            self.renamed.set()
            return
        self.learning = threading.Thread(target=learn, daemon=True, name="groups")
        self.learning.start()
        if not done.wait(5):   # as a rule they are there for the first playlist
            late.set()

    def opened(self, path):
        cfg, kind = self.cfg, live_source(self.cfg)
        if kind == "none":
            return None
        of = cfg.xtream_server if kind == "xtream" else cfg.m3u_path
        file = str(self.folder / f"players-{hashlib.sha256(of.encode()).hexdigest()[:16]}.json")
        source = self.source
        if source is None:
            source = Xtream(cfg.xtream_server, cfg.xtream_username, cfg.xtream_password, file) if kind == "xtream" else None
            if source is None:
                source = open_source(cfg.m3u_path, file) if login_in(cfg.m3u_path) else M3U(cfg.m3u_path, file)
        if isinstance(source, M3U):
            if path is None:
                return None
            source.path = str(path)
            source.load()
        if has_guide(cfg) or coaxial.used(cfg):   # Coaxial: a whole guide is not fetched for the name of one show while that plays
            source.own_guide = str(self.folder / "XCstream.xml")
        return source

    def below(self, url):
        """The path without the folder that the provider's server is in."""
        return path_of(url).removeprefix(path_of(self.source.server)) if isinstance(self.source, Xtream) else path_of(url)

    def number(self, channel, url):
        """The number players ask for this channel by, or None."""
        if isinstance(self.source, M3U):
            n = self.places.get(url)
            return str(n) if n else None
        if live_source(self.cfg) == "xtream" and channel.startswith("xc-"):
            number = channel[3:].partition("_")[0]   # "71_2" is 71, which is there twice
            return number if number.isdecimal() else None
        m = media(self.below(url))
        return m[4] if m and m[1] in (None, "live") else None

    def entry(self, channel, entry, attributes):
        """(attributes, path) of a channel in the playlist. What can be watched later gets an address that
        players can make catch-up from, and movies and episodes do not go through the live engine."""
        watch = f"/watch/{quote(str(channel), safe='')}"
        attributes = {k: v for k, v in attributes.items() if k.lower() not in OF_CATCHUP}   # those lead past XCstream
        number = attributes.pop("xcstream-num", "")
        if attributes.get("tvg-chno", "").startswith("xc-"):   # a name XCstream gave it. Players would take it for the number
            del attributes["tvg-chno"]
            if number:
                attributes["tvg-chno"] = number
        if source_hides := self.source and self.source.hide:   # pictures from the provider's server, with the login in the address
            attributes = {k: "" if "://" in v and source_hides(v) != v else v for k, v in attributes.items()}
        if self.groups.get(attributes.get("group-title")):
            attributes["group-title"] = self.groups[attributes["group-title"]]
        source, url = self.source, entry["url"]
        if source is None:
            return attributes, watch
        if isinstance(source, M3U):
            n = self.places.get(url)
            e = source.items.get(n)
            if not e:
                return attributes, watch
            if e["kind"] != "live":
                return attributes, f"/{e['kind']}{self.login}{n}.{ending(url)}"
            days = source.days(e)
        else:
            m = media(self.below(url))
            if m and m[1] in ("movie", "series"):
                return attributes, f"/{m[1]}{self.login}{m[4]}{m[5] or ''}"
            n = self.number(channel, url)
            days = M3U.days({**{k.lower(): v for k, v in entry.get("raw_attrs", {}).items()}, "url": self.below(url)}) if n else 0
        if not n or self.urls.get(self.numbers.get(str(n))) != url:   # that number is another channel's, of another server, or nobody's
            return attributes, watch
        if days:
            attributes.update({"catchup": "xc", "catchup-days": str(days)})
        return attributes, f"/live{self.login}{n}.ts"   # the provider's own number, so that players know the channel again. They make the address of catch-up from this one

    # ---------------------------------------------------------------- requests
    def handle(self, h, form="", always=False):
        """Answers the request of the BaseHTTPRequestHandler `h` if it is one of those above, else returns
        False. Its own addresses have to be looked at first: /a/b/NUMBER is a channel here."""
        u = urlsplit(h.path)
        path, kind = u.path, kind_of(u.path)
        if not (always or self.cfg.standard_m3u_enabled) or not (kind or path in (*API, "/get.php", "/xmltv.php") or path.startswith("/piece/")):
            return False
        self.prepare(h)
        q = {k: v[0] for k, v in parse_qs(f"{u.query}&{form}", keep_blank_values=True).items()}
        try:
            if not always and not path.startswith("/piece/") and not login.right(self.cfg, path, q):
                return self.refuse(h, path)
            if path == "/get.php":
                self.send(h, 200, self.playlist(h), "audio/x-mpegurl; charset=utf-8")
            elif path == "/xmltv.php":
                self.xmltv(h)
            elif kind == "live":
                channel = self.numbers.get(live_channel(path))
                self.watch(h, channel) if channel else self.send(h, 404)
            elif self.source is None:
                self.send(h, 503, more=[("Retry-After", "10")])   # not read yet, or the provider is away
            elif path in API:
                self.send(h, 200, self.source.answer(q, *self.at(h), h.headers.get("User-Agent"), self.cfg.available_tuners))
            elif path.startswith("/piece/"):
                found = open_piece(h.path)
                if found:
                    self.play(h, found[0], found[1], self.source.show(found[2]), PIECES)
                else:
                    self.send(h, 403)
            else:
                address = self.source.address(path, u.query)
                if address:
                    self.play(h, *what_is(path, q), address)
                else:
                    self.send(h, 404)
        except NoTuner as exc:
            self.send(h, 503, more=[("XCstream-Reason", exc.reason), ("Retry-After", "2")])
        except Exception as exc:
            if not h.begun:   # else a part went out, so it ends there
                code = getattr(exc, "code", None)
                self.send(h, code if type(code) is int and 400 <= code < 600 else 502)
        return True

    def refuse(self, h, path):
        """A wrong password, in the form that Xtream players know."""
        self.send(h, 200 if path in API else 403, b'{"user_info":{"auth":0}}' if path in API else b"")
        return True

    @property
    def login(self):
        """What is in the addresses of the playlist."""
        return f"/{frontdoor.first_user(self.cfg)}/{quote(login.word_in(self.cfg) or login.USER, safe='')}/"

    def prepare(self, h):
        h.begun, h.close_connection = False, True
        frontdoor.real_player(h)
        h.protocol_version = "HTTP/1.1"   # parts of files need it. Each answer closes the connection
        sends = h.send_response

        def send_response(*a):
            h.begun = True
            sends(*a)
        h.send_response = send_response
        if self.cfg.upstream_user_agent:   # as for live
            del h.headers["User-Agent"]
            h.headers["User-Agent"] = self.cfg.upstream_user_agent

    @staticmethod
    def send(h, code, body=b"", kind="application/json; charset=utf-8", more=()):
        h.send_response(code)
        for k, v in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"), ("Connection", "close"), *more):
            h.send_header(k, v)
        h.end_headers()
        if h.command != "HEAD":
            for i in range(0, len(body), 65536):   # the time limit is for each write, and a slow TV needs minutes for a large list
                h.wfile.write(body[i:i + 65536])

    @staticmethod
    def at(h):
        """XCstream at the address the player used."""
        u = urlsplit("//" + (h.headers.get("Host") or ""))
        host = u.hostname or h.connection.getsockname()[0]
        return f"[{host}]" if ":" in host else host, u.port or (80 if u.hostname else h.server.server_address[1])

    def playlist(self, h):
        return frontdoor.playlist_for(h, (self.folder / "XCstream.m3u").read_bytes(), login.word_in(self.cfg))

    def xmltv(self, h):
        guide = self.guide()
        if guide:
            self.send(h, 200, guide, "application/xml; charset=utf-8")
        elif not has_guide(self.cfg) and self.source and self.source.guide():   # none is set, so the provider's own
            h.wfile = Censored(h.wfile, self.source)
            pass_through(h, self.source.guide())
            h.wfile.flush()
        else:
            self.send(h, 503 if has_guide(self.cfg) else 404)

    # ---------------------------------------------------------------- live
    def watch(self, h, channel):
        """The engine's stream of a channel, shared by everyone who watches it."""
        frontdoor.real_player(h)
        if h.command == "HEAD":   # no tuner for that, and no length: it has none
            h.send_response(200)
            for k, v in (("Content-Type", "video/mp2t"), ("Connection", "close")):
                h.send_header(k, v)
            return h.end_headers()
        if channel in self.films:   # of an M3U, asked for as a channel. The engine would open it again and again
            h.path = self.films[channel]
            return self.handle(h, always=True)
        # With what is on it: in some playlists the ID is only the place in the list, and becomes another channel's.
        channel = self.first.get(self.streams.get(channel), channel)   # of those with one stream always the same
        address, player = f"{self.engine_at}/engine/{quote(channel, safe='')}?{self.streams.get(channel, '')}", h.client_address[0]
        mark = address.partition("?")[2]
        self.count.go_on(player)
        if not self.playing_at(mark):
            self.make_room(player, mark, live_number(self.numbers, channel))
        self.shared.watch(h, self.playing_at(mark) or address)

    def playing_at(self, mark):
        """The address of a stream in shared.channels. It can play under an ID that it had before."""
        return next((a for a in list(self.shared.channels) if mark and a.endswith("?" + mark)), None)

    def make_room(self, player, mark=None, number=None):
        """Before a connection to the provider is opened. What this player left a moment ago is closed first,
        so that the provider never has two for one channel, and so that changing the channel works with the
        last tuner. A channel somebody still watches or records is never ended for it. `number`: the channel's,
        when it is live that is opened, so that its catch-up is closed."""
        began = time.monotonic()
        while True:
            left = time.monotonic() - began
            here = lambda a: bool(mark) and a.endswith("?" + mark)
            self.shared.let_go(here)
            if number:
                self.count.leave(player, "catch-up", number)
            free = self.free()
            if not free:
                self.shared.let_go()
                with self.count.lock:
                    self.count.let_go(player)
            with self.engines_lock:
                closing = [a for a in self.engines if a not in self.shared.channels]
            if any(map(here, closing)) or (closing and not free):
                wait = CLOSING
            elif self.shared.watched_by(player, here) if not number else (player, "catch-up", number) in self.count.lines:
                wait = SAME   # the same channel, live and from earlier: most players close the one just after they open the other
            elif free or self.free():
                return
            else:   # the player opens the new one before it closes the old one
                wait = SWITCH if self.shared.watched_by(player) or any(k[0] == player for k in list(self.count.lines)) else 0
            if left >= wait:
                return
            time.sleep(0.03)

    def engine_address(self, path):
        return self.engine_at + path

    @contextmanager
    def engine(self, address):
        """While the engine has a channel, until its connection to the provider is closed."""
        with self.engines_lock:
            self.engines.append(address)
        opened = time.monotonic()
        try:
            yield
        finally:
            closed = time.monotonic()
            with self.engines_lock:
                self.engines.remove(address)
                self.short = {mark: at for mark, at in self.short.items() if closed - at < COAXIAL_KEEPS[1]}
                if coaxial.used(self.cfg) and closed - opened < COAXIAL_KEEPS[0]:
                    self.short[address.partition("?")[2]] = closed

    def engine_channel(self, h, path):
        """The channel of a request of watch(), or None when it is not from this computer."""
        if h.client_address[0] not in ("127.0.0.1", "::1", h.connection.getsockname()[0]):
            return None
        if h.headers.get("XCstream-Player"):
            h.client_address = h.headers["XCstream-Player"], h.client_address[1]
        now = self.first.get(urlsplit(h.path).query)   # the lineup can have changed since
        return quote(now, safe="") if now else path[len("/engine/"):]

    # ---------------------------------------------------------------- movies, episodes and catch-up
    def play(self, h, kind, item, address, stay=None):
        host, port = self.at(h)
        here = frontdoor.pieces_at(h, f"http://{host}:{port}")
        back = lambda there: piece_address(here, kind, item, self.source.hide(there))
        player = h.client_address[0]
        key = self.count.key(player, kind, item)
        if key not in self.count.lines:
            channel = self.numbers.get(key[2]) if kind == "catch-up" else None
            mark = self.streams.get(channel) if channel else None
            self.make_room(player, mark)
            left = self.short.get(mark, -COAXIAL_KEEPS[1]) + COAXIAL_KEEPS[1] - time.monotonic()
            if left > 0:   # else the provider has both for a moment
                time.sleep(left)
        playing = self.playing.get(key) or self.playing.setdefault(key, Playing(player, kind, item))
        playing.item = item   # a skip in catch-up is the same line with another time
        minutes = re.match(r"/timeshift/[^/]+/[^/]+/(\d+)/", urlsplit(h.path).path)
        if minutes:
            playing.lasts(int(minutes[1]) * 60)
        name = Name(self.name(kind, item))
        name.playing = playing
        if stay is None:   # a piece of HLS says nothing about the whole
            sends = h.send_header

            def send_header(k, v):
                playing.header(k, v)
                sends(k, v)
            h.send_header = send_header
        h.wfile = Meter(h.wfile, playing)
        with self.count.using(player, kind, item, name, stay or LINGER, lambda: playing.sent, playing.ahead) as turn:
            threading.Thread(target=self.look_up, args=(kind, item), daemon=True, name="title").start()
            pass_through(h, address, back=back, turn=turn)

    @staticmethod
    def name(kind, item, title=""):
        return f"{kind.capitalize()}: {title or item}"

    def look_up(self, kind, item):
        try:
            title = self.source.title(kind, item)
        except Exception:   # only a name
            title = ""
        for playing in list(self.playing.values()) if title else ():
            if (playing.kind, playing.item) == (kind, item):
                playing.named(title)
        self.count.name(kind, item, self.name(kind, item, title))   # known or not, the row is announced now
        try:
            seconds = self.source.length(kind, item)
        except Exception:
            seconds = 0
        for playing in list(self.playing.values()) if seconds else ():
            if (playing.kind, playing.item) == (kind, item) and playing.seconds != seconds:
                playing.lasts(seconds)
