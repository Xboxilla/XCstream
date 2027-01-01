"""Faults that were found and fixed. Those of live streams are tried in the real program with a made-up provider."""
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

from made_up_provider import XMLTV, Program


class Live:
    """For a class that has Program and path(channel)."""

    def tracks(self, data):
        r = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_streams", "-of", "json", "-"], input=data, capture_output=True)
        return [s.get("tags", {}).get("language") for s in json.loads(r.stdout)["streams"] if s["codec_type"] == "audio"]

    def test_short_files_and_short_drops(self):
        """A provider that drops for a second is back within seconds, and one that keeps ending is not asked in a loop."""
        c, r = self.open(self.path("news"), self.port)
        r.read(188 * 2000)
        end = time.time() + 11
        while time.time() < end:
            r.read1(65536)
        self.provider.away.set(), self.provider.drop.set()
        threading.Timer(1.5, self.provider.away.clear).start()
        time.sleep(0.5)
        self.provider.drop.clear()
        at, longest = time.time(), 0
        while time.time() - at < 14:
            before = time.time()
            self.assertTrue(r.read1(65536))
            longest = max(longest, time.time() - before)
        self.assertLess(longest, 6.5)
        self.assertLess(len(self.provider.asked), 7)
        r.close(), c.close()

    def test_all_audio_tracks_stay_also_after_a_drop(self):
        c, r = self.open(self.path("news"), self.port)
        self.assertEqual(self.tracks(r.read(188 * 4000)), ["eng", "spa"])
        self.until(lambda: self.tuners()[0]["audio_codec"] == "AAC+1")
        before = len(self.provider.asked)
        self.provider.drop.set()
        time.sleep(1)
        self.provider.drop.clear()
        self.until(lambda: len(self.provider.asked) > before, 30)
        end, data = time.time() + 12, b""
        while time.time() < end:
            data = (data + r.read1(65536))[-188 * 6000:]
        self.assertEqual(self.tracks(data), ["eng", "spa"])
        r.close(), c.close()

    def test_the_next_file_of_a_channel_comes_at_once(self):
        """A channel that plays files one after the other ends its stream after each."""
        c, r = self.open(self.path("files"), self.port)
        at, longest, got = time.time(), 0, 0
        while time.time() - at < 36:
            before = time.time()
            got += len(r.read1(65536))
            longest = max(longest, time.time() - before) if got > 10 ** 6 else 0
        self.assertLess(longest, 3)
        self.assertLessEqual(len(self.provider.asked), 4)
        r.close(), c.close()

    def test_what_a_provider_says_in_text_is_not_asked_for_in_a_loop(self):
        h = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        h.request("GET", self.path("closed"))
        with self.assertRaises(OSError):
            h.getresponse()
        h.close()
        self.assertLess(len(self.provider.asked), 6)

    def test_a_player_that_leaves_before_there_is_video_frees_the_tuner(self):
        for wait in (3, 0.7):
            h = http.client.HTTPConnection("127.0.0.1", self.port, timeout=wait)
            h.request("GET", self.path("closed"))
            with self.assertRaises(OSError):
                h.getresponse()
            h.close()
            self.until(lambda: not self.tuners(), 8)
            asked = len(self.provider.asked)
            time.sleep(5)
            self.assertEqual(len(self.provider.asked), asked)

    def test_mpeg_ts_under_the_name_of_hls(self):
        c, r = self.open(self.path("named-hls"), self.port)
        self.assertEqual(len(r.read(188 * 2000)), 188 * 2000)
        self.assertLessEqual(len(self.provider.asked), 2)
        r.close(), c.close()

    def test_a_silent_audio_track_does_not_stop_a_channel(self):
        c, r = self.open(self.path("9"), self.port)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.tracks(r.read(188 * 4000)), ["eng"])
        r.close(), c.close()


class LiveInTheEngine(Program, Live, unittest.TestCase):
    @classmethod
    def source(cls):
        return dict(live_source="m3u", m3u_path=cls.provider.here + "/list.m3u", epg_source="xmltv", xmltv_path=cls.provider.here + "/xmltv.php")

    @staticmethod
    def path(channel):
        return f"/watch/{channel}"

    def test_head_of_a_stream_has_no_length(self):
        code, _, headers = self.get("/watch/news", self.port, "HEAD")
        self.assertEqual((code, headers["Content-Length"], self.provider.asked), (200, None, []))


