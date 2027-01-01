"""catchup_clock: one clock from the start to the end of a catch-up recording in MPEG-TS.

Some providers join a recording from pieces, and the clock in it starts again in the middle. A player
takes the last time minus the first for the length, and shows 14 hours for half an hour. Here
the times (PCR, OPCR, PTS, DTS) after such a jump are moved, so that the clock goes on.
They are changed in place: every byte stays where it is, and the provider is asked nothing more.

    steady(path, r, first)   the answer `r` of the provider, to be read the same way, and what was read of it

A player reads a recording in parts, so what one part shows is kept for the others, for each title:
the time at its start and the jumps. A part behind a jump that nobody has read over
yet (players look at the end first) gets the time that fits its place in the file.
A recording whose clock is right goes through as it is, and so does everything that is not understood.

Times are in ticks of 90 kHz and start again after 26.5 hours (33 bits). Players know that: it is no jump.

Standard library only."""
import re, threading, time
from collections import OrderedDict, deque
from urllib.parse import parse_qs, urlsplit

SECOND, WRAP = 90000, 1 << 33
BACK, AHEAD = SECOND, 10 * SECOND   # a clock that goes back or ahead by more than this has jumped
FIT = SECOND              # so much may the distance of a stream to the clock change before a jump is suspected
LEAD = SECOND // 2        # pictures and sound are about so far ahead of the clock
HOLD = 1 << 20            # bytes that wait at most for the next time of the clock
LOST = 1 << 20            # bytes without packets: it is no MPEG-TS
MOST = 200                # jumps. With more of them the clock means nothing
TITLES, FORGET = 64, 7200   # so many are known, for so many seconds after the last part: a player may pause
PATH = re.compile(r"^/timeshift/[^/]+/[^/]+/((\d+)/[^/]+/\d+(?:\.\w*)?)(?:\?|$)")
# What a packet has: 1 a clock, 2 the start of a PES. By its bytes 1, 3 and 5. Damaged and scrambled ones have nothing.
HEAD = bytes(0 if b & 0x80 else 3 if b & 0x40 else 1 for b in range(256))
FLAGS = bytes(0 if b & 0xC0 else (b >> 5 & 1) | (b >> 3 & 2) for b in range(256))
FIELD = bytes(3 if b & 0x10 else 2 for b in range(256))
MARKED = re.compile(rb"[\1-\3]")
titles, lock = OrderedDict(), threading.Lock()


def asked(path):
    """(what names the recording, minutes) of an address of catch-up in one of its two forms, else None."""
    if m := PATH.match(path):
        return m[1], int(m[2])
    u = urlsplit(path)
    if u.path == "/streaming/timeshift.php":
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if q.get("duration", "").isdecimal() and q.get("stream") and q.get("start"):
            return f"{q['duration']}/{q['start']}/{q['stream']}.ts", int(q["duration"])
    return None


def steady(path, r, first=b""):
    try:
        m, h = asked(path), r.headers
        part = re.match(r"bytes (\d+)-\d+/(\d+)$", h.get("Content-Range") or "")
        at, size = (int(part[1]), int(part[2])) if part and r.status == 206 else (0, int(h.get("Content-Length") or 0) if r.status == 200 else 0)
        if m and size and (h.get("Content-Encoding") or "identity").lower() == "identity" and (title := of(*m, size)):
            return Steady(r, title, at, first), b""
    except (AttributeError, ValueError):
        pass
    return r, first


def of(key, minutes, size):
    now = time.monotonic()
    with lock:
        for k in [k for k, t in titles.items() if now - t.used > FORGET]:
            del titles[k]
        t = titles.pop(key, None)
        if not t or size < t.size:   # one that grows is still being recorded
            t = Title(minutes * 60 * SECOND)
        titles[key], t.size, t.used = t, size, now
        while len(titles) > TITLES:
            titles.popitem(last=False)
    return None if t.broken else t


