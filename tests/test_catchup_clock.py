"""The clock of a catch-up recording that jumps (catchup_clock), by itself and in the real program."""
import io
import itertools
import os
import random
import subprocess
import time
import unittest
from unittest.mock import patch

from made_up_provider import FFMPEG, Program
from xcstream import catchup_clock
from xcstream.catchup_clock import SECOND, WRAP

SHOW = 11 * 3600 + 38 * 60 + 18   # when it was recorded
names = itertools.count(1)
FILL = random.Random(5).randbytes(1 << 16).replace(b"\0\0\1", b"abc")


def packet(pid, body=b"", clock=None, start=False, opcr=None, room=None, scrambled=0):
    """It, and what is left of `body`. `room`: no more than so many bytes of that in it, the rest is filled up."""
    extra = b""
    if clock is not None:
        extra = bytes([0x10 | (8 if opcr is not None else 0)]) + b"".join(((v % WRAP) << 15 | 0x7E00 | 123).to_bytes(6, "big") for v in (clock, opcr) if v is not None)
    n = min(len(body), 184 - (len(extra) + 1 if extra else 0), 184 if room is None else room)
    field = bytes([183 - n]) + (extra or b"\0").ljust(183 - n, b"\xff")[:183 - n] if n < 184 else b""
    head = bytes([0x47, (0x40 if start else 0) | pid >> 8, pid & 255, scrambled << 6 | (0x20 if field else 0) | (0x10 if n else 0)])
    out = head + field + body[:n]
    assert len(out) == 188, len(out)
    return out, body[n:]


def stamp(mark, v):
    v %= WRAP
    return bytes([mark << 4 | (v >> 30) << 1 | 1, v >> 22 & 255, (v >> 15 & 127) << 1 | 1, v >> 7 & 255, (v & 127) << 1 | 1])


def pes(sid, pts, dts=None, size=300):
    times = stamp(2, pts) if dts is None else stamp(3, pts) + stamp(1, dts)
    return b"\0\0\1" + bytes([sid]) + b"\0\0" + bytes([0x80, 0x80 if dts is None else 0xC0, len(times)]) + times + FILL[:size]


def made(pieces, packets=40, late=0, early=0, room=None, cut=0, opcr=False):
    """A recording of pieces [(time at the start, seconds)], 25 pictures a second with B-frames, and two sounds.
    `late`, `early`: so many sounds of one piece come among the pictures of the next, or the other way around.
    Returns it and the same with a steady clock, and where the jumps are."""
    out, good, jumps, gone = [], [], [], 0
    for n, (begin, seconds) in enumerate(pieces):
        for i in range(int(seconds * 25)):
            if n and not i:
                jumps.append(sum(map(len, out)))
            for to, zero in ((out, int(begin * SECOND)), (good, int(pieces[0][0] * SECOND) + gone)):
                clock = zero + i * 3600
                dts = clock + 45000
                pts = dts + (3600, 10800, 3600, 3600)[i % 4]
                one, rest = packet(256, pes(0xE0, pts, dts, packets * 184), clock, True, clock if opcr else None, room)
                row = [one]
                while rest:
                    one, rest = packet(256, rest)
                    row.append(one)
                for pid, sid in ((257, 0xC0), (258, 0xBD)):
                    one, rest = packet(pid, pes(sid, clock + 30000), start=True)
                    row.append(one)
                    while rest:
                        one, rest = packet(pid, rest)
                        row.append(one)
                to.append(b"".join(row))
        gone += int(seconds * 25) * 3600
    return b"".join(out), b"".join(good), jumps


def swapped(data, at, by):
    """The packets with sound around the place `at` come `by` packets later, or earlier."""
    a, b = at - abs(by) * 188, at + abs(by) * 188
    rows = [data[i:i + 188] for i in range(a, b, 188)]
    sound = [r for r in rows if (r[1] & 31) << 8 | r[2] != 256]
    other = [r for r in rows if (r[1] & 31) << 8 | r[2] == 256]
    return data[:a] + b"".join(other + sound if by > 0 else sound + other) + data[b:]


