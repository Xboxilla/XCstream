"""A made-up provider, and the real program with it, for tests.

One headless XCstream for each class. The provider notes every connection, and which are open at once."""
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
FILE = bytes(range(256)) * 40000   # 10 MB
FFMPEG = shutil.which("ffmpeg")
XMLTV = """<?xml version="1.0"?><tv><channel id="news"><display-name>News</display-name></channel>
<programme start="20200101000000 +0000" stop="20380101000000 +0000" channel="news"><title>The Show</title></programme></tv>"""


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


def closed(connection):
    try:
        return bool(select.select([connection], [], [], 0)[0]) and not connection.recv(1, socket.MSG_PEEK)
    except (OSError, ValueError):
        return True


class Provider(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, live):
        super().__init__(("127.0.0.1", 0), Answer)
        self.live, self.lock, self.asked, self.now, self.most = live, threading.Lock(), [], {}, {}
        self.open = []
        self.overlaps = 0   # live and catch-up of one channel at once
        self.drop = threading.Event()   # ends live connections
        self.moved = threading.Event()  # another address for one channel
        self.large = threading.Event()  # files are six times as large
        self.away = threading.Event()   # refuses them
        self.recording = None           # what catch-up gives instead of FILE
        self.here = "http://127.0.0.1:%d" % self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, *a):
        pass

    def m3u(self):
        rows = [("News, Local", "News", f"{self.here}/live/me/word/71.ts", 'tvg-id="news" catchup="xc" catchup-days="3"'),
                ("Sport", "Sport, Live", f"{self.here}/live/me/word/5.ts", 'tvg-id="sport" tvg-chno="9"'),
                ("Files", "Sport, Live", f"{self.here}/live/me/word/12.ts", 'tvg-id="files"'), ("Closed", "Sport, Live", f"{self.here}/live/me/word/13.ts", 'tvg-id="closed"'),
                ("Named HLS", "Sport, Live", f"{self.here}/live/me/word/14.m3u8", 'tvg-id="named-hls"'),
                ("The Film", "Films", f"{self.here}/movie/me/word/9.mp4", "")]
        if self.moved.is_set():
            rows[2] = *rows[2][:2], f"{self.here}/live/me/word/912.ts", rows[2][3]
        return "#EXTM3U\n" + "".join(f'#EXTINF:-1 {more} group-title="{group}",{name}\n{url}\n' for name, group, url, more in rows)