def apart(a, b):
    """a - b, the short way around."""
    return (a - b + WRAP // 2) % WRAP - WRAP // 2


class Title:
    """What is known of one recording."""

    def __init__(self, length):
        self.length, self.size, self.used, self.broken, self.lock = length, 0, 0, False, threading.Lock()
        self.forget()

    def forget(self):
        self.start = None      # the time at the start
        self.jumps = {}        # {place in the file: what is to be added from there on}
        self.rough = set()     # those of them that fell between two parts, where the time in between is not known exactly
        self.guesses = []      # (place, its time with the known jumps, what was added to that)
        self.ends = OrderedDict()   # {reader: (place, time)} how far each part was read
        self.far = None        # (place, time since the start) as far as it was read from the start

    def known(self, at):
        return sum(d for o, d in self.jumps.items() if o <= at)

    def jump(self, at, shift, rough=False):
        """A jump was read over. What was guessed behind it is not needed any more."""
        with self.lock:
            if at not in self.jumps or at in self.rough and not rough:
                if len(self.jumps) >= MOST:
                    self.broken = True
                    raise ValueError("no clock")
                self.jumps[at] = shift
                (self.rough.add if rough else self.rough.discard)(at)
                self.guesses = [g for g in self.guesses if g[0] < at]
            return self.jumps[at]

    def begin(self, at, value, whole):
        """What to add for a part whose first time is `value`, at the place `at`."""
        if whole:
            with self.lock:
                if self.start not in (None, value):
                    self.forget()   # another recording under the same address
                self.start = value
            return self.known(at)
        rate = self.length / self.size
        before = max((e for e in list(self.ends.values()) if at - HOLD < e[0] < at), default=None)
        if before and rate and self.known(at) == self.known(before[0]):   # the part before ended just here
            went = (at - before[0]) * rate
            if not -BACK < apart(value, before[1]) <= AHEAD + 2 * went:
                self.jump(at, apart(before[1] + int(went), value), rough=True)
        with self.lock:
            shift = self.known(at)
            here = value + shift
            if self.start is None or not rate or self.possible(at, here):
                return shift
            for place, there, more in self.guesses:   # the same for all that lies behind the same jump
                went = (at - place) * rate
                if abs(apart(here, there) - went) <= AHEAD + abs(went):
                    return shift + more
            more = apart(self.start + int(at * rate), here)
            self.guesses = [*self.guesses[-15:], (at, here, more)]
            return shift + more

    def possible(self, at, value):
        since = (value - self.start) % WRAP
        if since <= self.length * 1.5 + 120 * SECOND:
            return True
        # Providers add to what was asked for. With the bit rate of real video the file only is that long.
        if since <= self.length * 4 and at * 8 * SECOND >= 500_000 * since:
            return True
        # Longer than was asked for. The part that was read from the start tells if the file is as large as that.
        likely = at / self.far[0] * self.far[1] if self.far and self.far[1] > 2 * SECOND else 0
        return since < WRAP // 2 and likely / 1.5 < since < likely * 1.5


class Steady:
    """An answer of the provider with a steady clock."""

    def __init__(self, r, title, at, first):
        self.r, self.title, self.first = r, title, first
        self.raw, self.at = b"", at      # what was not given on yet, and its place in the file
        self.done = self.lost = at       # as far as it was searched. And where the packets were lost
        self.whole, self.grid, self.plain, self.error = at == 0, False, False, None
        self.clock, self.pid, self.old, self.step, self.shift = None, None, set(), 0, 0   # of the last PCR
        self.turns = []                  # (place, shift before, shift after) of the jumps near here
        self.found = deque()             # times that are not decided yet: (place, pid, time, [(places, time)], shift)
        self.now, self.add = None, 0     # the time the player sees at the first of them, and what was added
        self.leads, self.edits = {}, []  # {pid: how far it is ahead of the clock}, (place, byte)

    def __getattr__(self, name):
        return getattr(self.__dict__["r"], name)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.r.close()

    def read1(self, n=-1):
        while not self.plain:
            try:
                data, self.first = self.first or self.r.read1(n), b""
            except Exception as e:   # first what came before it
                self.error, data = e, b""
            self.raw += data
            try:
                out = self.work(not data)
            except Exception:   # whatever it is, the show goes on
                out, self.plain = self.raw, True
            if self.plain or not data:
                self.raw, self.plain = b"", True
            if out:
                return out
        if self.error:
            raise self.error
        return self.r.read1(n)

    def work(self, last):
        """What can be given on now. `last`: no more comes."""
        end = self.at + len(self.raw)
        while self.grid or self.sync(last):
            n = (end - self.done) // 188
            heads = self.raw[self.done - self.at:self.done - self.at + n * 188:188]
            good = n if heads == b"G" * n else len(heads) - len(heads.lstrip(b"G"))
            if not self.search(good, last) or good == n:
                break
            self.grid, self.lost = False, self.done
        if not self.grid and self.done - self.lost > LOST:
            raise ValueError("no MPEG-TS")
        self.decide(end, last)
        cut = end if last else self.found[0][0] if self.found else self.done
        out, self.raw = self.raw[:cut - self.at], self.raw[cut - self.at:]
        if self.edits:
            out, later = bytearray(out), []
            for e in self.edits:
                if e[0] < cut:
                    out[e[0] - self.at] = e[1]
                else:
                    later.append(e)
            out, self.edits = bytes(out), later
        self.at = cut
        if self.clock is not None:
            t = self.title
            with t.lock:
                t.used = time.monotonic()
                t.ends[id(self)] = self.place, self.clock
                while len(t.ends) > 32:
                    t.ends.popitem(last=False)
                if self.whole and t.start is not None:
                    t.far = self.place, (self.clock + self.shift - t.start) % WRAP
        return out

    def sync(self, last):
        """Where packets begin: a part can start in the middle of one, and a recording can have a broken one."""
        i = self.done - self.at
        while (i := self.raw.find(b"G", i)) >= 0:
            heads = self.raw[i:i + 753:188]
            if len(heads) < 5 and not last:
                break
            if len(heads) > 2 and heads == b"G" * len(heads):
                self.grid = True
                break
            i += 1
        self.done = self.at + (len(self.raw) if i < 0 else i)
        return self.grid

    def search(self, n, last):
        """The times in the next `n` packets. False when one needs more than is there."""
        raw, at, base = self.raw, self.at, self.done - self.at
        to = base + n * 188
        bits = [int.from_bytes(raw[base + i:to:188].translate(t), "big") for i, t in ((1, HEAD), (3, FLAGS), (5, FIELD))]
        for m in MARKED.finditer((bits[0] & bits[1] & bits[2]).to_bytes(n, "big")):
            p, has = base + m.start() * 188, m[0][0]
            pid, pes = (raw[p + 1] & 31) << 8 | raw[p + 2], None
            if has & 2:
                q = p + 4 + (raw[p + 4] + 1 if raw[p + 3] & 0x20 else 0)
                if q + 19 <= p + 188:
                    pes = times(raw[q:q + 19], range(at + q, at + q + 19)) if raw[q:q + 3] == b"\0\0\1" else None
                else:   # its head goes on in the next packet of this stream
                    where, more = self.gather(p, q, pid, to)
                    h = bytes(raw[i] for i in where)
                    if more and b"\0\0\1".startswith(h[:3]) and not last and len(raw) - p < HOLD:
                        self.done = at + p
                        return False
                    pes = times(h, [at + i for i in where])
            if has & 1 and 7 <= raw[p + 4] <= 183:
                value = int.from_bytes(raw[p + 6:p + 11], "big") >> 7
                self.tick(at + p, pid, value)
                fields = [(at + p + 6, value)]
                if raw[p + 5] & 8 and raw[p + 4] >= 13:
                    fields.append((at + p + 12, int.from_bytes(raw[p + 12:p + 17], "big") >> 7))
                self.found.append((at + p, None, value, fields, self.shift))
            if pes:
                self.found.append((at + p, pid, pes[-1][1], pes, 0))
        self.done = at + to
        return True

    def gather(self, p, q, pid, to):
        """The places of the first 19 bytes, and if the rest of them may still come."""
        where = list(range(min(q, p + 188), p + 188))
        while len(where) < 19 and (p := p + 188) < to:
            if (self.raw[p + 1] & 31) << 8 | self.raw[p + 2] == pid and self.raw[p + 3] & 0x10:
                if self.raw[p + 1] & 0x40 or self.raw[p + 3] & 0xC0:   # that was all of it
                    return where, False
                q = p + 4 + (self.raw[p + 4] + 1 if self.raw[p + 3] & 0x20 else 0)
                where += range(min(q, p + 188), p + 188)
        return where[:19], len(where) < 19

    def tick(self, at, pid, value):
        """The clock says `value`."""
        if self.clock is None:
            self.shift = self.title.begin(at, value, self.whole)
            known = self.title.known(at)
            for o, d in list(self.title.jumps.items()):   # times from before it can still come
                if at - HOLD < o <= at:
                    self.turns.append((o, self.shift - known + self.title.known(o - 1), self.shift - known + self.title.known(o)))
        else:
            went = apart(value, self.clock)
            if not -BACK < went <= AHEAD:
                if pid in self.old:   # two programs, each with a clock of its own
                    self.title.broken = True
                    raise ValueError("two clocks")
                if pid != self.pid:
                    self.old.add(self.pid)
                before = self.shift
                self.shift += self.title.jump(at, apart(self.clock + (self.step or SECOND // 25), value))
                self.turns = [*self.turns[-7:], (at, before, self.shift)]
            elif pid != self.pid:
                return   # a second one that shows the same
            elif 0 < went <= SECOND:
                self.step = went
        self.clock, self.pid, self.place = value, pid, at

    def decide(self, end, last):
        """What is added to each time. Around a jump, sound and pictures change to the new clock a few packets
        before or after the PCR does, so there it is what brings them to where they are expected."""
        found = self.found
        while found:
            at, pid, value, fields, shift = found[0]
            wait = not last and end - at < HOLD
            if pid is None:
                self.now, self.add = value + shift, shift
            else:
                if self.now is None:
                    first = next((f for f in found if f[1] is None), None)
                    if not first and wait:
                        return
                    self.add = first[4] if first else self.title.begin(at, value - LEAD, False)
                    self.now = first[2] + self.add if first else value + self.add - LEAD
                due, shift = self.now + self.leads.get(pid, LEAD), self.add
                off = abs(apart(value + shift, due))
                if off > FIT // 2 and self.turns:
                    for o, a, b in self.turns:
                        if abs(o - at) < HOLD:
                            shift = min(shift, a, b, key=lambda s: abs(apart(value + s, due)))
                    off = abs(apart(value + shift, due))
                if off > FIT and pid in self.leads and wait:   # the clock follows, or it was only this one
                    return
                self.leads[pid] = apart(value + shift, self.now)
            if shift:
                for place, v in fields:
                    v = (v + shift) % WRAP
                    if pid is None:
                        b = (v << 7 | self.raw[place - self.at + 4] & 127).to_bytes(5, "big")
                        self.edits += zip(range(place, place + 5), b)
                    else:
                        head = self.raw[place[0] - self.at] & 0xF1
                        self.edits += zip(place, (head | v >> 29 & 14, v >> 22 & 255, v >> 14 & 254 | 1, v >> 7 & 255, v << 1 & 254 | 1))
            found.popleft()


def times(h, where):
    """[(places of its bytes, time)] of PTS and DTS in the head of a PES, or None."""
    if len(h) < 14 or h[:3] != b"\0\0\1" or not (h[3] in (0xBD, 0xFD) or 0xC0 <= h[3] <= 0xEF) or h[6] >> 6 != 2 or h[7] < 0x80:
        return None
    both, out = h[7] >= 0xC0, []
    if h[8] < (10 if both else 5) or both and len(h) < 19:
        return None
    for i in (9, 14) if both else (9,):
        a, b, c, d, e = h[i:i + 5]
        if a >> 4 != (1 if i == 14 else 3 if both else 2) or not a & c & e & 1:
            return None
        out.append((where[i:i + 5], (a & 14) << 29 | b << 22 | (c & 254) << 14 | d << 7 | e >> 1))
    return out