def read(data):
    """[(pid, kind, time)] of a file that begins with a packet. Written apart from the code under test."""
    out = []
    for i in range(0, len(data) - 187, 188):
        p = data[i:i + 188]
        pid = (p[1] & 31) << 8 | p[2]
        at = 4
        if p[3] & 0x20:
            at = 5 + p[4]
            if p[4] and p[5] & 0x10:
                out.append((pid, "pcr", (p[6] << 25) + (p[7] << 17) + (p[8] << 9) + (p[9] << 1) + (p[10] >> 7)))
        if p[1] & 0x40 and p[at:at + 3] == b"\0\0\1" and p[at + 3] >= 0xBD and p[at + 7] & 0x80:
            for k, kind in ((9, "pts"), (14, "dts"))[:1 + (p[at + 7] >> 6 & 1)]:
                s = p[at + k:at + k + 5]
                out.append((pid, kind, int(f"{s[0]:08b}"[4:7] + f"{s[1]:08b}" + f"{s[2]:08b}"[:7] + f"{s[3]:08b}" + f"{s[4]:08b}"[:7], 2)))
    return out


def length(start, end):
    """In seconds, as a player does it: the last PTS minus the first."""
    first = next(t for _, kind, t in read(start) if kind == "pts")
    at = next(i for i in range(188) if end[i:i + 941:188] == b"GGGGGG")
    return (max(t for _, kind, t in read(end[at:])[-9:] if kind == "pts") - first) % WRAP / SECOND


class Source:
    """An answer of a provider, which comes in pieces of any size."""

    def __init__(self, data, a=0, b=None, size=65536, head=None):
        b = len(data) - 1 if b is None else min(b, len(data) - 1)
        self.status, self.file, self.size, self.asked = 206, io.BytesIO(data[a:b + 1]), size, 0
        self.headers = {"Content-Range": f"bytes {a}-{b}/{len(data)}", **(head or {})}

    def read1(self, n=-1):
        self.asked += 1
        return self.file.read(self.size() if callable(self.size) else self.size)

    def close(self):
        self.file.close()