class Faults(Program, unittest.TestCase):
    """What providers do in the middle of a channel. Each has an address of its own."""
    CHANNELS = "late-sound", "cookie", "changing", "wrap", "numbers", "silent-picture", "no-picture", "radio", "long-gop", "qualities"

    @classmethod
    def source(cls):
        def clip(size, rate, *more, seconds=40):
            return subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=25", "-f", "lavfi", "-i", "sine=r=48000", "-t", str(seconds),
                                   "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-b:v", rate, "-minrate", rate, "-maxrate", rate, "-bufsize", rate, "-nal-hrd", "cbr",
                                   "-c:a", "aac", *(more or ("-g", "25")), "-f", "mpegts", "pipe:1"], capture_output=True, check=True).stdout
        cls.small, cls.large = clip("320x180", "1M"), clip("1280x720", "8M")
        cls.other = clip("320x180", "1M", "-g", "25", "-mpegts_start_pid", "0x300", "-mpegts_pmt_start_pid", "0x1100")
        cls.gop = clip("320x180", "1M", "-g", "250", "-keyint_min", "250", "-sc_threshold", "0")
        cls.sound = subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-nostdin", "-f", "lavfi", "-i", "sine=r=48000", "-t", "40", "-c:a", "aac", "-b:a", "192k", "-f", "mpegts", "pipe:1"],
                                   capture_output=True, check=True).stdout
        cls.asks = []
        here = cls.provider.here
        (cls.dir / "l.m3u").write_text("#EXTM3U\n" + "".join(f'#EXTINF:-1 tvg-id="{n}",{n}\n{here}/fault/{n}{".m3u8" if n in ("qualities", "cookie") else ".ts"}\n' for n in cls.CHANNELS))
        (cls.dir / "g.xml").write_text(XMLTV)
        cls.provider.fault = cls.fault
        return dict(live_source="m3u", m3u_path=str(cls.dir / "l.m3u"), epg_source="xmltv", xmltv_path=str(cls.dir / "g.xml"), max_buffer_bytes=16 << 20)

    @staticmethod
    def without(data, pid):
        return b"".join(data[i:i + 188] for i in range(0, len(data), 188) if (data[i + 1] & 31) << 8 | data[i + 2] != pid)

    @classmethod
    def fault(cls, h, path):
        name, again = path.split("/")[2].partition(".")[0], path in cls.asks
        cls.asks.append(path)
        second = lambda data, n: len(data) // 40 * n // 188 * 188
        small, stop = cls.small, second(cls.small, 12)
        if name == "changing":   # another format each time, and it works with neither
            if cls.asks.count(path) % 2:
                return h.give(b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n/fault/low/1.ts\n", "application/vnd.apple.mpegurl")
            return h.give(small[:stop], "video/mp2t")
        if name == "cookie":   # the lists of the qualities are only for those who have the cookie of the first
            h.send_response(200)
            h.send_header("Set-Cookie", "key=1; path=/")
            body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=320x180\ncookie-low.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=9000000,RESOLUTION=1280x720\ncookie-high.m3u8\n"
            for k, v in (("Content-Type", "application/vnd.apple.mpegurl"), ("Content-Length", str(len(body))), ("Connection", "close")):
                h.send_header(k, v)
            h.end_headers()
            return h.wfile.write(body)
        if name.startswith("cookie-"):
            if "key=1" not in (h.headers.get("Cookie") or ""):
                return h.send_error(403)
            name = name[7:]
        if name in ("qualities", "low", "high"):
            kind = "application/vnd.apple.mpegurl"
            if path.count("/") > 2:   # a piece: 2 s
                data = small if name == "low" else cls.large
                n = int(path.split("/")[3][:-3]) % 20
                kind, body = "video/mp2t", data[second(data, 2 * n):second(data, 2 * n + 2)]
            elif name == "qualities":
                body = "".join(f"#EXT-X-STREAM-INF:BANDWIDTH={rate},RESOLUTION={size}\n{q}.m3u8\n" for q, rate, size in (("low", 1200000, "320x180"), ("high", 9000000, "1280x720")))
                body = ("#EXTM3U\n" + body).encode()
            else:
                n = int(time.time()) // 2
                body = (f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:{n}\n" + "".join(f"#EXTINF:2,\n/fault/{name}/{n + i}.ts\n" for i in range(5))).encode()
            return h.give(body, kind)
        parts = dict(wrap=[(cls.large, 40)], numbers=[(small[:stop], 12), (cls.other[stop:], 28)], radio=[(cls.sound, 40)])
        parts["silent-picture"] = [(small, 40)] if again else [(small[:stop], 12), (cls.without(small[stop:], 256), 28)]
        parts["no-picture"] = [(cls.without(small, 256), 40)] if again else [(small[:stop], 12), (cls.without(small[stop:], 256), 28)]
        parts["long-gop"] = [(cls.gop[second(cls.gop, 3):second(cls.gop, 23)], 20)]   # begins between two whole pictures
        late = second(small, 4)   # the second time its sound comes later than FFmpeg looks
        parts["late-sound"] = [(cls.without(small[:late], 257) + small[late:], 40)] if again else [(small[:stop], 12)]
        h.send_response(200)
        h.send_header("Content-Type", "video/mp2t")
        h.send_header("Connection", "close")
        h.end_headers()
        ahead = 0.2 if name == "late-sound" and again else 3
        for data, seconds in parts[name]:
            began, at = time.time(), 0
            while at < len(data):
                to = min(len(data), int((time.time() - began + ahead) * len(data) / seconds) // 188 * 188)
                h.wfile.write(data[at:to])
                at = to
                time.sleep(0.05)
            ahead = 0

    def setUp(self):
        super().setUp()
        self.asks.clear()

    def record(self, channel, seconds):
        """(data, the longest wait) of so many seconds."""
        c, r = self.open(f"/watch/{channel}", self.port)
        self.assertEqual(r.status, 200)
        began = last = time.time()
        data, longest = bytearray(), 0
        while time.time() - began < seconds:
            piece = r.read1(65536)
            self.assertTrue(piece, "it ended")
            longest, last = max(longest, time.time() - last), time.time()
            data += piece
        r.close(), c.close()
        return bytes(data), longest

    def pictures(self, data):
        """The seconds missing between pictures."""
        r = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=dts_time", "-of", "csv=p=0", "-"], input=data, capture_output=True)
        times = [float(x.strip(",")) for x in r.stdout.decode().split() if x.strip(",") != "N/A"]
        self.assertEqual(times, sorted(times))
        return [round(b - a - 0.04, 2) for a, b in zip(times, times[1:]) if b - a > 0.06]

    def test_nothing_is_lost_when_the_ring_starts_over(self):
        data, _ = self.record("wrap", 34)
        self.assertGreater(len(data), 2 * (16 << 20))
        self.assertEqual(self.pictures(data), [])
        self.assertFalse([i for i in range(0, len(data) - 187, 188) if data[i] != 0x47][:1])

    def test_streams_with_new_numbers(self):
        data, longest = self.record("numbers", 30)
        self.assertLess(longest, 8)
        self.assertLess(sum(self.pictures(data)), 2)
        self.assertLessEqual(self.asks.count("/fault/numbers.ts"), 3)

    def test_the_picture_stops_and_the_sound_goes_on(self):
        data, _ = self.record("silent-picture", 38)
        self.assertEqual(self.asks.count("/fault/silent-picture.ts"), 2)
        self.assertLess(sum(self.pictures(data)), 13)

    def test_a_sound_that_comes_late_is_not_lost(self):
        data, _ = self.record("late-sound", 36)
        r = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-select_streams", "a", "-show_entries", "packet=size", "-of", "csv=p=0", "-"], input=data[-188 * 6000:], capture_output=True)
        self.assertGreater(len(r.stdout.split()), 100)
        self.assertLessEqual(self.asks.count("/fault/late-sound.ts"), 3)

    def test_qualities_that_need_a_cookie(self):
        data, _ = self.record("cookie", 12)
        self.assertGreater(len(data), 1 << 20)
        self.assertNotIn("SLATE ACTIVE", (self.dir / "log").read_text().rpartition("cookie  Peer")[2])

    def test_a_slate_when_the_picture_does_not_come_back(self):
        c, r = self.open("/watch/no-picture", self.port)
        began = time.time()
        while time.time() - began < 75 and self.tuners()[0]["display_status"] != "● SLATE":
            r.read1(1 << 20)
        self.assertEqual(self.tuners()[0]["display_status"], "● SLATE")
        self.assertLess(self.asks.count("/fault/no-picture.ts"), 5)
        r.close(), c.close()

    def test_another_format_each_time_is_no_flood(self):
        h, began = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30), time.time()
        h.request("GET", "/watch/changing")
        try:
            r = h.getresponse()
            while time.time() - began < 30 and r.read1(65536):
                pass
        except OSError:
            pass
        h.close()
        self.assertLess(self.asks.count("/fault/changing.ts"), 16)

    def test_radio_is_left_alone(self):
        data, longest = self.record("radio", 30)
        self.assertEqual(self.asks.count("/fault/radio.ts"), 1)
        self.assertLess(longest, 3)

    def test_a_known_source_is_there_quickly_and_whole(self):
        """Its second time begins between two whole pictures, and FFmpeg looks at it for a second only."""
        data, longest = self.record("long-gop", 25)
        self.assertEqual(self.asks.count("/fault/long-gop.ts"), 2)
        self.assertLess(longest, 6.5)   # it can only go on with the next whole picture
        tail = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", "-"], input=data[-188 * 5000:], capture_output=True)
        self.assertEqual(sorted(set(tail.stdout.decode().split())), ["audio", "video"])

    def test_of_several_qualities_only_the_best_is_loaded(self):
        data, _ = self.record("qualities", 16)
        r = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-select_streams", "v", "-show_entries", "frame=width", "-of", "csv=p=0", "-"], input=data[:12 << 20], capture_output=True)
        self.assertEqual({x.strip(",") for x in r.stdout.decode().split()}, {"1280"})
        self.assertNotIn("SLATE ACTIVE → Default", (self.dir / "log").read_text().rpartition("qualities  Peer")[2])   # that is as wide
        self.assertGreater(len(data), 4 << 20)
        pieces = [p for p in self.asks if p.count("/") > 2]
        self.assertLess(sum("low" in p for p in pieces), 4)   # until FFmpeg has said what it is
        self.asks.clear()
        self.record("qualities", 8)   # known now
        self.assertFalse([p for p in self.asks if "low" in p])


class Watch(unittest.TestCase):
    """When _SourceWatch ends a source, and above all when not."""

    def watch(self, had_picture=False, kind="ts", video=True, tracks=0):
        import io
        from types import SimpleNamespace
        import xcstream_main as m
        self.m, self.now, self.ended = m, [100.0], []
        proc = SimpleNamespace(stdout=io.BytesIO(), kill=lambda: self.ended.append(self.now[0]))
        with self.clock():
            w = m._SourceWatch(proc, "http://h/1", kind, had_picture, tracks)
        w.known.set()
        w.has_video = video
        return w

    def clock(self):
        from unittest.mock import patch
        return patch.object(self.m.time, "monotonic", lambda: self.now[0])

    @staticmethod
    def packet(pid, start=True):
        return bytes([0x47, 0x40 * start | pid >> 8, pid & 255, 0x10]) + bytes(184)

    def play(self, w, seconds, *pids, step=0.1):
        with self.clock():
            for _ in range(int(seconds / step)):
                w.packets(b"".join(map(self.packet, pids)))
                self.now[0] = round(self.now[0] + step, 3)

    def test_sound_without_picture(self):
        w = self.watch()
        self.play(w, 20, 256, 257), self.assertFalse(self.ended)
        self.play(w, 7.5, 257), self.assertFalse(self.ended)
        self.play(w, 2, 257), self.assertEqual(w.why, "there is no picture")
        self.assertEqual(len(self.ended), 1)

    def test_pauses_and_bursts(self):
        for pause in (5, 20, 60):
            w = self.watch()
            for _ in range(4):
                self.play(w, 10, 256, 257)
                self.now[0] += pause
                self.play(w, 1, 257)   # the sound is first
            self.assertFalse(self.ended, pause)

    def test_few_pictures_and_none_at_all(self):
        w = self.watch()   # one every 9 s
        for _ in range(5):
            self.play(w, 0.1, 256, 257), self.play(w, 7, 257), self.play(w, 0.1, 256), self.play(w, 5, 257)
        self.assertFalse(self.ended)
        w = self.watch()   # one every 12 s, from the start
        for _ in range(8):
            self.play(w, 0.1, 256, 257), self.play(w, 12, 257)
        self.assertFalse(self.ended)
        w = self.watch(video=False)
        self.play(w, 60, 256), self.play(w, 60, 257), self.assertFalse(self.ended)
        w = self.watch()   # none from the start: not known to have one
        self.play(w, 60, 257), self.assertFalse(self.ended)
        w = self.watch(had_picture=True)   # opened again: it waits for a whole picture
        self.play(w, 19, 257), self.assertFalse(self.ended)
        self.play(w, 3, 257), self.assertEqual((w.why, w.pictures), ("there is no picture", 0))
        w = self.watch(video=False)
        w.note("  Stream #0:1: Video: png, rgb24(pc), 90k tbn (attached pic)"), self.assertFalse(w.has_video)

    def look(self, w, since):
        from unittest.mock import patch
        with self.clock(), patch.object(self.m.threading, "Timer") as later:
            w.look(since)
        return later.called

    def test_new_numbers(self):
        w = self.watch()
        self.play(w, 5, 256, 257)
        with self.clock():
            since = self.now[0]
        self.play(w, 3, 256, 257)   # only one more stream
        self.look(w, since), self.assertFalse(self.ended)
        since = self.now[0]
        self.now[0] += 3
        self.look(w, since), self.assertTrue(self.ended)
        w = self.watch()   # a provider that sends for 2 s and pauses for 12 s, and one more stream at the end of a part
        for _ in range(3):
            self.play(w, 2, 256, 257)
            since, self.now[0] = self.now[0], self.now[0] + 12
        self.play(w, 2, 256, 257)
        since = self.now[0]
        for later in (3, 8, 12):
            self.now[0] = since + later
            self.look(w, since), self.assertFalse(self.ended, later)
        self.play(w, 2, 256, 257), self.look(w, since), self.assertFalse(self.ended)
        since, self.now[0] = self.now[0], self.now[0] + 19
        self.look(w, since), self.assertTrue(self.ended)
        w = self.watch()   # only the sound has another one
        self.play(w, 5, 256, 257)
        since = self.now[0]
        self.play(w, 3, 256), self.look(w, since), self.assertEqual(w.why, "its streams have new numbers")
        w = self.watch()   # FFmpeg gives the last of that sound a moment later
        self.play(w, 5, 256, 257)
        since = self.now[0]
        self.play(w, 0.8, 256, 257), self.play(w, 2.2, 256), self.look(w, since), self.assertTrue(self.ended)
        w = self.watch()   # a sound with 2.8 s between its packets, and one more stream
        for _ in range(4):
            self.play(w, 0.1, 256, 257), self.play(w, 2.7, 256)
        self.play(w, 0.1, 256, 257)
        since = self.now[0]
        self.play(w, 3, 256), self.assertTrue(self.look(w, since)), self.assertFalse(self.ended)
        self.play(w, 1.3, 256), self.look(w, since), self.assertTrue(self.ended)   # it is gone
        w = self.watch()   # one long silence, and new numbers later
        self.play(w, 5, 256, 257)
        self.now[0] += 60
        self.play(w, 5, 256, 257)
        since, self.now[0] = self.now[0], self.now[0] + 31
        self.look(w, since), self.assertTrue(self.ended)
        w = self.watch()   # it never had any
        self.play(w, 5, 256)
        since = self.now[0]
        self.play(w, 3, 256), self.look(w, since), self.assertFalse(self.ended)

    def test_whole_pictures_far_apart(self):
        whole = bytes([0x47, 0x41, 0, 0x30, 7, 0x50]) + bytes(182)
        w = self.watch()
        for _ in range(3):
            with self.clock():
                w.packets(self.packet(257) + whole)
            self.play(w, 30, 256, 257)
        self.assertAlmostEqual(w.apart, 30, 0)
        for apart, waits in ((0, 20), (15, 22.5), (30, 32), (500, 32)):
            w = self.watch(had_picture=True)
            w.apart = apart
            self.play(w, waits - 1, 257), self.assertFalse(self.ended, apart)
            self.play(w, 3, 257), self.assertTrue(self.ended, apart)

    def test_a_silence_is_no_habit(self):
        w = self.watch()
        self.play(w, 20, 256, 257)
        self.now[0] += 60
        self.play(w, 20, 256, 257), self.play(w, 10, 257), self.assertTrue(self.ended)

    def test_a_sound_that_was_there_before(self):
        for tracks, mapped, missed in ((3, 2, True), (3, 3, False), (2, 3, False), (0, 1, False)):
            w = self.watch(tracks=tracks)
            for i in range(mapped):
                w.note(f"  Stream #0:{i} -> #0:{i} (copy)")
            w.note("Output #0, mpegts, to 'pipe:1':")
            self.assertEqual((w.missed, bool(self.ended)), (missed, missed))

    def test_packets_that_are_cut_anywhere(self):
        data = b"".join(self.packet(p) for p in (257, 256, 257)) + self.packet(300)[:4] + b"\x47\x41\x00" * 61 + b"x"
        for cut in range(1, 188):
            w = self.watch()
            with self.clock():
                w.packets(data[188 + 188:188 + 188 + cut]), w.packets(data[188 + 188 + cut:])   # no picture in it, and what looks like one
            self.assertEqual(w.pictures, 0, cut)

    def test_lines_are_as_without_it(self):
        w = self.watch()
        said = [b"[info] Input #0, mpegts, from 'http://h/me/word/1':\n", b"[in#0/mpegts @ 0x1] [warning] corrupt\n", b"[error] Parsed 'usable only'\n",
                b"[http @ 0x1] [error] HTTP error 404 Not Found\n", b"[error] Error opening input\n", b"plain\n"]
        self.assertEqual(list(w.lines(said)), ["[http @ 0x1] HTTP error 404 Not Found\n", "Error opening input\n", b"plain\n"])

    def test_formats_are_learned(self):
        from unittest.mock import patch
        import xcstream_main as m
        with patch.dict(m._SOURCE_KINDS, clear=True):
            self.assertEqual([m._source_kind(f"http://h/{x}") for x in ("a.ts", "a.M3U8?k=1", "a")], ["ts", "hls", "ts"])
            for kind, said, then in (("ts", "Input #0, hls, from", "hls"), ("ts", "Input #0, hls\nProgram 1", "hls, several"), ("hls", "Option http_multiple not found", "ts"), ("hls", "Input #0, hls\nProgram 1", "hls, several")):
                w = self.watch(kind=kind)
                for text in said.split("\n"):
                    w.note("  " + text if text.startswith("Program") else text)
                w.note("Stream mapping:"), w.note("Output #0, mpegts")
                self.assertEqual((m._source_kind("http://h/1"), bool(self.ended), w.read()), (then, True, b""))
            w = self.watch(kind="hls, several")   # it has the best one now
            w.note("Input #0, hls, from"), w.note("Stream mapping:")
            self.assertFalse(self.ended)

    def test_the_best_quality(self):
        import io
        from unittest.mock import patch
        import xcstream_main as m
        for text, best in (("#EXT-X-STREAM-INF:BANDWIDTH=9,RESOLUTION=1x1\na\n#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=99,BANDWIDTH=5,RESOLUTION=2x2\n/b?k=1\n", "http://cdn/b?k=1"),
                           ("#EXT-X-STREAM-INF:BANDWIDTH=9\r\nx/a\r\n#EXT-X-STREAM-INF:BANDWIDTH=10\r\nx/b\r\n", "http://cdn/p/x/b"), ("#EXTINF:2,\na\n", "http://h/m"),
                           ('#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="s"\n#EXT-X-STREAM-INF:BANDWIDTH=9\na\n', "http://h/m")):
            answer = io.BytesIO(("#EXTM3U\n" + text).encode())
            answer.geturl = lambda: "http://cdn/p/m"
            with patch.object(m.urllib.request, "urlopen", return_value=answer):
                self.assertEqual(m._best_quality("http://h/m", ""), best)
        with patch.dict(m._NOT_ALONE, {"http://h/m": time.monotonic() + 60}), patch.object(m.urllib.request, "urlopen", side_effect=AssertionError):
            self.assertEqual(m._best_quality("http://h/m", ""), "http://h/m")
        with patch.object(m.urllib.request, "urlopen", side_effect=OSError):
            self.assertEqual(m._best_quality("http://h/m", ""), "http://h/m")


class SmallFixes(unittest.TestCase):
    def test_ipv6(self):
        import socket
        import threading
        import xcstream_main as m
        from unittest.mock import patch
        self.assertEqual([m._valid_host_token(x) for x in ("::", "::1", "[fd00::5]", "1.2.3.4", "a:b", "::1/64", "1:80")], [True] * 4 + [False] * 3)
        with patch.object(m, "CFG", m.Config(server_host="::1"), create=True):
            self.assertEqual(m._url_host_token(m._resolved_public_host_raw()), "[::1]")
        try:
            socket.create_server(("::1", 0), family=socket.AF_INET6).close()
        except OSError:
            self.skipTest("no IPv6 here")
        seen = []
        class Handler(m.XCstreamProxyHandler):
            def handle(self):
                seen.append(self.client_address[0])
        for host, asked in (("::1", ["::1"]), ("::", ["::1", "127.0.0.1"])):
            self.assertEqual(m._listener_binding_error(host, (0,)), "")
            with m._QuietServer((host, 0), Handler) as server:
                for address in asked:
                    threading.Thread(target=server.handle_request, daemon=True).start()
                    with socket.create_connection((address, server.server_port), 5) as c:
                        c.recv(1)
        self.assertEqual(seen, ["::1", "::1", "127.0.0.1"])

    def test_the_start_does_not_wait_for_dns(self):
        import xcstream_main as m
        from unittest.mock import patch
        with patch("socket.getfqdn", side_effect=AssertionError("asked")), m._QuietServer(("127.0.0.1", 0), m.XCstreamProxyHandler) as server:
            self.assertEqual(server.server_port, server.socket.getsockname()[1])

    def test_recovery_goes_by_the_first_audio_track(self):
        """A second one that is silent must not hold up the change to a new connection."""
        from xcstream.publication_timeline import PublicationTimeline
        def packet(pid, payload, start=True, count=0):
            return bytes([0x47, 0x40 * start | pid >> 8, pid & 255, 0x10 | count]) + payload + b"\xff" * (184 - len(payload))
        def pes(pid, pts, kind, clock=False):
            field = bytes([0x21 | pts >> 29 & 14, pts >> 22 & 255, pts >> 14 & 254 | 1, pts >> 7 & 255, pts << 1 & 254 | 1])
            body = b"\0\0\1" + bytes([kind, 0, 0, 0x80, 0x80, 5]) + field
            if not clock:
                return packet(pid, body)
            pcr = bytes([7, 0x10, pts >> 25 & 255, pts >> 17 & 255, pts >> 9 & 255, pts >> 1 & 255, (pts & 1) << 7 | 0x7e, 0])
            return bytes([0x47, 0x40 | pid >> 8, pid & 255, 0x30]) + pcr + body + b"\xff" * (176 - len(body))
        pat = packet(0, bytes([0, 0, 0xb0, 13, 0, 1, 0xc1, 0, 0, 0, 1, 0xf0, 0]) + b"\0" * 4)
        streams = b"".join(bytes([kind, 0xe1, low, 0xf0, 0]) for kind, low in ((0x1b, 0), (0x81, 1), (0x81, 2)))
        pmt = packet(4096, bytes([0, 2, 0xb0, 13 + len(streams), 0, 1, 0xc1, 0, 0, 0xe1, 0, 0xf0, 0]) + streams + b"\0" * 4)
        t = PublicationTimeline()
        for generation in (0, 1):
            if generation:
                t.begin_generation(1)
            out = t.feed(generation, pat + pmt + pes(256, 9000, 0xe0, True) + pes(257, 9000, 0xbd))
            self.assertEqual(len(out), 188 * 4, generation)
            t.commit(generation)
        self.assertGreater(t.last_boundary["shift_90khz"], 0)

    def test_m3u_quotes_and_commas(self):
        import xcstream_main as m
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "a.m3u"
            path.write_text("#EXTM3U\n#EXTINF:-1 tvg-id='a,b' tvg-name=\"Bob's\" group-title='Films, \"Best\"',Bob's, the Show\nhttp://h/1\n"
                            "#EXTINF:-1,Plain, with \"quotes, too\"\nhttp://h/2\n")
            first, second = m.load_m3u(str(path)).values()
        self.assertEqual((first["tvg_id"], first["raw_attrs"]["tvg-name"], first["name"]), ("a,b", "Bob's", "Bob's, the Show"))
        self.assertNotIn('"', first["group"])
        self.assertEqual(second["name"], 'Plain, with "quotes, too"')

    def test_a_lineup_without_any_address_is_refused(self):
        import xcstream_main as m
        from unittest.mock import patch
        from xcstream import input_sources as inputs
        good = b"#EXTM3U\n#EXTINF:-1,One\nhttp://h/1.ts\n"
        junk = b"#EXTM3U\n#EXTINF:-1,Account expired\nAccount expired\n"
        cfg = m.Config(live_source="m3u", m3u_path="http://h/l.m3u")
        with tempfile.TemporaryDirectory() as d, patch.object(m, "CFG", cfg, create=True), patch.object(m, "APP_DATA_DIR", Path(d)), \
                patch.object(inputs, "SOURCE_INTERVAL", 0), patch.object(inputs, "download") as fetch, \
                patch.dict(inputs._FAILED, clear=True), patch.dict(inputs._FETCHED, clear=True):
            def refresh(data):
                fetch.return_value = data
                inputs._FAILED.clear()
                failures = []
                path, parsed = m._resolve_runtime_input("m3u", failures.append)
                return [e["url"] for e in m._load_resolved_lineup(path, parsed).values()], len(failures)
            self.assertEqual(refresh(good), (["http://h/1.ts"], 0))
            self.assertEqual(refresh(junk), (["http://h/1.ts"], 1))
            self.assertEqual(refresh(good + junk[8:]), (["http://h/1.ts", "Account expired"], 0))
            for url in ("rtsp://h/1", "udp://@239.0.0.1:1234", "HTTP://h/a b.ts|User-Agent=x", "/films/a b.ts", "C:\\films\\a.ts", "file:/films/a.ts"):
                self.assertEqual(refresh(b"#EXTM3U\n#EXTINF:-1,One\n" + url.encode() + b"\n"), ([url], 0))
            fetch.return_value = junk
            with self.assertRaisesRegex(ValueError, "no usable Live TV channels"):
                m._verify_setup_source(cfg)
            fetch.return_value = good + junk[8:]
            m._verify_setup_source(cfg)

    def test_groups_in_a_line_of_their_own(self):
        import xcstream_main as m
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "a.m3u"
            path.write_text("#EXTM3U\n#EXTINF:-1,A\n#EXTGRP:News\nhttp://h/1\n#EXTINF:-1 group-title=\"Own\",B\n#EXTGRP:News\nhttp://h/2\n")
            self.assertEqual([(e["group"], e["raw_attrs"]["group-title"]) for e in m.load_m3u(str(path)).values()], [("News", "News"), ("Own", "Own")])

    def test_a_provider_that_refuses_is_asked_less_and_less(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from xcstream import input_sources as inputs
        cfg = SimpleNamespace(standard_m3u_enabled=True, hdhomerun_enabled=False, live_source="xtream", m3u_path="", epg_poll_interval=120,
                              xtream_server="http://h", xtream_username="me", xtream_password="word")
        now = [1000.0]
        with tempfile.TemporaryDirectory() as d, patch.object(inputs, "download", return_value=b'{"user_info": {"auth": 0}}') as fetch, \
                patch.object(inputs.time, "monotonic", lambda: now[0]), patch.dict(inputs._FAILED, clear=True), patch.dict(inputs._FETCHED, clear=True):
            for _ in range(720):   # a day
                with self.assertRaises(ValueError):
                    inputs.resolve_input(cfg, "m3u", d, lambda path: "lineup", reuse_validated=True)
                now[0] += 120
        self.assertLess(fetch.call_count, 60)

    def test_a_bad_download_does_not_stay_in_memory(self):
        import gc, tracemalloc
        from types import SimpleNamespace
        from unittest.mock import patch
        from xcstream import input_sources as inputs
        cfg = SimpleNamespace(m3u_path="", xmltv_path="http://h/guide.xml", epg_source="xmltv", epg_poll_interval=120)
        now = [1000.0]
        def bad(path):
            raise ValueError("cut off")
        with tempfile.TemporaryDirectory() as d, patch.object(inputs, "download", side_effect=lambda *a, **k: b"x" * 5_000_000), \
                patch.object(inputs.time, "monotonic", lambda: now[0]), patch.dict(inputs._FAILED, clear=True), patch.dict(inputs._FETCHED, clear=True):
            tracemalloc.start()
            try:
                for _ in range(40):
                    with self.assertRaises(ValueError):
                        inputs.resolve_input(cfg, "xml", d, bad, reuse_validated=True)
                    now[0] += 120
                gc.collect()
                self.assertLess(tracemalloc.get_traced_memory()[0], 1_000_000)
            finally:
                tracemalloc.stop()

    def test_a_warning_when_the_account_allows_less(self):
        import xcstream_main as m
        from unittest.mock import patch
        with patch.object(m, "CFG", m.Config(available_tuners=5), create=True), patch.object(m, "log") as log:
            for allowed, said in ((0, 0), (5, 0), (2, 1)):
                log.reset_mock()
                m._report_catalog_counts(dict(catalog_counts=(0, 0, 0), connections=allowed), None)
                self.assertEqual(log.call_count, said, allowed)

    def test_direct_names_in_any_language(self):
        from email.message import Message
        from xcstream.direct import source_from_headers
        for name in ("Café Télé", "日本のテレビ", "Plain"):
            h = Message()
            h["XCstream-Source"] = "http://h/1.ts"
            h["XCstream-Name"] = name.encode().decode("latin-1")   # as http.server reads it
            self.assertEqual(source_from_headers(h).name, name)

    def test_settings_from_the_environment(self):
        import xcstream_main as m
        from unittest.mock import patch
        with patch.dict(os.environ, XC_HDHOMERUN_ENABLED="true", XC_UPSTREAM_USER_AGENT="Agent", XC_XMLTV_PATH="/guide.xml", XC_EPG_POLL_INTERVAL="900"):
            c = m.Config.load("/nothing/here.json")
        self.assertEqual((c.hdhomerun_enabled, c.upstream_user_agent, c.xmltv_path, c.epg_poll_interval), (True, "Agent", "/guide.xml", 900))
        self.assertEqual(c.epg_parse_deadline, 300)

    def test_ffmpeg_of_another_xcstream_is_left_alone(self):
        import xcstream_main as m
        from types import SimpleNamespace
        def process(parent):
            return SimpleNamespace(parent=lambda: parent)
        def parent(pid, *command):
            return SimpleNamespace(pid=pid, cmdline=lambda: list(command))
        self.assertTrue(m._has_other_owner(process(parent(9, "/data/XCstream-0.10.0-linux-amd64", "--config", "x"))))
        self.assertTrue(m._has_other_owner(process(parent(9, "python3", "/app/xcstream_main.py"))))
        for p in (None, parent(1, "/sbin/init"), parent(1, "/bin/bash", "/usr/local/bin/xc-entrypoint"), parent(os.getpid(), "xcstream_main.py")):
            self.assertFalse(m._has_other_owner(process(p)))

    def test_a_guide_is_not_downloaded_every_two_minutes(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from xcstream import input_sources as inputs
        cfg = SimpleNamespace(m3u_path="", xmltv_path="http://h/guide.xml", epg_source="xmltv", epg_poll_interval=120)
        with tempfile.TemporaryDirectory() as d, patch.object(inputs, "download", return_value=b"<tv/>") as fetch:
            ask = lambda: inputs.resolve_input(cfg, "xml", d, lambda path: "guide", reuse_validated=True)
            for _ in range(3):
                ask()
            self.assertEqual(fetch.call_count, 1)
            fetch.side_effect = OSError("away")
            next(iter((Path(d) / "inputs").iterdir())).write_text("<tv><!-- another --></tv>")   # so it has to be downloaded again
            ask()   # what was there stays, and the provider is asked again in the next cycle
            began = time.monotonic()
            with patch.object(inputs.time, "monotonic", lambda: began + 120):
                ask()
            self.assertEqual(fetch.call_count, 3)
            fetch.side_effect, cfg.epg_poll_interval = None, 300   # set by the user, so it counts
            ask()
            self.assertEqual(fetch.call_count, 4)


if __name__ == "__main__":
    unittest.main()
