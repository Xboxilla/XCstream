"""Source and frozen PTY release checks; disposable config, no engine launch.

Reuse the existing process/terminal ownership fixture, but drive the approved
full-screen Setup rather than the retired line-input interface.
"""
import argparse
import codecs
import errno
import json
import os
import select
from pathlib import Path
import sys
import tempfile
import termios
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'validation'))
from qualify_terminal_setup import Session
import pyte


class ScreenSession(Session):
    def __init__(self, root, binary, *, saved=False, missing_tools=False):
        super().__init__(root, binary, explicit=saved, saved=saved,
                         missing_tools=missing_tools, terminal='xterm-256color')
        termios.tcsetwinsize(self.master, (32, 100))
        self.screen = pyte.Screen(100, 32)
        self.stream = pyte.Stream(self.screen)
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.offset = 0
        self.lineup.write_text('#EXTM3U\n#EXTINF:-1 tvg-id="fixture",Release fixture\nhttps://fixture.invalid/live.ts\n')

    def read(self, timeout=.1):
        # The retired line-input fixture stripped CR; a terminal grid must keep
        # cursor movement exactly as emitted by prompt_toolkit.
        if select.select([self.master], [], [], timeout)[0]:
            try: data=os.read(self.master,65536)
            except OSError as exc:
                if exc.errno != errno.EIO: raise
                return
            self.text += self.decoder.decode(data)

    def rendered(self):
        self.read(.05)
        self.stream.feed(self.text[self.offset:])
        self.offset = len(self.text)
        return '\n'.join(self.screen.display)

    def expect(self, phrase, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if phrase in self.rendered(): return
            if self.process.poll() is not None: break
        raise AssertionError(f'Missing {phrase!r}: {self.rendered()}')

    def send(self, keys, expected=None):
        os.write(self.master, keys.encode())
        # Let Escape's existing key handling finish before the next action.
        time.sleep(.25)
        if expected: self.expect(expected)

    def finish(self, status):
        super().finish(status)
        assert '\x1b[?1049h' in self.text and '\x1b[?1049l' in self.text
        assert not (self.path.parent / '.instance.lock').exists()

    def initial(self, mode):
        self.expect('INTEGRATION')
        if mode == 'direct': self.send('2'); self.send('1')
        elif mode == 'hdhomerun': self.send('3'); self.send('1')
        elif mode == 'both': self.send('2')
        self.send(' ', 'GUIDE' if mode == 'direct' else 'SOURCE')
        if mode != 'direct':
            self.send('2', 'SOURCE FILE')
            self.send(str(self.lineup)+'\r', 'Source: Verified')
            self.send(' ', 'GUIDE')
        self.send('3', 'Guide: None')
        self.send(' ', 'TUNERS')
        self.send(' ', 'NETWORK')
        self.send(' ', 'ADVANCED')
        self.expect('Space Continue')
        self.send(' ', 'CONFIGURATION SUMMARY')
        self.send('\r', 'SETUP COMPLETE')
        self.expect('Enter Launch XCstream')
        data = json.loads(self.path.read_text())
        assert data['standard_m3u_enabled'] == (mode in ('m3u', 'both'))
        assert data['direct_enabled'] == (mode in ('direct', 'both'))
        assert data['hdhomerun_enabled'] == (mode == 'hdhomerun')
        # Stop at the genuine post-save boundary; never start the media engine.
        self.send('\x1b'); self.finish(0)
        assert 'Configuration saved. XCstream not started.' in self.text


def qualify(binary=None, cancel_repeats=10):
    cases = ['first-'+m for m in ('m3u','direct','both','hdhomerun')]
    cases += ['saved-save', 'saved-quit', 'saved-edit-quit', 'saved-invalid-save']
    cases += ['cancel-first', 'cancel-existing', 'cancel-partial']
    cases += ['cancel-repeat-'+str(i) for i in range(cancel_repeats)]
    with tempfile.TemporaryDirectory(prefix='xcstream-release-setup-') as temp:
        for case in cases:
            root = Path(temp)/case; root.mkdir()
            saved = case.startswith('saved') or case == 'cancel-existing'
            session = ScreenSession(root, binary, saved=saved)
            try:
                if case.startswith('first-'):
                    session.initial(case.removeprefix('first-'))
                elif case.startswith('cancel'):
                    session.expect('S Save' if saved else 'INTEGRATION')
                    if case == 'cancel-partial':
                        session.send(' ', 'SOURCE'); session.send('2', 'SOURCE FILE')
                        session.send('/temporary unfinished input')
                    session.send('\x03'); session.finish(130)
                    assert (session.path.read_bytes() if session.path.exists() else None) == session.old
                else:
                    session.expect('S Save')
                    if case == 'saved-save':
                        session.send('s', 'CONFIGURATION SUMMARY')
                        session.send('\r', 'SETUP COMPLETE')
                        session.send('\r'); session.finish(0)
                        assert json.loads(session.path.read_text())['direct_enabled'] is True
                    elif case == 'saved-quit':
                        session.send('q'); session.finish(0)
                        assert session.path.read_bytes() == session.old
                    else:
                        session.send('1', 'INTEGRATION')
                        session.send('2', 'At least one integration must be enabled.')
                        session.send('\x1b', 'S Save')
                        if case == 'saved-invalid-save':
                            session.send('s', 'CONFIGURATION SUMMARY'); session.send('\r')
                            session.expect('Enable at least one integration.')
                            assert session.path.read_bytes() == session.old
                            session.send('\x1b', 'S Save')
                        session.send('q', 'DISCARD CHANGES?'); session.send('2'); session.finish(0)
                        assert session.path.read_bytes() == session.old
                print('PASS',case,flush=True)
            finally: session.close()
    print(f'Passed: {len(cases)}; Failed: 0; Skipped: 0')


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--binary',type=Path)
    parser.add_argument('--cancel-repeats',type=int,default=10)
    args=parser.parse_args()
    qualify(args.binary,args.cancel_repeats)
