"""Real interactive source/frozen setup gate, isolated native Linux only.

PTY stdin exercises automatic first-run detection. No production config,
listeners or buffers are used. All three integrations pause before launch;
setup cancellation and explicit --setup also run through the real entrypoint.
"""
import argparse
import errno
import fcntl
import http.client
import json
import os
from pathlib import Path
import pty
import re
import select
import signal
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import termios
import time

ROOT = Path(__file__).resolve().parents[1]
SOURCE_NAME = 'xcstream_main.py'


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); return sock.getsockname()[1]


class Session:
    def __init__(self, root, binary, explicit=False, saved=False, missing_tools=False, *, terminal='dumb', columns=80):
        self.path = root / 'XCstream.json'
        # First-run no longer asks network questions. Default ports are safe
        # inside this dedicated Linux container; explicit setup retains its
        # saved isolated ports. Each case fully exits before the next begins.
        self.proxy, self.dashboard = (port(), port()) if saved else (5004, 5005)
        self.lineup = root / 'lineup.m3u'; self.lineup.write_text('#EXTM3U\n#EXTINF:-1,Example\nhttp://example.invalid/fixture.ts\n')
        self.buffer = root / 'buffer'; self.text = ''; self.cursor = 0
        if saved:
            self.path.write_text(json.dumps(dict(direct_enabled=True,
                m3u_path='', server_host='127.0.0.1', proxy_port=self.proxy,
                dashboard_port=self.dashboard, available_tuners=1,
                buffer_dir=str(self.buffer), use_ramdisk=False)))
        self.old = self.path.read_bytes() if self.path.exists() else None
        env = {k:v for k,v in os.environ.items() if not k.startswith(('XC_', '_PYI', 'PYINSTALLER'))}
        env.update(TERM='dumb', NO_COLOR='1', XDG_RUNTIME_DIR=str(root / 'instance'), XDG_DATA_HOME=str(root / 'data'),
                   XC_LOG_FILE=str(root / 'XCstream.log'), XC_BUFFER_DIR=str(self.buffer))
        env['TERM'] = terminal
        if terminal != 'dumb': env.pop('NO_COLOR', None)
        for key in ('LINES', 'COLUMNS'): env.pop(key, None)
        if missing_tools:
            install = root / 'install'; install.mkdir()
            if binary:
                copied = install / binary.name; shutil.copy2(binary.resolve(), copied)
                if (binary.resolve().parent / '_internal').is_dir():
                    shutil.copytree(binary.resolve().parent / '_internal', install / '_internal')
                command = [str(copied)]
                # This case deliberately tests absent automatic tools. The
                # frozen copy has no adjacent bin; don't rediscover the build
                # runner's tools through PATH. Explicit repair uses absolute
                # qualified paths below. No application behavior is patched.
                if Path('/usr/lib/jellyfin-ffmpeg/ffmpeg').exists():
                    raise RuntimeError('Frozen missing-tools fixture requires an isolated runner without system Jellyfin tools')
                env['PATH'] = ''
            else:
                copied = install / SOURCE_NAME; shutil.copy2(ROOT / copied.name, copied)
                shutil.copytree(ROOT / 'xcstream', install / 'xcstream')
                # Source-only missing-tool fixture: hide automatic candidates,
                # not the explicit field-local repair paths. Installed/PATH
                # discovery is now intentional, so an empty bin alone is not
                # evidence that media tools are unavailable on this machine.
                command = [sys.executable, '-c',
                    "import sys,runpy;sys.path.insert(0,sys.argv[1]);"
                    "import xcstream.media_tools as tools;"
                    "original=tools.discover_pair;tools.discover_pair=lambda entry,explicit=None,**kw: original(entry,explicit,**kw) if explicit is not None else (_ for _ in ()).throw(ValueError('No automatic test tools'));"
                    "entry=sys.argv[2];sys.argv=sys.argv[2:];runpy.run_path(entry,run_name='__main__')",
                    str(install), str(copied)]
        else:
            command = [str(binary.resolve())] if binary else [sys.executable, str(ROOT / SOURCE_NAME)]
        command += ['--config', str(self.path)]
        if not missing_tools: command += ['--ffmpeg-path',
                    os.environ.get('XC_TEST_FFMPEG', '/usr/lib/jellyfin-ffmpeg/ffmpeg'),
                    '--ffprobe-path', os.environ.get('XC_TEST_FFPROBE', '/usr/lib/jellyfin-ffmpeg/ffprobe')]
        if explicit: command.append('--setup')
        self.master, slave = pty.openpty()
        termios.tcsetwinsize(slave, (24, columns))
        self.original_terminal = termios.tcgetattr(slave)
        try:
            self.process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave,
                cwd=root, env=env, start_new_session=True,
                preexec_fn=lambda:fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        finally: os.close(slave)

    def read(self, timeout=.1):
        if select.select([self.master], [], [], timeout)[0]:
            try: data = os.read(self.master, 65536)
            except OSError as exc:
                if exc.errno != errno.EIO: raise
                return
            self.text += data.decode('utf-8', errors='replace').replace('\r', '')

    def protected_keys(self):
        # Real terminal keyboard input, not direct process signals. Ctrl+U
        # clears the harmless input characters before the next menu answer.
        os.write(self.master, b'\x1a\x14\x1c\x13\x11\x04\x15')
        self.read(.2)
        assert self.process.poll() is None, self.text
        current = termios.tcgetattr(self.master)
        assert not current[0] & (termios.IXON | termios.IXOFF)
        for name in ('VSUSP', 'VQUIT', 'VSTATUS', 'VEOF'):
            if hasattr(termios, name):
                assert current[6][getattr(termios, name)] == bytes([os.fpathconf(self.master, 'PC_VDISABLE')]), (name, current[6], self.text)

    def expect(self, phrase, timeout=75):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = self.text.find(phrase, self.cursor)
            if found != -1:
                self.cursor = found + len(phrase); return
            if self.process.poll() is not None:
                self.read(0); raise AssertionError(self.text)
            self.read()
        raise AssertionError(f'Missing {phrase!r}: {self.text}')

    def finish(self, status):
        deadline = time.monotonic() + 30
        while self.process.poll() is None:
            self.read(.05)  # Drain editor redisplay while the child is exiting.
            if time.monotonic() > deadline: raise AssertionError('Setup exit deadline: '+self.text)
        while select.select([self.master], [], [], 0)[0]:
            old = len(self.text); self.read(0)
            if len(self.text) == old: break
        assert self.process.returncode == status, (self.process.returncode, self.text)
        assert termios.tcgetattr(self.master) == self.original_terminal, 'Original terminal state was not restored'
        for forbidden in ('Traceback', '[FAIL] Configuration', 'Exception ignored',
                          'SystemExit:', 'Failed to execute script'):
            assert forbidden not in self.text, self.text

    def close(self):
        try:
            if self.process.poll() is None:
                self.process.terminate()
                try: self.process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    self.process.kill(); self.process.wait()
                    raise AssertionError('Emergency SIGKILL required: setup qualification FAILED')
        finally: os.close(self.master)