class Answer(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def give(self, data, kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_GET(self):
        p, path = self.server, self.path.split("?")[0]
        if path == "/list.m3u":
            return self.give(p.m3u().encode(), "audio/x-mpegurl")
        if path == "/xmltv.php":
            return self.give(XMLTV.encode(), "application/xml")
        if path == "/player_api.php":
            action = (re.search(r"action=(\w+)", self.path) or [0, ""])[1]
            return self.give(json.dumps({
                "": {"user_info": {"auth": 1, "status": "Active", "username": "me", "password": "word"}, "server_info": {"timezone": "UTC", "url": "provider"}},
                "get_live_categories": [{"category_id": "51", "category_name": "News"}, {"category_id": "5", "category_name": "Sport, Live"}],
                "get_live_streams": [{"num": 101, "stream_id": 71, "name": "News, Local", "category_id": "51", "epg_channel_id": "news", "tv_archive": 1, "tv_archive_duration": "3", "stream_icon": "http://logos/me-tv.png"},
                                     {"stream_id": 5, "name": "Sport", "category_id": "5", "epg_channel_id": "sport"},
                                     *({"stream_id": n, "name": name, "category_id": "5"} for n, name in ((12, "Files"), (13, "Closed")))],
                "get_vod_streams": [{"stream_id": 9, "name": "The Film", "container_extension": "mp4", "stream_icon": f"{p.here}/images/me/word/9.jpg", "cover": "http:\\/\\/logos\\/9.png", "direct_source": f"{p.here}/movie/me/word/9.mp4"}],
                "get_vod_info": {"movie_data": {"name": "The Film"}},
            }.get(action, [])).encode())
        with p.lock:
            p.asked.append(self.path)
            p.now[path] = p.now.get(path, 0) + 1
            # Those the other side has closed do not count, though this one may notice only when it writes.
            p.open = [(x, c) for x, c in p.open if not closed(c)] + [(path, self.connection)]
            p.most[path] = max(p.most.get(path, 0), sum(x == path for x, _ in p.open))
            p.overlaps += sum(x.endswith("/71.ts") for x, _ in p.open) > 1
        try:
            if path.startswith("/fault/"):   # see Faults in test_fixes.py
                self.server.fault(self, path)
            else:
                self.stream(path)
        except OSError:
            pass
        finally:
            self.close_connection = True
            with p.lock:
                p.now[path] -= 1
                p.open = [(x, c) for x, c in p.open if c is not self.connection]

    def stream(self, path):
        if path.startswith("/live/") and self.server.away.is_set():
            return self.send_error(503)
        if path.startswith("/live/"):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Connection", "close")
            self.end_headers()
            began, at, data = time.time(), 0, self.server.live
            if path.endswith("/5.ts"):   # its second audio track is announced, and never comes
                data = b"".join(data[i:i + 188] for i in range(0, len(data), 188) if (data[i + 1] & 31) << 8 | data[i + 2] != 258)
            if path.endswith(".m3u8"):
                path = path[:-5]
            if path.endswith("/12.ts") and self.server.moved.is_set():
                return
            if path.endswith("/12.ts"):
                data = data[:len(data) * 17 // 60 // 188 * 188]
            if path.endswith("/13.ts"):
                return self.wfile.write(b"stream unavailable")
            rate = len(self.server.live) / 60
            while at < len(data) and not self.server.drop.is_set():
                to = min(len(data), int((time.time() - began + 3) * rate) // 188 * 188)
                self.wfile.write(data[at:to])
                at = to
                time.sleep(0.1)
            return
        file = self.server.recording if self.server.recording and path.startswith("/timeshift/") else FILE
        m, size = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or ""), len(file) * (6 if self.server.large.is_set() else 1)
        a, b = (int(m[1]), min(int(m[2] or size - 1), size - 1)) if m else (0, size - 1)
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(b - a + 1))
        if m:
            self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        self.end_headers()
        while a <= b:
            at = a % len(file)
            a += self.wfile.write(file[at:min(at + b + 1 - a, at + 65536)])


@unittest.skipUnless(FFMPEG, "needs FFmpeg")
class Program:
    TUNERS = 2
    RUN = [sys.executable, "-B", str(ROOT / "xcstream_main.py")]
    ENV = {}
    READY = "/epg.xml"   # what answers when it is up

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="xcstream-players-")).resolve()   # on a Mac it has two names
        live = subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25", "-f", "lavfi", "-i", "sine=r=48000",
                               "-f", "lavfi", "-i", "sine=f=880:r=48000", "-map", "0:v", "-map", "1:a", "-map", "2:a", "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=spa",
                               "-t", "60", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-pix_fmt", "yuv420p", "-b:v", "1M", "-minrate", "1M", "-maxrate", "1M",
                               "-bufsize", "1M", "-nal-hrd", "cbr", "-c:a", "aac", "-f", "mpegts", "pipe:1"], capture_output=True, check=True).stdout
        cls.provider, cls.port, cls.web = Provider(live), free_port(), free_port()
        config, env = cls.dir / "XCstream.json", {"HOME": str(cls.dir), "PATH": os.environ["PATH"], "TMPDIR": str(cls.dir), "LANG": "C.UTF-8"}
        subprocess.run([*cls.RUN, "--generate-config", str(config)], env=env, check=True, capture_output=True)
        d = json.loads(config.read_text())
        d.update(proxy_port=cls.port, dashboard_port=cls.web, available_tuners=cls.TUNERS, buffer_dir=str(cls.dir / "buffer"), log_file=str(cls.dir / "log"),
                 ffmpeg_path=FFMPEG, ffprobe_path=shutil.which("ffprobe"), min_serve_bytes=65536, hdhomerun_enabled=True, **cls.source())
        config.write_text(json.dumps(d))
        cls.start()

    @classmethod
    def start(cls, again=True):
        env = {"HOME": str(cls.dir), "PATH": os.environ["PATH"], "TMPDIR": str(cls.dir), "LANG": "C.UTF-8", "TZ": "UTC", "XC_PLAYER_PASSWORD": "any", **cls.ENV}
        cls.program = subprocess.Popen([*cls.RUN, "--headless", "--config", str(cls.dir / "XCstream.json")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        log = cls.dir / "log"
        for _ in range(300):
            try:
                if cls.get(cls.READY)[0] == 200 and cls.program.poll() is None:   # else another test's program answers at this port
                    return
            except OSError:
                pass
            if again and cls.program.poll() is not None:   # another test took a port between free_port() and here
                config = cls.dir / "XCstream.json"
                cls.port, cls.web = free_port(), free_port()
                config.write_text(json.dumps(dict(json.loads(config.read_text()), proxy_port=cls.port, dashboard_port=cls.web)))
                return cls.start(again=False)
            time.sleep(0.2)
        raise RuntimeError(f"ended with {cls.program.poll()}: " + (log.read_text()[-2000:] if log.exists() else "no log"))

    @classmethod
    def tearDownClass(cls):
        cls.program.terminate()
        try:
            cls.program.wait(30)
        finally:
            cls.program.kill()
            cls.provider.shutdown()
            cls.provider.server_close()
            shutil.rmtree(cls.dir, ignore_errors=True)

    @classmethod
    def open(cls, path, port=None, method="GET", body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", port or cls.web, timeout=30)
        c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
        return c, c.getresponse()

    @classmethod
    def get(cls, path, port=None, method="GET", body=None, **headers):
        c, r = cls.open(path, port, method, body, **headers)
        try:
            return r.status, r.read(), r.headers
        finally:
            c.close()

    def tuners(self):
        return [t for t in json.loads(self.get("/api/status.json")[1])["tuners"] if t["status"] not in ("IDLE", "DEAD")]

    def still_open(self):
        """What the provider sends now."""
        with self.provider.lock:
            return [path for path, c in self.provider.open if not closed(c)]

    def until(self, what, seconds=15):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end, self.tuners())
            time.sleep(0.1)

    def setUp(self):
        self.until(lambda: not self.tuners())
        with self.provider.lock:
            self.provider.asked.clear()
            self.provider.most.clear()
            self.provider.overlaps = 0
