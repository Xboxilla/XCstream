"""catalog: what there is to play, in what order, and where it is at the provider.

Xtream and M3U in, Xtream and M3U out, in every combination:

    source = open_source(link, file)         an M3U, or a link that has an Xtream login in it
    source = Xtream(server, user, password, file)

    both have
      .channels()         the live channels in the provider's order, with the NAMES of their groups
      .address(path, q)   the provider's address for a request of a player. None when there is none
      .answer(q, ...)     Xtream out: the answer to /player_api.php
      .title(kind, item)  what a movie, an episode or a catch-up show is called
      .guide()            the address of the provider's guide
      .hide(), .show()    take the provider's login out of an address, and put it back
    playlist_out(source, here)     M3U out: the whole playlist
    show_at(guide, channel, at)    what was on, out of an XMLTV guide

ORDER AND NAMES

    Nothing is ever sorted here. Channels, movies and groups come out as the provider has them.
    A group goes out by its name. By its number, players show "321" and sort by it, and the
    provider's order is lost.

NUMBERS OF AN M3U

    An M3U has no channel numbers, and "the third one" is another channel tomorrow. So each entry
    gets the number in its own address, or else one made from the address. See M3U.numbered().

Standard library only."""
import base64, datetime, gzip, html, json, os, re, threading, time, urllib.request, zlib, zoneinfo
from collections import Counter, defaultdict
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

WAIT = 60         # seconds the provider may be silent
AGENT = "VLC/3.0.20 LibVLC/3.0.20"
MEDIA = re.compile(r"^/(?:(live|movie|series)/)?([^/]+)/([^/]+)/(\d+)(\.\w+)?$")
SHIFT = re.compile(r"^/timeshift/([^/]+)/([^/]+)/(\d+)/([^/]+)/(\d+)(\.\w+)?$")
ATTR = re.compile(r'''(?<![\w-])([\w-]+)=(?:"([^"]*)"|'([^']*)')''')   # some lists use single quotes
EPISODE = re.compile(r"^(.*?)[\s._-]*\bS(\d{1,2})[\s._-]*E(\d{1,4})\b[\s._:-]*(.*)$", re.I)
CATCHUP = ("xc", "default", "append", "shift", "flussonic", "flussonic-ts", "flussonic-hls", "fs")
FILM = (".mp4", ".mkv", ".avi", ".mov", ".m4v", ".mpg", ".mpeg", ".wmv", ".flv", ".webm")   # no live channel ends like this
FILLED = re.compile(r"\$?\{(?:(start|utc|end|utcend|timestamp|lutc|now|duration|offset|[YmdHMS])(?::(\d+))?|(start|utc|end|utcend|timestamp|lutc|now):([YmdHMS:_-]+)|\((b|e)\)([^}]*))\}")   # in catchup-source
KEEP = 600        # seconds the names of channels are used for titles before they are read again
SPARE = 500000    # what is remembered of channels that are not in an M3U now, in case it once comes in short
AGAIN = 60        # seconds before a title that was not found is looked for again


class Redirects(urllib.request.HTTPRedirectHandler):
    """A login for one server is not sent on to another."""

    def redirect_request(self, req, *more):
        new = super().redirect_request(req, *more)
        if new and urlsplit(new.full_url)[:2] != urlsplit(req.full_url)[:2]:
            new.remove_header("Authorization")
        return new


OPEN = urllib.request.build_opener(Redirects)


def media(path):
    """MEDIA for an address of a provider, whose server can be in a folder: /iptv/live/USER/PASS/71.ts"""
    return MEDIA.match(re.sub(r"^/.+(?=/(?:live|movie|series)/[^/]+/[^/]+/\d+(?:\.\w+)?$)", "", path))


def fetch(url, agent=None):
    """An open answer. Links and files both work."""
    if "://" not in url:
        return open(os.path.expanduser(url), "rb")
    u, headers = urlsplit(url), {"User-Agent": agent or AGENT}
    if "@" in u.netloc:   # http://user:pass@host
        login, _, host = u.netloc.rpartition("@")
        url, headers["Authorization"] = urlunsplit(u._replace(netloc=host)), "Basic " + base64.b64encode(unquote(login).encode()).decode()
    return OPEN.open(urllib.request.Request(url, headers=headers), timeout=WAIT)