class Clock(unittest.TestCase):
    def setUp(self):
        self.path = f"/timeshift/a/b/1/2026-01-02:03-04/{next(names)}.ts"

    def part(self, data, a=0, b=None, size=65536, path=None):
        with catchup_clock.steady(path or self.path, Source(data, a, b, size))[0] as r:
            return b"".join(iter(lambda: r.read1(262144), b""))

    def same(self, got, good):
        """Equal but for the rest of a tick, which says at once where not."""
        self.assertEqual(len(got), len(good))
        if got != good:
            i = next(i for i, (x, y) in enumerate(zip(got, good)) if x != y)
            self.fail(f"byte {i}, packet {i // 188}, byte {i % 188} of it: {got[i - i % 188:][:24].hex()} and not {good[i - i % 188:][:24].hex()}")

    def test_back_ahead_and_several(self):
        for pieces in ([(SHOW, 6), (0, 4)], [(5, 6), (SHOW, 4)], [(SHOW, 3), (0, 3), (70000, 3), (69000, 3)], [(100, 4), (98, 4)], [(100, 4), (115, 4)]):
            bad, good, _ = made(pieces, opcr=True)
            for size in (65536, 1000, 188, 262144, 77):
                catchup_clock.titles.clear()
                with self.subTest(pieces=pieces, size=size):
                    self.same(self.part(bad, size=size), good)

    def test_sound_that_comes_to_the_jump_earlier_or_later(self):
        bad, good, (at,) = made([(SHOW, 6), (0, 4)])
        for by in (-400, -60, -3, 3, 60, 400):
            for size in (65536, 940, 262144):
                catchup_clock.titles.clear()
                with self.subTest(by=by, size=size):
                    self.same(self.part(swapped(bad, at, by), size=size), swapped(good, at, by))
                    for a in (at - 9000, at + 1000, at + 50000):   # and in a part that begins there
                        self.same(self.part(swapped(bad, at, by), a + 188 - a % 188, size=size), swapped(good, at, by)[a + 188 - a % 188:])

    def test_what_is_right_stays_as_it_is(self):
        for pieces in ([(SHOW, 10)], [(WRAP / SECOND - 4, 10)], [(5, 4), (11, 4)]):   # also around 26.5 hours, and with a gap of 2 seconds
            bad, _, _ = made(pieces)
            for a, b in ((0, 9999), (len(bad) - 25000, None), (0, None), (12345, 99999), (98000, None)):
                self.assertEqual(self.part(bad, a, b), bad[a:][:None if b is None else b - a + 1])
            self.assertEqual(catchup_clock.titles[self.path.split("/", 4)[4]].jumps, {})

    def test_longer_than_was_asked_for(self):
        """Four minutes, and not the one of the address. The part at the start shows that it is that large."""
        bad, _, _ = made([(SHOW, 240)], 2)
        for a, b in ((0, len(bad) // 20), (len(bad) - 25000, None)):
            self.assertEqual(self.part(bad, a, b), bad[a:][:None if b is None else b - a + 1])

    def test_longer_and_little_of_the_start_was_read(self):
        """Less than two seconds of it, or a start with little in it, says nothing of the rest. Its size does."""
        bad, _, _ = made([(SHOW, 180)], 30)
        quiet = made([(SHOW, 6)], 1)[0] + made([(SHOW + 6, 174)], 30)[0]
        for data in (bad, quiet):
            catchup_clock.titles.clear()
            for a, b in ((0, 200_000), (len(data) - 25004 - len(data) % 188, None), (len(data) * 11 // 15, None)):
                self.assertEqual(self.part(data, a, b), data[a:][:None if b is None else b - a + 1])

    def test_the_other_form_of_the_address(self):
        bad, good, _ = made([(SHOW, 6), (0, 4)])
        self.same(self.part(bad, path="/streaming/timeshift.php?username=a&password=b&stream=71&start=2026-01-02:03-04&duration=1"), good)
        for path in ("/streaming/timeshift.php?stream=71&start=1", "/streaming/timeshift.php?stream=71&start=1&duration=x", "/movie/a/b/9.ts"):
            self.assertIsNone(catchup_clock.asked(path))
        self.assertEqual(catchup_clock.asked("/timeshift/a/b/30/2026-01-02:03-04/71.ts?x=1"), ("30/2026-01-02:03-04/71.ts", 30))

    def test_the_end_first(self):
        bad, good, (at,) = made([(SHOW, 57), (0, 3)], 10)
        self.same(self.part(bad, 0, 300000), good[:300001])
        end = len(bad) - 25000
        self.assertAlmostEqual(length(bad, bad[end:]), WRAP / SECOND - SHOW + 3, delta=1)   # as it came
        guess = self.part(bad, end)
        self.assertAlmostEqual(length(good, guess), 60, delta=.5)
        other = self.part(bad, at + 7000)   # the same is added to all that lies behind it
        self.same(other[end - at - 7000:], guess)
        whole, a = bytearray(), 0
        while a < len(bad):   # read on, with 4 KB twice
            part = self.part(bad, a, a + 99999)
            whole[a:] = part
            a += len(part) - (4096 if a + len(part) < len(bad) else 0)
        self.same(bytes(whole), good)
        self.same(self.part(bad, end), good[end:])   # exact from now on

    def test_a_jump_between_two_parts(self):
        bad, good, (at,) = made([(SHOW, 30), (0, 30)], 10)
        self.same(self.part(bad, 0, at - 1), good[:at])
        got = [t for p, kind, t in read(self.part(bad, at)) if kind == "pcr"]
        self.assertLess(abs(got[0] - read(good[at:])[0][2]), SECOND // 10)

    def test_a_part_may_begin_and_end_anywhere(self):
        bad, good, (at,) = made([(SHOW, 6), (0, 4)])
        self.part(bad)
        for a in range(at + 188 * 50, at + 188 * 50 + 189, 7):
            b = a + 188 * 300 + a % 31
            got, first = self.part(bad, a, b), -a % 188
            last = (b + 1 - a - first) // 188 * 188 + first
            self.same(got[first:last], good[a + first:a + last])
            self.assertEqual((got[:first], got[last:]), (bad[a:a + first], bad[a + last:b + 1]))   # cut packets are left alone

    def test_times_that_go_on_in_the_next_packet(self):
        for room in (1, 2, 8, 10, 13, 16, 18):
            bad, good, _ = made([(SHOW, 4), (0, 3)], 12, room=room)
            for size in (65536, 188, 500):
                catchup_clock.titles.clear()
                with self.subTest(room=room, size=size):
                    self.same(self.part(bad, size=size), good)

    def test_a_broken_packet(self):
        bad, good, (at,) = made([(SHOW, 6), (0, 4)])
        for where in (at - 188 * 20, at + 188 * 30):
            catchup_clock.titles.clear()
            cut = lambda d: d[:where + 100] + d[where + 188:]
            self.same(self.part(cut(bad)), cut(good))

    def test_scrambled_and_damaged_packets_are_left_alone(self):
        bad, good, (at,) = made([(SHOW, 4), (0, 3)])
        odd = packet(256, pes(0xE0, 5), 77, True, scrambled=2)[0], b"\x47\xc1" + packet(256, pes(0xE0, 5), 77, True)[0][2:]
        mix = lambda d: d[:at - 1880] + odd[0] + odd[1] + d[at - 1880:at + 1880] + odd[0] + odd[1] + d[at + 1880:]
        self.same(self.part(mix(bad)), mix(good))

    def test_what_is_no_mpeg_ts(self):
        m2ts = b"".join(b"\0\0\0\0" + bytes(x) for x in zip(*[iter(made([(SHOW, 4), (0, 3)])[0])] * 188))
        for data in (os.urandom(3 << 20), b"G" * (2 << 20), bytes(3 << 20), m2ts, b"G", b"Go", b"G" * 189):
            self.assertEqual(self.part(data), data)

    def test_two_programs_are_left_alone(self):
        rows = [packet(pid, b"", zero + i * 3600)[0] for i in range(500) for pid, zero in ((256, 0), (300, SHOW * SECOND))]
        self.assertEqual(self.part(b"".join(rows)), b"".join(rows))
        self.assertTrue(catchup_clock.titles[self.path.split("/", 4)[4]].broken)

    def test_a_fault_in_it_does_not_stop_the_show(self):
        bad, good, (at,) = made([(SHOW, 6), (0, 4)])
        for name, n in (("tick", 200), ("decide", 9), ("search", 9), ("sync", 1)):
            catchup_clock.titles.clear()
            real, count = getattr(catchup_clock.Steady, name), itertools.count(1)
            with patch.object(catchup_clock.Steady, name, lambda *a: 1 / 0 if next(count) >= n else real(*a)):
                got = self.part(bad)
            self.assertEqual(len(got), len(bad))
            self.assertEqual(got[-188 * 200:], bad[-188 * 200:])

    def test_a_provider_that_stops_gives_what_came(self):
        bad, good, (at,) = made([(SHOW, 6), (0, 4)])
        source = Source(bad)
        real, source.read1 = source.read1, lambda n=-1: real(n) if source.asked < 9 else (_ for _ in ()).throw(OSError("gone"))
        r, got = catchup_clock.steady(self.path, source)[0], b""
        with self.assertRaisesRegex(OSError, "gone"):
            while True:
                got += r.read1(262144)
        self.same(got, good[:9 * 65536 // 188 * 188] + bad[9 * 65536 // 188 * 188:9 * 65536])

    def test_only_recordings_of_a_known_size(self):
        bad = made([(SHOW, 1), (0, 1)])[0]
        for path, head in (("/movie/a/b/9.ts", {}), ("/live/a/b/9.ts", {}), (self.path, {"Content-Range": "bytes 0-9/*"}), (self.path, {"Content-Encoding": "gzip"})):
            source = Source(bad, head=head)
            self.assertEqual(catchup_clock.steady(path, source, b"G"), (source, b"G"))

    def test_memory(self):
        bad, good, _ = made([(SHOW, 2), (0, 1)])
        for i in range(catchup_clock.TITLES + 9):
            self.part(bad, path=f"/timeshift/a/b/1/2026-01-02:03-04/9{i}.ts")
        self.assertEqual(len(catchup_clock.titles), catchup_clock.TITLES)
        self.part(made([(50, 2)])[0] + bad)   # larger
        self.same(self.part(bad), good)       # another one at the same address
        with patch.object(time, "monotonic", lambda now=time.monotonic(): now + catchup_clock.FORGET + 99):
            self.part(bad)
        self.assertEqual(len(catchup_clock.titles), 1)
        many = b"".join(packet(256, b"", i % 2 * 999 * SECOND)[0] for i in range(900))
        self.assertEqual(len(self.part(many, path=self.path.replace("/1/", "/2/"))), len(many))
        self.assertLessEqual(max(len(t.jumps) for t in catchup_clock.titles.values()), catchup_clock.MOST)


class Played(Program, unittest.TestCase):
    """In the real program, with a recording FFmpeg made, and read as a player does it."""
    PATH = "/timeshift/a/b/1/2026-01-02:03-04/71.ts"

    @classmethod
    def source(cls):
        return dict(live_source="xtream", xtream_server=cls.provider.here, xtream_username="me", xtream_password="word", epg_source="xtream")

    @staticmethod
    def encode(seconds, begin):
        return subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25", "-f", "lavfi", "-i", "sine=r=48000", "-t", str(seconds),
                               "-c:v", "libx264", "-preset", "veryfast", "-bf", "3", "-g", "50", "-pix_fmt", "yuv420p", "-b:v", "3M", "-minrate", "3M", "-maxrate", "3M", "-bufsize", "3M",
                               "-nal-hrd", "cbr", "-c:a", "mp2", "-output_ts_offset", str(begin), "-f", "mpegts", "pipe:1"], capture_output=True, check=True).stdout

    def play(self, path, size, part):
        """The start, the last 250,000 bytes, then all of it in parts that begin 4 KB before the last one ended."""
        c, r = self.open(path, Range="bytes=0-33554431")
        start = r.read(1131445)
        r.close(), c.close()
        end = self.get(path, Range=f"bytes={size - 250000}-")
        self.assertEqual((end[0], len(end[1]), end[2]["Content-Range"]), (206, 250000, f"bytes {size - 250000}-{size - 1}/{size}"))
        whole, at = bytearray(start), 1131445
        while at < size:
            code, body, head = self.get(path, Range=f"bytes={at}-{at + part - 1}")
            self.assertEqual((code, len(body), head["Content-Range"]), (206, min(part, size - at), f"bytes {at}-{min(at + part, size) - 1}/{size}"))
            whole[at:] = body
            at += len(body) - (4096 if at + len(body) < size else 0)
        return start, end[1], bytes(whole)

    def test_a_recording_with_a_jump(self):
        before = self.encode(56, SHOW)
        self.provider.recording = data = before + self.encode(4, 0)
        for n, part in enumerate((32 << 20, 5_000_000, 1_000_000)):
            with self.subTest(part=part):
                path = self.PATH.replace("03-04", f"03-0{n}")
                start, end, whole = self.play(path, len(data), part)
                self.assertGreater(length(data, data[-250000 // 188 * 188:]), 50000)
                self.assertAlmostEqual(length(start, end), 60, delta=1)
                self.assertEqual(len(whole), len(data))
                self.assertAlmostEqual(length(start, whole[-250000 // 188 * 188:]), 60, delta=.2)
                self.assertEqual(whole[:len(before)], before)
                for pid, kind in {x[:2] for x in read(whole)}:
                    if kind != "pts" or pid != 256:   # pictures are not in order
                        times = [t for p, k, t in read(whole) if (p, k) == (pid, kind)]
                        steps = [(b - a) / SECOND for a, b in zip(times, times[1:])]
                        self.assertTrue(-.05 < min(steps) and max(steps) < .3, (pid, kind, min(steps), max(steps)))
                print(f"\n  parts of {part}: length {length(data, data[-250000 // 188 * 188:]):.2f} s as it came, {length(start, end):.2f} s by the first look, {length(start, whole[-250000 // 188 * 188:]):.2f} s read through")
        with open(self.dir / "played.ts", "wb") as f:
            f.write(whole)
        probe = subprocess.run([FFMPEG.replace("ffmpeg", "ffprobe"), "-v", "error", "-show_entries", "format=duration,start_time", "-of", "csv=p=0", str(self.dir / "played.ts")], capture_output=True, text=True).stdout
        begin, seconds = map(float, probe.strip().split(","))
        self.assertAlmostEqual(seconds, 60, delta=.3)
        at = len(before) - 1_000_000   # hundreds of small parts, where packets are cut all the time and nothing comes twice
        small = b"".join(self.get(path, Range=f"bytes={a}-{a + 65535}")[1] for a in range(at, at + 30 * 65536, 65536))
        self.assertEqual(small, whole[at:at + len(small)])
        # One without a jump, for the same player: its tuner is still kept.
        self.provider.recording = data = self.encode(60, SHOW)
        for n, part in enumerate((32 << 20, 3_000_000)):
            start, end, whole = self.play(self.PATH.replace("03-04", f"04-0{n}"), len(data), part)
            self.assertEqual((start, end, whole), (data[:len(start)], data[-250000:], data))
        self.assertEqual(max(self.provider.most.values()), 1)


if __name__ == "__main__":
    unittest.main()
