"""tunercount: a movie, an episode or a catch-up show is one more tuner in use.

Each uses one of the provider's connections, as a live channel does. So each takes a tuner
when it starts and gives it back when it ends. "Active" is then right by itself.

ONE TUNER IS ONE CONNECTION. ALWAYS.

    A player opens several requests for one movie: its start, its end, every skip. Many providers
    forbid two connections at once for that, and ban accounts for it. So one player with one thing
    has one tuner, and a tuner has one connection to the provider, never two, not even for a moment:

    - A new request gets the turn. The connection of the one before is closed first.
    - Pieces of HLS wait for each other, so that a player that asks for several gets all of them.
    - A player whose requests keep pushing each other out has to wait, before the provider is annoyed.

    Only live can be shared by several players. That is sharedlive.py, and it is one connection too.

HOW LONG A TUNER IS KEPT

    - LINGER seconds after the last request ends, because a player that skips comes back.
    - PIECES seconds after the last piece of HLS, which never says that it is done.
    - STAYS seconds after the player has played what it got of something that is really watched, which is
      when WATCHED bytes of it went out. Many players take a large part in a second, close, and play that from their memory before they
      ask for the next one. Nobody else gets the tuner in between, and no connection is open then. It ends
      early when the same player goes on to something else, see go_on().

    count = TunerCount(take, give)

    with count.using("192.168.1.20", "movie", "9", "Movie: The Title") as turn:
        pass_through(handler, address, turn=turn)       # NoTuner if all tuners are taken

    with count.using("192.168.1.20", "movie", "9", "Movie: The Title", PIECES) as turn:
        pass_through(handler, address, turn=turn)       # one piece of HLS

`using(..., sent=f)`: f() is how many bytes of it the player got so far. Without it nothing counts as watched.
`ahead=f`: f() is how many seconds of it the player has and did not play yet.

`take(name)` returns a tuner, or None when all are in use. `give(tuner)` gives it back. Both
are called with a lock held, so they have to be quick and must not call this again.

Standard library only, and safe to use from many threads."""
import threading, time, traceback
from contextlib import contextmanager

KEPT = 2       # seconds the connection of a small part is kept for the next part, see small_part() in passthrough.py
LINGER = 3     # seconds a tuner is kept after the last request ends
PIECES = 30    # seconds it is kept after the last piece of HLS: players fetch some ahead, then wait
STAYS = 60     # seconds it is kept after all is played that the player got of something that is watched
FORGET = 600   # seconds until it is not known any more that something was watched
WATCHED = 16 << 20   # bytes. ffprobe takes up to 14 MB of a file to look at it, a third of that only into the buffers on the way
ANSWER = 4096        # bytes. An answer without video, such as a refusal, is not larger
SWITCH = 1     # seconds a player that changes to something else may take to close what it had


FILE_TURN = 0.3    # seconds a request waits for the one before it to end by itself, before that is closed
FIRST = 15         # seconds a small part waits for the first byte of the one before it: some providers are slow to answer
PIECE_TURN = 15    # the same for a piece of HLS
FIGHTS = 10        # so many times in FIGHTING seconds may the requests of a player push each other out. Then the next one waits
FIGHTING = 10


class NoTuner(Exception):
    """All tuners are in use. Answer as you do for live."""
    reason = "tuner-capacity"


class Outdated(NoTuner):
    """The player has asked for something newer while this was waiting."""
    reason = "newer-request"


class Turn:
    """Whose turn it is to have the one connection of a tuner. Requests are served in the order they come,
    so that the newest is the one that stays. A connection has push(), which ends it, and `gone`. The next
    one begins only after done(), when the socket of the one before is really closed. `moved` is when
    video last came for one that others should wait for, and `part` is true for a small part of a file."""

    def __init__(self, clock=time.monotonic):
        self.free, self.now, self.cut, self.pushed, self.queue, self.clock = threading.Condition(), None, None, [], [], clock
        self.kept, self.since = None, 0   # a connection that no request has now. There is this one or `now`, never both

    def take(self, connection, wait, piece=False):
        """Returns the connection that was kept, if any. It has to be used or closed before another is made."""
        with self.free:
            self.queue.append(connection)
            try:
                before = None
                while self.now or self.queue[0] is not connection:
                    if connection.gone:
                        raise OSError("the player left")
                    if not piece and wait < PIECE_TURN and not getattr(connection, "part", None) and len(self.queue) - self.queue.index(connection) > 2:   # many skips at once: only the last ones matter
                        raise Outdated()
                    if self.now is not before:   # each gets its time, counted from when it began
                        before, until = self.now, self.clock() + wait
                    if self.now and self.queue[0] is connection and self.cut is not self.now and self.clock() >= max(until, self.patience(connection, wait, until)):
                        self.pushed = [t for t in self.pushed if self.clock() - t < FIGHTING]
                        if len(self.pushed) < FIGHTS:   # else it waits, so that the provider is not asked too often
                            self.pushed.append(self.clock())
                            self.cut = self.now
                            self.now.push()
                    self.free.wait(0.05)   # until done(): then it is really closed
                if connection.gone:
                    raise OSError("the player left")
                self.now, kept, self.kept = connection, self.kept, None
                return kept
            finally:
                self.queue.remove(connection)
                self.free.notify_all()

    def patience(self, connection, wait, until):
        """Until when `connection` waits for one that is not stuck: for a piece of HLS as long as it comes,
        and among small parts as well. A skip to somewhere else does not wait for a small part."""
        moved, parts = getattr(self.now, "moved", 0), (getattr(self.now, "part", None), getattr(connection, "part", None))
        if parts[0] and not parts[1]:
            return 0
        return moved + wait if moved else until + FIRST if all(parts) else 0

    def done(self, connection, kept=None):
        with self.free:
            if self.now is connection:
                if kept and self.cut is not connection:
                    self.kept, self.since, kept = kept, self.clock(), None
                self.now = None
                self.free.notify_all()
            if kept:
                kept.close()

    def drop(self, after=0):
        """Close what is kept, if it has been for so long. It does not wait for anybody."""
        if self.free.acquire(blocking=False):
            try:
                if self.kept and self.clock() - self.since >= after:
                    self.kept.close()
                    self.kept = None
            finally:
                self.free.release()