def read(url, agent=None):
    with fetch(url, agent) as r:
        data = r.read()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def whole(x):
    """7 of 7, "7" or "7.0", and 0 of what is no number."""
    try:
        return int(float(x or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def ending(url):
    """"mkv" of an address, or "ts" when what comes after the last dot is none, as in /Mr.%20Bean"""
    m = re.search(r"\.(\w{1,5})$", urlsplit(url).path)
    return m[1] if m else "ts"


def spelled(text):
    """A pattern for every way in which an address can hold this: as it is, or as %XX, letter by letter."""
    return "".join(f"(?:(?i:{''.join(f'%{b:02x}' for b in c.encode())})|{re.escape(c)}{'|[+]' if c == ' ' else ''})" for c in text)


def login_in(link):
    """(server, user, password) of a playlist link that carries an Xtream login (get.php), else None."""
    u = urlsplit(link or "")
    if u.scheme not in ("http", "https") or not re.search(r"/(get|playlist)\.php$", u.path):
        return None
    q = parse_qs(u.query)
    if not q.get("username") or not q.get("password"):
        return None
    return urlunsplit((u.scheme, u.netloc, u.path.rsplit("/", 1)[0], "", "")), q["username"][0], q["password"][0]


def attributes(line):
    return [(k, a or b) for k, a, b in ATTR.findall(line)]


def playlist(text):
    """Every entry of an M3U: {"name", "url", "group", attributes...}."""
    out, item, group = [], None, ""
    for line in text.split("\n"):   # splitlines() also splits at characters that are in some titles
        line = line.strip()
        if line.startswith("#EXTINF"):
            end = max((m.end() for m in ATTR.finditer(line)), default=0)
            _, _, name = line[end:].partition(",")
            item, group = {k.lower(): v for k, v in attributes(line)}, ""
            item["name"] = name.strip() or item.get("tvg-name", "")
        elif line.startswith("#EXTGRP:"):
            group = line[8:].strip()
        elif line and not line.startswith("#") and item is not None:
            item.update(url=line, group=item.get("group-title") or group)
            out.append(item)
            item = None
    return out


# ---------------------------------------------------------------- in
def show_at(guide, channel, at, span=None):
    """The name of what was on `channel` (its tvg-id) at the time `at`, out of an XMLTV guide, or "".
    A guide can be hundreds of MB, so it is read past and not kept. It stops at the show it looks for.
    `span`, a list, is given its begin and end.

    XCstream has the guide in memory already. If that still has the shows of the past days, look
    there instead: the show with start <= at < stop."""
    name, rest = ('channel="' + html.escape(channel, quote=False).replace('"', "&quot;") + '"').encode(), b""
    def when(s):
        t, _, zone = s.strip().partition(" ")
        return datetime.datetime.strptime(f"{t:0<14} {zone or '+0000'}", "%Y%m%d%H%M%S %z")   # seconds are often left out
    with fetch(guide) as r:
        r = gzip.GzipFile(fileobj=r) if r.peek(2)[:2] == b"\x1f\x8b" else r
        while data := r.read(1 << 20):
            data = rest + data
            spot = data.find(name)
            while spot >= 0 and (end := data.find(b"</programme>", spot)) >= 0:
                p = data[data.rfind(b"<", 0, spot):end].decode("utf-8", "replace")
                begin, stop, title = (re.search(x, p, re.S) for x in (r'start="([^"]+)"', r'stop="([^"]+)"', r"<title[^>]*>(.*?)</title>"))
                try:
                    if begin and stop and title and when(begin[1]) <= at < when(stop[1]):
                        if span is not None:
                            span[:] = when(begin[1]), when(stop[1])
                        return html.unescape(title[1]).strip()
                except ValueError:
                    pass   # a time that is not one
                spot = data.find(name, end)
            end = data.rfind(b"</programme>")
            rest = data[end:] if end >= 0 else data[-65536:]   # what is not whole yet
    return ""


class Show(str):
    """The name of a catch-up show, and its parts for a page that has a column for each."""
    show = channel = aired = ""


class Source:
    """What an Xtream login and an M3U have in common."""
    zone = "UTC"        # the time players ask for catch-up in
    own_guide = ""      # set this to the guide file XCstream has on disk, or to the user's own guide

    def __init__(self):
        self.looking, self.one, self.titles, self.known, self.listed = threading.Lock(), threading.Lock(), {}, {}, 0
        self.missed = {}  # tvg-id -> when nothing was found for it
        self.shows = []   # (tvg-id, begin, end, name) of the last ones, because a player that skips stays in its show

    def hide(self, address):
        return address

    show = hide

    def length(self, kind, item):
        return 0

    def title(self, kind, item):
        """"" when it is not known. It can mean asking the provider or reading a guide, so do this
        beside the video, never before it. Each is looked up once, and one at a time.
        For catch-up `item` is "71 2026-12-28:18-30", as what_is() gives it."""
        key = kind, item
        with self.looking:
            title, at = self.titles.get(key, ("", -AGAIN))
            if title:
                return title
            if kind == "episode":
                return self.name_of(kind, item)   # that one is learned from the lists, and costs nothing
            if time.monotonic() - at < AGAIN:
                return ""   # not found just now, or somebody is looking for it already
            if len(self.titles) > 1000:
                self.titles.clear()
            self.titles[key] = "", time.monotonic()
        with self.one:   # one at a time
            title = self.catch_up(item) if kind == "catch-up" else self.name_of(kind, item)
        with self.looking:
            self.titles[key] = title if getattr(title, "show", True) else "", time.monotonic()   # without its show it is looked for again
        return title

    def catch_up(self, item):
        """"The Show, Mon 18:30 (Channel)". The channel comes last, because the column is narrow."""
        number, _, start = item.partition(" ")
        if time.time() - self.listed > KEEP:
            self.known, self.listed = {c["id"]: (c["name"], c["tvg-id"]) for c in reversed(list(self.channels()))}, time.time()   # of a channel that is there twice, the first
        name, tvg_id = self.known.get(number, (number, ""))
        t = re.match(r"(\d{4})-(\d\d)-(\d\d)[:_ T](\d\d)[-:](\d\d)", unquote(start))
        try:
            at = datetime.datetime(*map(int, t.groups()), tzinfo=datetime.timezone.utc if self.zone == "UTC" else zoneinfo.ZoneInfo(self.zone))
        except (AttributeError, ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):   # no time, or a zone that is not known here
            return name
        guide, show = self.own_guide or self.guide(), ""
        missing = tvg_id, at if self.own_guide else None   # looking in a file costs little, asking the provider for its guide does not
        try:
            show = next((s for c, a, b, s in self.shows if c == tvg_id and a <= at < b), "")
            if not show and guide and tvg_id and time.monotonic() - self.missed.get(missing, -KEEP) >= KEEP:
                if len(self.missed) > 1000:
                    self.missed.clear()
                self.missed[missing] = time.monotonic()   # also when the guide does not come
                show = show_at(guide, tvg_id, at, span := [])
                self.shows = [(tvg_id, *span, show)] * bool(show) + self.shows[:19]
                if show:
                    self.missed.pop(missing, None)
        except Exception:
            pass   # no guide now: the channel and the time are something too
        here = at.astimezone()
        title = Show(f"{show}, {here:%a %H:%M} ({name})" if show else f"{name}, {here:%a %H:%M}")
        title.show, title.channel, title.aired = show, name, f"{here:%a %b} {here.day}, {here:%H:%M}"
        return title


def seconds_in(info):
    """The length in what a provider says about a movie or an episode: a number, or a text such as 01:40:00."""
    info = info if isinstance(info, dict) else {}
    m = re.match(r"(\d+):(\d\d):(\d\d)$", str(info.get("duration") or "").strip())
    n = whole(info.get("duration_secs")) or (int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) if m else 0)
    return n if 30 <= n < 86400 else 0


class Xtream(Source):
    """A provider with an Xtream login. It answers for itself."""

    def __init__(self, server, user, word, file=None):
        """`file`: where the names of movies and episodes are kept. A player that has them does not ask for them again after a restart."""
        super().__init__()
        server, self.user, self.word, self.file = server.strip().rstrip("/"), user.strip(), word.strip(), file
        self.server = server if "://" in server else "http://" + server   # people leave that out
        self.made = None   # see patterns()
        self.lock, self.episodes, self.movies, self.zone = threading.Lock(), {}, {}, None   # number -> name
        self.lengths = {}   # "movie 9" or "episode 9" -> seconds
        try:
            with open(file or "") as f:
                d = json.load(f)
            if d["of"] == self.server:
                self.episodes, self.movies = dict(d["names"]), dict(d["movies"])   # the numbers are the provider's own
                self.lengths = dict(d.get("lengths") or {})
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def api(self, query):
        return self.server + "/player_api.php?" + urlencode({**query, "username": self.user, "password": self.word})

    def ask(self, action=None, agent=None):
        data = json.loads(read(self.api({"action": action} if action else {}), agent).decode("utf-8-sig", "replace"), strict=False)
        if action and isinstance(data, dict) and "user_info" not in data:   # some send {"0": ..., "1": ...}
            data = list(data.values())
        if not isinstance(data, list if action else dict):
            raise ValueError("the source refused")
        rows = [d for d in data if isinstance(d, dict)] if action else data
        if data and not rows:
            raise ValueError("the source sent no list")   # an error, say: not the same as no channels
        return rows

    def channels(self):
        try:
            groups = {str(c.get("category_id")): c.get("category_name") or "" for c in self.ask("get_live_categories")}
        except ValueError:
            groups = {}   # channels without groups are better than none
        for c in self.ask("get_live_streams"):
            if not c.get("stream_id"):
                continue
            yield {"id": str(c["stream_id"]), "name": c.get("name") or "", "group": groups.get(str(c.get("category_id")), ""),
                   "tvg-id": c.get("epg_channel_id") or "", "tvg-logo": c.get("stream_icon") or "", "tvg-chno": c.get("num") or "",
                   "days": whole(c.get("tv_archive_duration")) if str(c.get("tv_archive") or 0) == "1" else 0}

    def guide(self):
        return self.server + "/xmltv.php?" + urlencode({"username": self.user, "password": self.word})

    def address(self, path, query=""):
        """The same path at the provider, with the provider's login in place of the player's."""
        me = quote(self.user, safe=""), quote(self.word, safe="")
        if path.startswith("/streaming/"):
            q = {k: v[0] for k, v in parse_qs(query).items()}
            return f"{self.server}{path}?{urlencode({**q, 'username': self.user, 'password': self.word})}"
        parts = path.split("/")
        at = 2 if parts[1] in ("live", "movie", "series", "timeshift") else 1
        parts[at:at + 2] = me
        return self.server + "/".join(parts) + ("?" + query if query else "")

    def patterns(self):
        """Made once, because large lists are looked through with them."""
        if self.made is None:
            user, word = spelled(self.user), spelled(self.word)
            self.made = (re.compile(f"(?<=[/=]){user}([:/]){word}(?=[/?.@&]|$)"), re.compile(f"([?&][^=&]*=){user}(?=&|$)"),
                         re.compile(f"([?&][^=&]*=){word}(?=&|$)"), re.compile(f"-(?:login|user|word)-|{word}"), f"-pass{os.urandom(4).hex()}-")
        return self.made

    def hide(self, address):
        """Wherever it leads: a provider can send a player on to another server with the login in the address."""
        both, user, word, anywhere, mark = self.patterns()
        address = word.sub(r"\1-word-", user.sub(r"\1-user-", both.sub(r"-login-\1-login-", address)))
        # Some have it in one piece with other things, as in /hls/USER_PASS/. A short one is in too many other words.
        return anywhere.sub(lambda m: m[0] if m[0].startswith("-") and m[0] in ("-login-", "-user-", "-word-") else mark, address) if len(self.word) > 4 else address

    def show(self, address):
        user, word = quote(self.user, safe=""), quote(self.word, safe="")
        address = address.replace("-login-/-login-", f"{user}/{word}").replace("-login-:-login-", f"{user}:{word}")
        return address.replace("=-user-", f"={user}").replace("=-word-", f"={word}").replace(self.patterns()[-1], word)

    def answer(self, q, host, port, agent=None, tuners=None):
        """`q` is what the player asked. Nearly everything is the provider's answer as it is."""
        q = dict(q)
        user, word, action = q.pop("username", ""), q.pop("password", ""), q.get("action")
        data = read(self.api(q), agent)
        if not action or b'"user_info"' in data or b'"server_info"' in data:   # signing in, which some also answer to what they do not know. The provider's time zone has to stay: players ask for catch-up in it
            d = json.loads(data)
            if not isinstance(d, dict):
                raise ValueError("no answer to signing in")
            for k in ("user_info", "server_info"):
                d[k] = d.get(k) if isinstance(d.get(k), dict) else {}
            d["user_info"].update(username=user, password=word, allowed_output_formats=["ts"])
            d["server_info"].update(url=host, port=str(port), server_protocol="http", https_port="", rtmp_port="")
            return json.dumps(d).encode()
        if action == "get_series_info":   # an episode is asked for by its number only, so this is the time to learn its name
            try:
                self.remember(json.loads(data))
            except Exception:
                pass   # only names
        if action == "get_vod_streams":   # the names of the movies, so that nothing has to be asked while one plays
            try:
                self.movies.update({str(m["stream_id"]): str(m["name"]) for m in json.loads(data) if m.get("name")})
                self.keep()
            except Exception:
                pass
        if data.lstrip(b"\xef\xbb\xbf \r\n\t")[:1] not in (b"[", b"{"):
            raise ValueError("no list")   # a page about an error, which can have the login in it
        # Without addresses that lead a player around XCstream, with the provider's login in them.
        data = re.sub(rb'"direct_source"\s*:\s*"(?:[^"\\]|\\.)+"', b'"direct_source":""', data)
        forms = [x.encode() for x in {self.word, quote(self.word, safe=""), json.dumps(self.word)[1:-1], json.dumps(self.word)[1:-1].replace("/", "\\/")}]
        if not any(x in data for x in forms):
            return data
        return re.sub(rb'"((?:[^"\\]|\\.)*)"(\s*:)?', lambda m: self.without_login(m, forms), data)

    def without_login(self, m, forms):
        """A text of the lists, or nothing in its place when it is an address with the login in it."""
        if m[2] or not any(x in m[1] for x in forms) or not any(x in m[1] for x in (b"://", b":\\/\\/", b"=", b"@")):
            return m[0]   # the name of a field, or words: a password can be one
        text = m[1].decode("utf-8", "replace").replace("\\/", "/")
        try:
            text = json.loads(f'"{text}"')
        except ValueError:
            pass
        return b'""' if self.hide(text) != text or f"{self.user}/{self.word}" in text or f"{self.user}:{self.word}" in text else m[0]

    def remember(self, d):
        show, seasons = (d.get("info") or {}).get("name") or "", d.get("episodes") or {}
        for e in (e for s in (seasons.values() if isinstance(seasons, dict) else seasons) for e in (s if isinstance(s, list) else [s])):
            if not isinstance(e, dict) or not e.get("id"):
                continue
            title, number = str(e.get("title") or "").strip(), f"S{whole(e.get('season')):02}E{whole(e.get('episode_num')):02}"
            # Many providers write "Show - S01E02 - Title" there, others only the title.
            self.episodes[str(e["id"])] = title if number in title else " - ".join(x for x in (show, number, title) if x)
            self.lengths[f"episode {e['id']}"] = seconds_in(e.get("info"))
        self.keep()

    def keep(self):
        if self.file:
            try:
                with self.lock:
                    with open(self.file + ".new", "w") as f:
                        json.dump({"of": self.server, "names": dict(self.episodes), "movies": dict(self.movies),
                                   "lengths": {k: n for k, n in dict(self.lengths).items() if n}}, f)
                    os.replace(self.file + ".new", self.file)
            except OSError:
                pass   # they are only names

    def name_of(self, kind, item):
        if kind == "movie" and item in self.movies:
            return self.movies[item]
        if kind == "movie":   # the player has its list from before: one short request
            d = self.about(item)
            return (d.get("movie_data") or {}).get("name") or (d.get("info") or {}).get("name") or ""
        return self.episodes.get(item, "")

    def about(self, movie):
        d = json.loads(read(self.api({"action": "get_vod_info", "vod_id": movie})))
        self.lengths[f"movie {movie}"] = seconds_in(d.get("info"))
        return d

    def length(self, kind, item):
        """In seconds, 0 when it is not known. A movie is asked for once. Call it after title()."""
        key = f"{kind} {item}"
        with self.looking:
            ask = kind == "movie" and key not in self.lengths
            if ask:
                self.lengths[key] = 0   # not again for each part that a player asks for
        if ask:
            self.about(item)
        return self.lengths.get(key, 0)

    def catch_up(self, item):
        if not self.zone:   # players ask in the provider's own time
            self.zone = (self.ask().get("server_info") or {}).get("timezone") or "UTC"
        return super().catch_up(item)


class M3U(Source):
    """A source that is only a playlist. Its lists are built from what the playlist says.
    Call load() to read it, and again whenever it should be read again. The numbers stay."""

    def __init__(self, link, file=None):
        """`file`: where the numbers are kept, so that they are the same after a restart whatever happens to the list."""
        super().__init__()
        self.path, self.file, self.head = link, file, ""
        self.reading, self.now = threading.Lock(), ({}, {})   # (number -> entry, the lists), always changed together
        self.made = []     # what hide() looks for, for each of the logins
        self.logins = []   # (user, password) in the addresses. Only added to, because the place of each is its name outside
        self.ids, self.taken = {}, set()   # what is known of an entry -> its number
        try:
            with open(file or "") as f:
                self.ids = {tuple(k): n for k, n in json.load(f) if type(n) is int and n > 0}
            self.taken = set(self.ids.values())
        except (OSError, ValueError, TypeError):
            pass

    items = property(lambda self: self.now[0])
    lists = property(lambda self: self.now[1])

    def hide(self, address):
        while len(self.made) < len(self.logins):   # made once, because large lists are looked through with them
            i, (user, word) = len(self.made), self.logins[len(self.made)]
            u, w = spelled(unquote(user)), spelled(unquote(word))
            self.made.append((unquote(word), [(re.compile(f"(?<=//){u}:{w}(?=@)"), f"-auth{i}-"), (re.compile(f"(?<=/){u}/{w}(?=/)"), f"-login{i}-"),
                                              (re.compile(f"(?<==){u}(?=&|$)"), f"-user{i}-"), (re.compile(f"(?<==){w}(?=&|$)"), f"-word{i}-")]))
        plain = unquote(address)
        both = plain, plain.replace("+", " ")
        for word, patterns in self.made:
            if word in both[0] or word in both[1]:
                for pattern, name in patterns:
                    address = pattern.sub(name, address)
        return address

    def show(self, address):
        for i, (user, word) in enumerate(self.logins):
            address = address.replace(f"//-auth{i}-@", f"//{user}:{word}@").replace(f"-login{i}-", f"{user}/{word}").replace(f"=-user{i}-", f"={user}").replace(f"=-word{i}-", f"={word}")
        return address

    def load(self):
        with self.reading:
            self.load_now()

    def load_now(self):
        data = read(self.path)
        text = data.decode("utf-8", "replace")
        if "\ufffd" in text and not re.search("[^\0-\x7f\ufeff\ufffd]", text):   # not one letter with an accent came out right
            text = data.decode("cp1252", "replace")
        entries = [e for e in playlist(text) if self.is_address(e["url"])]
        if not entries:
            raise ValueError("not a playlist")   # an error page, say; the lists from before stay
        self.head = text.lstrip("\ufeff").split("\n", 1)[0]
        items, groups, shows = {}, {"live": {}, "movie": {}, "series": {}}, {}
        live, movies, episodes = [], [], defaultdict(lambda: defaultdict(list))
        every = {k.lower(): v for k, v in attributes(self.head) if k.lower().startswith("catchup")}   # for all channels
        for e in entries:
            path = urlsplit(e["url"]).path
            e["kind"] = next((k for k in ("movie", "series") if f"/{k}/" in path), "movie" if path.lower().endswith(FILM) else "live")
            if e["kind"] == "series" and not EPISODE.match(e["name"][:300]):
                e["kind"] = "movie"
        for e in entries:
            u, m = urlsplit(e["url"]), media(urlsplit(e["url"]).path)
            for login in ([(m[2], m[3])] if m else []) + ([(u.username, u.password)] if u.username and u.password else []):
                if login not in self.logins and len(self.logins) < 50:
                    self.logins.append(login)
        for e in entries:   # pictures and the like go to players as they are
            for k in [k for k, v in e.items() if k not in ("url", "name", "group", "catchup-source") and "://" in str(v) and self.hide(v) != v]:
                e[k] = ""
        before = dict(self.ids)
        for e, n in self.numbered(entries):
            e = {**every, **e}
            kind, ep = e["kind"], EPISODE.match(e["name"][:300])
            items[n] = e
            group = e["group"] or "Other"
            cat = groups[kind].setdefault(group, str(self.number((kind, group))))
            base = {"name": e["name"], "added": "", "category_id": cat, "category_ids": [int(cat)], "custom_sid": "", "direct_source": ""}
            ext = ending(e["url"])
            if kind == "live":
                days = self.days(e)
                live.append({**base, "num": whole(e.get("tvg-chno")) or len(live) + 1, "stream_type": "live", "stream_id": n, "stream_icon": e.get("tvg-logo", ""),
                             "epg_channel_id": e.get("tvg-id") or None, "tv_archive": int(days > 0), "tv_archive_duration": days})
            elif kind == "movie":
                movies.append({**base, "num": len(movies) + 1, "stream_type": "movie", "stream_id": n, "stream_icon": e.get("tvg-logo", ""),
                               "rating": "", "rating_5based": 0, "container_extension": ext})
            else:
                title = ep[1].strip() or e["name"]
                key = "show", title.casefold(), group
                sid = shows.setdefault(key, {**base, "name": title, "num": len(shows) + 1, "series_id": self.number(key),
                                             "cover": e.get("tvg-logo", ""), "plot": "", "last_modified": ""})["series_id"]
                episodes[sid][str(int(ep[2]))].append({"id": str(n), "episode_num": int(ep[3]), "title": e["name"], "container_extension": ext,
                                                       "season": int(ep[2]), "info": {}, "added": "", "custom_sid": "", "direct_source": ""})
        cats = {k: [{"category_id": i, "category_name": name, "parent_id": 0} for name, i in g.items()] for k, g in groups.items()}
        self.now = items, {"get_live_categories": cats["live"], "get_live_streams": live, "get_vod_categories": cats["movie"], "get_vod_streams": movies,
                      "get_series_categories": cats["series"], "get_series": list(shows.values()), "episodes": episodes}
        if self.ids != before:
            self.save()

    @staticmethod
    def is_address(url):
        try:
            return urlsplit(url).port != 0
        except ValueError:
            return False   # one bad line is no reason to lose the rest

    def numbered(self, entries):
        """[(entry, its number)]. The worst that can happen is that a number leads to another channel, so an
        entry only gets the number of one that is surely the same. It is known by

            1. its server, path and name
            2. its server and all of its path, if no other has these: it has another name now
            3. its path and name: the provider has another server now
            4. its server and name, if there was and is only one with that name: its path holds a key that changes

        With the name the login in the path does not count, so another one changes nothing. The query is left out, because
        it can hold a key that changes, and what has one is never known without its name. Channels come
        first, so that a new movie never takes the number of one."""
        known, used, out, moved = [], set(), {}, set()
        places = [(urlsplit(e["url"]).netloc, self.place(e)) for e in entries]
        full = [(server, urlsplit(e["url"]).path) for e, (server, _) in zip(entries, places)]
        both, names = Counter(full), Counter((server, e["name"]) for e, (server, _) in zip(entries, places))
        for e, (server, path), exact in zip(entries, places, full):
            alone = both[exact] == 1 and not urlsplit(e["url"]).query
            known.append((("item", server, path, e["name"]), ("place", *exact) if alone else None, ("item", path, e["name"]),
                          ("name", server, e["name"]) if names[server, e["name"]] == 1 else None))
        order = sorted(range(len(entries)), key=lambda i: entries[i]["kind"] != "live")
        called, here = {n: k[-1] for k, n in self.ids.items() if k[0] == "item" and len(k) == 4}, {e["name"] for e in entries}
        for step in range(5):   # the surest way first, for all of them. The last is for what is new
            for i in order:
                if i in out:
                    continue
                if step < 4:
                    n = self.ids.get(known[i][step])
                    if not n or n in used:
                        continue
                    if step == 1 and (called.get(n) in here or known[i][3] in self.ids):   # no new name: another one moved to this place
                        continue
                    if step == 3 and called.get(n) != entries[i]["name"]:   # that was its name once, and is not any more
                        continue
                else:
                    own, again = re.search(r"/(\d{1,9})(?:\.\w+)?$", places[i][1]), 0
                    while (n := self.number(known[i][2] + ((str(again),) if again else ()), own)) in used:
                        again += 1   # the same path and name twice
                if step == 3:
                    moved.add(n)
                used.add(n)
                out[i] = n
        for k in [k for k, n in self.ids.items() if n in moved and k[0] in ("item", "place")]:
            del self.ids[k]   # it is another channel's now, or may once be
        for i, n in out.items():   # the newest at the end
            for k in known[i]:
                if k and (k[0] == "name" or self.ids.get(k) == n or self.ids.get(k) not in used):
                    self.ids.pop(k, None)
                    self.ids[k] = n
        for k in list(self.ids)[:max(0, len(self.ids) - 12 * len(entries) - SPARE)]:
            del self.ids[k]   # not seen for a long time
        self.taken = set(self.ids.values())
        return [(e, out[i]) for i, e in enumerate(entries)]

    def save(self):
        if self.file:
            try:
                with open(self.file + ".new", "w") as f:
                    json.dump([[list(k), n] for k, n in self.ids.items()], f)
                os.replace(self.file + ".new", self.file)
            except OSError:
                pass

    @staticmethod
    def place(e):
        """The path without the login in it."""
        path = urlsplit(e["url"]).path
        m = media(path)
        return f"/{m[1] or 'live'}/{m[4]}{m[5] or ''}" if m else path

    def number(self, key, own=None):
        """A number for a channel, show or group: always the same one, and never one that something
        else has. That of a channel is the one in its address, if it is free."""
        if key not in self.ids:
            n = int(own[1]) if own else 0
            if not n or n in self.taken:
                n = zlib.crc32(repr(key).encode()) & 0x7FFFFFFF or 1
            while n in self.taken:
                n += 1
            self.taken.add(n)
            self.ids[key] = n
        self.ids[key] = self.ids.pop(key)   # seen just now
        return self.ids[key]

    @staticmethod
    def days(e):
        kind = (e.get("catchup") or e.get("catchup-type") or ("shift" if e.get("timeshift") else "")).lower()
        if kind not in CATCHUP or kind == "xc" and not media(urlsplit(e["url"]).path) or kind in ("default", "append") and not e.get("catchup-source"):
            return 0
        if kind in ("default", "append") and re.search(r"\$?\{", FILLED.sub("", e["catchup-source"])):
            return 0   # something that is not known here: better none than another show
        n = re.match(r"\d+", e.get("catchup-days") or e.get("tvg-rec") or e.get("timeshift") or "")
        return int(n[0]) if n else 7

    def answer(self, q, host, port, agent=None, tuners=None):
        """`tuners`: how many there are, for the number of connections a player is told."""
        d = self.sign_in(q, host, port, tuners) if not q.get("action") else self.list(q)
        return json.dumps(d, separators=(",", ":")).encode()

    def sign_in(self, q, host, port, tuners):
        now = datetime.datetime.now(datetime.timezone.utc)
        return {"user_info": {"username": q.get("username", ""), "password": q.get("password", ""), "message": "", "auth": 1, "status": "Active", "exp_date": None, "is_trial": "0",
                              "active_cons": "0", "created_at": "0", "max_connections": str(tuners or 1), "allowed_output_formats": ["ts"]},
                "server_info": {"url": host, "port": str(port), "server_protocol": "http", "https_port": "", "rtmp_port": "", "timezone": "UTC",
                                "timestamp_now": int(now.timestamp()), "time_now": f"{now:%Y-%m-%d %H:%M:%S}"}}

    def name_of(self, kind, item):
        return self.items[int(item)]["name"] if item.isdigit() and int(item) in self.items else ""

    def list(self, q):
        action = q["action"]
        if action == "get_series_info":
            sid = int(q.get("series_id") or 0)
            show = next((s for s in self.lists["get_series"] if s["series_id"] == sid), None)
            eps = self.lists["episodes"].get(sid, {})
            return {"info": show or {}, "seasons": [{"season_number": int(s), "name": f"Season {s}", "episode_count": len(v)} for s, v in eps.items()], "episodes": eps}
        if action == "get_vod_info":
            m = next((m for m in self.lists["get_vod_streams"] if str(m["stream_id"]) == q.get("vod_id")), None)
            return {"info": {"name": m["name"], "movie_image": m["stream_icon"]} if m else {}, "movie_data": m or {}}
        if action in ("get_short_epg", "get_simple_data_table"):
            return {"epg_listings": []}
        rows = self.lists.get(action, []) if action.startswith("get_") else []
        cat = q.get("category_id")
        return rows if not cat or action.endswith("categories") else [r for r in rows if r["category_id"] == cat]

    def channels(self):
        items, lists = self.now
        names = {c["category_id"]: c["category_name"] for c in lists["get_live_categories"]}
        for c in lists["get_live_streams"]:
            e = items[c["stream_id"]]
            yield {"id": str(c["stream_id"]), "name": c["name"], "group": names[c["category_id"]] if e["group"] else "", "tvg-id": e.get("tvg-id", ""),
                   "tvg-logo": c["stream_icon"], "tvg-chno": e.get("tvg-chno", ""), "days": c["tv_archive_duration"]}

    def address(self, path, query=""):
        m = SHIFT.match(path)
        if m:
            return self.shifted(self.items.get(int(m[5])), int(m[3]), m[4])
        if path.startswith("/streaming/"):
            q = {k: v[0] for k, v in parse_qs(query).items()}
            return self.shifted(self.items.get(whole(q.get("stream"))), whole(q.get("duration")) or 60, q.get("start", ""))
        m = MEDIA.match(path)
        e = self.items.get(int(m[4])) if m else None
        return e and e["url"]

    def shifted(self, e, minutes, start):
        """The playlist's own way to an earlier program. Some say how long ago it was, so it is another address
        each time: see fixed() in passthrough.py."""
        t = re.match(r"(\d{4})-(\d\d)-(\d\d)[:_ T](\d\d)[-:](\d\d)(?:[-:](\d\d))?$", unquote(start))
        if not e or not t or not self.days(e):
            return None
        at = datetime.datetime(*(int(x or 0) for x in t.groups()), tzinfo=datetime.timezone.utc)
        begin, now = int(at.timestamp()), int(time.time())
        kind, url = (e.get("catchup") or e.get("catchup-type") or "shift").lower(), e["url"]
        if kind == "xc":
            u = urlsplit(url)
            m = media(u.path)
            return urlunsplit((u.scheme, u.netloc, u.path[:len(u.path) - len(m[0])] + f"/timeshift/{m[2]}/{m[3]}/{minutes}/{at:%Y-%m-%d:%H-%M}/{m[4]}{m[5] or '.ts'}", u.query, ""))
        if kind == "shift":
            return f"{url}{'&' if '?' in url else '?'}utc={begin}&lutc={now}"
        if kind.startswith(("flussonic", "fs")):   # .../channel/mpegts or .../channel/index.m3u8
            there = re.sub(r"/([^/?]*?)(?:-?index)?(mpegts|\.m3u8)(\?.*)?$", lambda m: f"/timeshift_abs-{begin}.ts{m[3] or ''}" if m[2] == "mpegts" else
                          f"/{m[1] + '-' if m[1] not in ('', 'index') else ''}timeshift_rel-{now - begin}.m3u8{m[3] or ''}", url)
            return there if there != url else None   # an address that is not like that: not live instead
        values = {"start": begin, "utc": begin, "end": begin + minutes * 60, "utcend": begin + minutes * 60, "timestamp": now, "lutc": now, "now": now,
                  "duration": minutes * 60, "offset": now - begin, "Y": f"{at:%Y}", "m": f"{at:%m}", "d": f"{at:%d}", "H": f"{at:%H}", "M": f"{at:%M}", "S": f"{at:%S}"}
        utc = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc)

        def fill(m):
            if m[1]:
                return str(values[m[1]] // int(m[2]) if m[2] and int(m[2]) and isinstance(values[m[1]], int) else values[m[1]])
            if m[3]:   # {utc:YmdHMS}
                return "".join(f"{utc(values[m[3]]):%{c}}" if c in "YmdHMS" else c for c in m[4])
            t, text = utc(values["start" if m[5] == "b" else "end"]), re.sub(r"(?i):utc$", "", m[6])   # ${(b)yyyyMMddHHmmss}
            for a, b in (("yyyy", "%Y"), ("MM", "%m"), ("dd", "%d"), ("HH", "%H"), ("mm", "%M"), ("ss", "%S")):
                text = text.replace(a, f"{t:{b}}")
            return text
        filled = FILLED.sub(fill, e["catchup-source"])
        return url + filled if kind == "append" else urljoin(url, filled)

    def guide(self):
        a = {k.lower(): v for k, v in attributes(self.head)}
        return (a.get("url-tvg") or a.get("x-tvg-url") or "").split(",")[0]


def open_source(link, file=None):
    """The source behind a playlist link or file. With an Xtream login in the link it is used as one:
    that gives movies, series and catch-up that the playlist itself often leaves out."""
    login = login_in(link)
    source = Xtream(*login, file) if login else M3U(link, file)
    if not login:
        source.load()
    return source


# ---------------------------------------------------------------- out
def clean(text):
    return re.sub(r'[\r\n"\x0b\x0c\x1c-\x1e\x85\u2028\u2029]+', " ", str(text))


def playlist_out(source, here, guide=""):
    """M3U out. `here` is "http://host:port" of XCstream. The channels as the provider has them, with
    catch-up, and the movies and series of an M3U. Those of an Xtream login are for players that sign in."""
    out, seen = [f'#EXTM3U url-tvg="{guide or here + "/xmltv.php"}"'], set()

    def add(name, path, **tags):
        out.append("#EXTINF:-1" + "".join(f' {k.replace("_", "-")}="{clean(v)}"' for k, v in tags.items() if v not in ("", None)) + "," + clean(name))
        out.append(here + path)
    for c in source.channels():
        if c["id"] not in seen:   # some providers list a channel twice
            seen.add(c["id"])
            more = {"catchup": "xc", "catchup_days": c["days"]} if c["days"] else {}
            add(c["name"], f"/live/xcstream/xcstream/{c['id']}.ts", tvg_id=c["tvg-id"], tvg_logo=c["tvg-logo"], tvg_chno=c["tvg-chno"], group_title=c["group"], **more)
    for n, e in source.items.items() if isinstance(source, M3U) else ():
        if e["kind"] != "live":
            add(e["name"], f"/{e['kind']}/xcstream/xcstream/{n}.{ending(e['url'])}", tvg_id=e.get("tvg-id"), tvg_logo=e.get("tvg-logo"), group_title=e["group"])
    return "\n".join(out) + "\n"
