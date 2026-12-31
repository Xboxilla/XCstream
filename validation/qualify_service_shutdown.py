"""Native Linux service/signal gate. Isolated namespace and owned loopback only.

Run inside the build container, never against production. Six real launches:
idle, /watch and /direct, each with SIGINT and SIGTERM. Optional --binary tests
the frozen executable instead of the source. No health thresholds are patched.
"""
import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import psutil

ROOT = Path(__file__).resolve().parents[1]

def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); return sock.getsockname()[1]

def fetch(p, path):
    connection = http.client.HTTPConnection('127.0.0.1', p, timeout=2)
    try:
        connection.request('GET', path); response = connection.getresponse()
        body = response.read(); return response.status, body
    finally: connection.close()

def wait(fn, timeout=75):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            result = fn()
            if result: return result
        except (OSError, http.client.HTTPException): pass
        time.sleep(.1)
    raise AssertionError('service qualification deadline')

def qualify(binary=None, repeat_signal=False):
    if sys.platform != 'linux': raise RuntimeError('Native Linux qualification required')
    ffmpeg = os.environ.get('XC_TEST_FFMPEG', '/usr/lib/jellyfin-ffmpeg/ffmpeg')
    ffprobe = os.environ.get('XC_TEST_FFPROBE', '/usr/lib/jellyfin-ffmpeg/ffprobe')
    results = []
    with tempfile.TemporaryDirectory(prefix='xcstream-service-gate-') as directory:
        root = Path(directory); fixture = root / 'source.ts'
        subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
            'testsrc2=size=320x180:rate=25', '-f', 'lavfi', '-i', 'sine=sample_rate=48000',
            '-t', '30', '-c:v', 'libx264', '-preset', 'ultrafast', '-bf', '0',
            '-c:a', 'aac', '-f', 'mpegts', str(fixture)], check=True, timeout=45)
        payload = fixture.read_bytes()
        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                self.send_response(200); self.send_header('Content-Type', 'video/mp2t'); self.end_headers()
                try:
                    while True:
                        for start in range(0, len(payload), 188 * 64):
                            chunk = payload[start:start + 188 * 64]
                            self.wfile.write(chunk); self.wfile.flush()
                            time.sleep(30 * len(chunk) / len(payload))
                except (BrokenPipeError, ConnectionResetError): pass
        provider = ThreadingHTTPServer(('127.0.0.1', 0), Provider); provider.daemon_threads = True
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        source = f'http://127.0.0.1:{provider.server_port}/source.ts'
        try:
            for mode in ('idle', 'watch', 'direct'):
                for signum in (signal.SIGINT, signal.SIGTERM):
                    case = root / f'{mode}-{signum}'; case.mkdir()
                    proxy, dashboard = port(), port()
                    lineup = case / 'lineup.m3u'
                    lineup.write_text('#EXTM3U\n#EXTINF:-1 tvg-chno="1" tvg-id="test",Owned Test\n' + source + '\n')
                    config = dict(direct_enabled=True, m3u_path=str(lineup) if mode == 'watch' else '',
                        server_host='127.0.0.1', proxy_port=proxy, dashboard_port=dashboard,
                        available_tuners=1, buffer_dir=str(case / 'buffer'), use_ramdisk=False,
                        log_file=str(case / 'XCstream.log'))
                    path = case / 'XCstream.json'; path.write_text(json.dumps(config))
                    env = {k:v for k,v in os.environ.items() if not k.startswith(('XC_', '_PYI', 'PYINSTALLER'))}
                    env['XDG_RUNTIME_DIR'] = str(case / 'instance'); env['TERM'] = 'dumb'
                    env['XDG_DATA_HOME'] = str(case / 'data')
                    command = [str(binary)] if binary else [sys.executable, str(ROOT / 'xcstream_main.py')]
                    output = case / 'console.txt'; connection = None; owned = []
                    with output.open('wb') as log:
                        process = subprocess.Popen(command + ['--headless', '--config', str(path),
                            '--ffmpeg-path', ffmpeg, '--ffprobe-path', ffprobe], env=env,
                            stdin=subprocess.DEVNULL, stdout=log, stderr=log)
                        try:
                            def ready():
                                if process.poll() is not None:
                                    raise AssertionError(output.read_text(errors='replace'))
                                return fetch(dashboard, '/api/status.json')[0] == 200
                            wait(ready)
                            if mode != 'idle':
                                connection = http.client.HTTPConnection('127.0.0.1', proxy, timeout=60)
                                connection.request('GET', '/direct' if mode == 'direct' else '/watch/1',
                                    headers={'XCstream-Source':source, 'XCstream-Name':'Owned Test'} if mode == 'direct' else {})
                                response = connection.getresponse()
                                assert response.status == 200, response.status
                                assert response.getheader('Content-Type') == 'video/mp2t'
                                assert len(response.read(188 * 64)) == 188 * 64
                                owned = psutil.Process(process.pid).children(recursive=True)
                                assert any('ffmpeg' in p.name().lower() for p in owned), 'no active media process'
                            started = time.monotonic(); process.send_signal(signum)
                            if repeat_signal:
                                time.sleep(.03)
                                if process.poll() is None:
                                    try: process.send_signal(signum)
                                    except ProcessLookupError: pass
                            rc = process.wait(timeout=30); elapsed = time.monotonic() - started
                            assert rc == 128 + int(signum), (mode, signum, rc)
                            text = output.read_text(errors='replace')
                            assert 'Traceback (most recent call last)' not in text, text
                            for forbidden in ('Exception ignored in atexit', 'SystemExit:',
                                              'Failed to execute script', '/playlist.m3u', '/epg.xml'):
                                assert forbidden not in text, text
                                if forbidden not in ('/playlist.m3u', '/epg.xml'):
                                    assert forbidden not in (case / 'XCstream.log').read_text(errors='replace'), forbidden
                            disk_log = (case / 'XCstream.log').read_text(errors='replace')
                            assert 'Proxy     →' in disk_log and 'Dashboard →' in disk_log
                            # The retired product-specific dashboard banner is
                            # absent; Direct playback is exercised above.
                            assert 'KMS       →' not in disk_log
                            assert ('M3U       →' in disk_log) == (mode == 'watch')
                            assert 'EPG XML   →' not in disk_log
                            assert 'ffprobe →' in disk_log and 'FFprobe' not in disk_log
                            assert 'Default Slate READY →' in disk_log
                            assert 'exceeded' not in text, text
                            for p in owned:
                                try: assert not p.is_running() or p.status() == psutil.STATUS_ZOMBIE, ('orphan', p.pid)
                                except psutil.NoSuchProcess: pass
                            for p in (proxy, dashboard):
                                with socket.socket() as probe:
                                    probe.settimeout(.5); assert probe.connect_ex(('127.0.0.1', p)) != 0, 'listener still open'
                            record = dict(mode=mode, signal=signal.Signals(signum).name, exit_status=rc,
                                          shutdown_seconds=round(elapsed, 3), owned_children_reaped=len(owned),
                                          repeated_signal=repeat_signal)
                            results.append(record); print(json.dumps(record), flush=True)
                        finally:
                            if connection: connection.close()
                            if process.poll() is None:
                                process.terminate()
                                try: process.wait(timeout=30)
                                except subprocess.TimeoutExpired:
                                    process.kill(); process.wait()
                                    raise AssertionError('Emergency SIGKILL required: qualification FAILED')
            # The six repeated starts also prove the instance lock can be reacquired.
        finally: provider.shutdown(); provider.server_close()
    return results

if __name__ == '__main__':
    parser = argparse.ArgumentParser(); parser.add_argument('--binary', type=Path)
    parser.add_argument('--repeat-signal', action='store_true')
    args = parser.parse_args(); records = qualify(args.binary, args.repeat_signal)
    print('Passed:', len(records)); print('Failed: 0'); print('Skipped: 0')