class MyTurn:
    """What using() gives to pass_through()."""

    def __init__(self, turn, wait, piece):
        self.turn, self.wait, self.piece = turn, wait, piece

    def take(self, connection):
        return self.turn.take(connection, self.wait, self.piece)

    def done(self, connection, kept=None):
        self.turn.done(connection, kept)

    def wanted(self):
        """Whether another request waits for this one."""
        return bool(self.turn.queue)


class TunerCount:
    def __init__(self, take, give, rename=lambda tuner, name: None, clock=time.monotonic):
        self.take, self.give, self.rename, self.clock = take, give, rename, clock
        self.lock = threading.RLock()
        self.lines = {}   # (player, kind, item) -> {"tuner", "turn", "open", "until", "last", "on"}
        self.before = {}  # the same -> (bytes, when), of what was given back: smaller parts with long waits count together too
        threading.Thread(target=self.watch, daemon=True).start()

    def start(self, player, kind, item, name):
        until = time.monotonic() + SWITCH
        while True:
            try:
                return self.begin(player, kind, item, name)
            except NoTuner:
                with self.lock:   # is it still closing what it had?
                    closing = any(k[0] == player for k in self.lines)
                if not closing or time.monotonic() > until:
                    raise
            time.sleep(0.05)

    def begin(self, player, kind, item, name):
        with self.lock:
            self.tidy()
            key = self.key(player, kind, item)
            if key not in self.lines:
                self.go_on(player, key)
                tuner = self.take(name)
                if tuner is None and self.let_go(player):   # it went on to something else: do not make it wait for its own tuner
                    tuner = self.take(name)
                if tuner is None:
                    raise NoTuner(name)
                self.lines[key] = {"tuner": tuner, "turn": Turn(), "open": 0, "until": 0, "last": 0, "item": item}
            line = self.lines[key]
            if line["item"] != item:   # the same channel from another time on
                line["item"] = item
                self.rename(line["tuner"], name)
            line["open"] += 1
            line["on"] = True
            return line

    @staticmethod
    def key(player, kind, item):
        """What is one thing. A player skips in catch-up by asking for the same channel from another
        time on, so there it is the channel only: "71" of "71 2026-12-28:18-30"."""
        return player, kind, item.partition(" ")[0] if kind == "catch-up" else item

    def stop(self, line, stay=LINGER, watched=False, ahead=0):
        with self.lock:
            line["open"] -= 1
            line["until"] = max(line["until"], self.clock() + stay)
            if watched and line["on"]:
                line["last"] = self.clock() + STAYS + ahead

    @contextmanager
    def using(self, player, kind, item, name, stay=LINGER, sent=lambda: 0, ahead=lambda: 0):
        """A tuner for as long as this lasts, however it ends, and `stay` seconds more, or STAYS when it is watched."""
        line = self.start(player, kind, item, name)
        line["hls"] = line.get("hls") or stay == PIECES
        before = sent()
        with self.lock:
            begun = line.setdefault("sent", before - self.before.pop(self.key(player, kind, item), (0, 0))[0])
        try:
            yield MyTurn(line["turn"], PIECE_TURN if line["hls"] else FILE_TURN, stay == PIECES)
        finally:
            now = sent()
            line["got"] = now - begun, self.clock()
            self.stop(line, stay, now - begun >= WATCHED and now - before > ANSWER, ahead())

    def name(self, kind, item, name):
        """A title that had to be looked up. The video never waits for it."""
        with self.lock:
            for (_, k, _), line in self.lines.items():
                if (k, line["item"]) == (kind, item):
                    self.rename(line["tuner"], name)

    def go_on(self, player, to=None):
        """This player begins something else, so what it had is not watched any more and is kept no longer than
        LINGER or PIECES. Also what it has open still: many players close the old one after they open the new one."""
        with self.lock:
            for key, line in self.lines.items():
                if key[0] == player:
                    line["on"], line["last"] = False, 0
            self.before = {k: b for k, b in self.before.items() if k[0] != player or k == to}   # looking at many things is not watching
            self.tidy()

    def let_go(self, player):
        """Give back what this player has finished with, without the wait. True if there was any."""
        return self.end([k for k, l in self.lines.items() if k[0] == player and not l["open"]])

    def leave(self, player, kind, item):
        """As let_go(), for one thing."""
        with self.lock:
            return self.end([k for k, l in self.lines.items() if k == (player, kind, item) and not l["open"]])

    def tidy(self):
        with self.lock:
            now = self.clock()
            for line in self.lines.values():
                line["turn"].drop(KEPT)
            self.before = {k: b for k, b in self.before.items() if now - b[1] < FORGET}
            self.end([k for k, l in self.lines.items() if not l["open"] and max(l["until"], l["last"]) <= now])

    def end(self, keys):
        for key in keys:
            line = self.lines.pop(key)
            tuner = line["tuner"]
            if line["on"] and "got" in line:
                self.before[key] = line["got"]
            line["turn"].drop()   # before the tuner is given back
            try:
                self.give(tuner)
            except Exception:   # the others are given back all the same
                traceback.print_exc()
        return bool(keys)

    def watch(self):
        while True:
            time.sleep(0.5)
            self.tidy()
