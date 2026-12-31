"""Bounded reproductions of the 2026-09-21 control-plane lock inversions.

XCSTREAM_LOCK_TEST_SOURCE permits running the same tests against the preserved
pre-fix source without replacing the production entry point.
"""
from __future__ import annotations

import ast
import io
import os
import queue
import runpy
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xcstream.runtime import SessionSettings, XCstreamApp

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get('XCSTREAM_LOCK_TEST_SOURCE', ROOT / 'xcstream_main.py'))
TIMEOUT = 2.0


class BoundedLock:
    """Real lock with an observable acquisition point and bounded failure."""
    def __init__(self, errors, *, reentrant=True):
        self.raw = threading.RLock() if reentrant else threading.Lock()
        self.errors = errors
        self.admission_entered = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if threading.current_thread().name == 'admission':
            self.admission_entered.set()
        acquired = self.raw.acquire(blocking, TIMEOUT if blocking and timeout < 0 else timeout)
        if blocking and not acquired:
            self.errors.append('lock acquisition timed out')
            raise TimeoutError('bounded lock-order regression')
        return acquired

    def release(self):
        self.raw.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()


class P0LockOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = runpy.run_path(str(SOURCE), run_name='xcstream_p0_test')
        cls.Engine = cls.module['Engine']
        cls.g = cls.Engine.stop_stream.__globals__

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.errors = []
        self.threads = []
        self.gates = []
        self.app = XCstreamApp()
        self.state = self.module['EmulatorState'](Path(self.temp), 2)
        self.t = self.state.tuners['T1']
        self.state.lock = BoundedLock(self.errors, reentrant=False)
        for t in self.state.tuners.values():
            t.lock = BoundedLock(self.errors)
        self.config = replace(self.g['CFG'], available_tuners=2, validator_enabled=False,
                              verbose_diagnostics=True)
        self.stack.enter_context(patch.dict(self.g, {
            '_state': self.state, 'APP': self.app, 'CFG': self.config,
            'BUFFER_DIR': Path(self.temp), 'LOG_QUEUE': queue.Queue(),
            '_lineup_lock': BoundedLock(self.errors),
            '_CONFIG_STATE_LOCK': BoundedLock(self.errors),
            'UPSTREAM_LINEUP': {'old': {'name': 'Old channel', 'url': ''},
                               'new': {'name': 'New channel', 'url': ''}},
            'CURRENT_EPG': {}, '_current_program_cache': {},
            'PROXY_SEMAPHORE': threading.BoundedSemaphore(10),
            'is_buffer_on_ram': lambda: False,
        }))
        self.stack.enter_context(patch.object(self.app, 'wait', return_value=True))
        self.stack.enter_context(patch.object(self.Engine, '_start_ts_public_writer'))
        self.stack.enter_context(patch.object(self.Engine, '_spawn_backend', return_value=True))
        self.establish(self.t)

    def tearDown(self):
        for gate in self.gates:
            gate.set()
        deadline = time.monotonic() + TIMEOUT * 3
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))
        self.app.request_shutdown()

    def establish(self, t):
        t.status = 'STREAMING'
        t.lifecycle = self.module['StreamState'].RUNNING
        t.session_gen += 1
        t.writer_gen += 1
        t.channel_id = 'old'
        t.channel_name = 'Old channel'
        t.session_start = t.map_started_at = t.writer_last_commit = time.monotonic()
        t.settings = SessionSettings.from_config(self.config, 'ts')

    def start(self, name, target):
        def run():
            try:
                target()
            except BaseException as exc:
                self.errors.append(f'{name}: {exc!r}')
        thread = threading.Thread(target=run, name=name, daemon=True)
        self.threads.append(thread)
        thread.start()
        return thread

    def join_all(self):
        deadline = time.monotonic() + TIMEOUT * 3
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))
        self.assertFalse([t.name for t in self.threads if t.is_alive()], 'worker did not finish')
        self.assertEqual(self.errors, [])

    def admission(self):
        # Exercise the real HTTP allocation/rollback path; no socket or media.
        handler = object.__new__(self.module['XCstreamProxyHandler'])
        handler.path = '/watch/new'
        handler.client_address = ('127.0.0.1', 1)
        handler._send_plain = Mock()
        handler._decode_channel_id = lambda raw: raw
        with patch.object(self.Engine, 'start_stream', side_effect=RuntimeError('test after reservation')):
            handler._handle_stream()

    def observers(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        terminal = Terminal()
        # Patch only the entry-point module's sys reference, not process stdout.
        proxy_sys = SimpleNamespace(stdout=terminal, stderr=terminal)
        self.stack.enter_context(patch.dict(self.g, {'sys': proxy_sys}))
        self.start('hud', self.g['terminal_hud_loop'])
        self.start('web-status', self.g['_build_status_dict'])
        self.start('encoder-status', self.g['_active_encoder_report'])
        self.start('watchdog', self.Engine.watchdog_loop)
        self.start('logger', lambda: self.g['log']('concurrent regression log'))


    def stop_overlap(self, boundary=False):
        entered, release = threading.Event(), threading.Event()
        self.gates.append(release)
        name = 'log' if boundary else 'get_lifecycle_program'
        original = self.g[name]
        def gate(*args, **kwargs):
            if threading.current_thread().name == 'stop':
                entered.set()
                if not release.wait(TIMEOUT):
                    raise TimeoutError('stop presentation gate')
            return original(*args, **kwargs)
        self.stack.enter_context(patch.dict(self.g, {name: gate}))
        self.start('stop', lambda: self.Engine.stop_stream('T1'))
        self.assertTrue(entered.wait(TIMEOUT))
        self.start('admission', self.admission)
        try:
            self.assertTrue(self.t.lock.admission_entered.wait(TIMEOUT))
            self.observers()
        finally:
            release.set()
        self.join_all()
        self.assertEqual(self.t.status, 'IDLE')
        stops = [x['msg'] for x in self.state.log_history if 'Stream stopped' in x['msg']]
        self.assertEqual(len(stops), 1)
        self.assertIn('Old channel', stops[0])
        self.assertNotIn('New channel', stops[0])

    def test_stop_epg_lookup_vs_admission(self):
        self.stop_overlap()

    def test_stop_log_vs_admission(self):
        self.stop_overlap(boundary=True)

    def test_validator_detail_prefix_vs_admission(self):
        entered, release = threading.Event(), threading.Event()
        self.gates.append(release)
        real_lp = self.g['_lp']
        def gated_lp(*args, **kwargs):
            if threading.current_thread().name == 'validator-detail':
                entered.set()
                if not release.wait(TIMEOUT):
                    raise TimeoutError('prefix gate')
            return real_lp(*args, **kwargs)
        self.stack.enter_context(patch.dict(self.g, {'_lp': gated_lp}))
        self.start('validator-detail', lambda: self.g['_handle_ffmpeg_stderr_line'](
            'T1', self.t, self.t.settings, 'non-monotonous DTS in output stream',
            self.t.writer_gen, None, False, False))
        self.assertTrue(entered.wait(TIMEOUT))
        self.start('admission', self.admission)
        try:
            self.assertTrue(self.t.lock.admission_entered.wait(TIMEOUT))
            self.observers()
        finally:
            release.set()
        self.join_all()

    def test_finalization_fences_reuse_and_duplicate_stop(self):
        entered, release = threading.Event(), threading.Event()
        self.gates.append(release)
        original = self.g['get_lifecycle_program']
        def gate(*args, **kwargs):
            entered.set()
            if not release.wait(TIMEOUT):
                raise TimeoutError('finalization gate')
            return original(*args, **kwargs)
        with patch.dict(self.g, {'get_lifecycle_program': gate}):
            self.start('stop', lambda: self.Engine.stop_stream('T1'))
            self.assertTrue(entered.wait(TIMEOUT))
            try:
                self.assertTrue(self.t.cleanup_scheduled)
                self.assertEqual(self.t.status, 'DEAD')
                with self.assertRaisesRegex(RuntimeError, 'finalizer'):
                    # Start itself performs an unlocked EPG read before its
                    # ownership check; let that read through, retain stop gate.
                    with patch.dict(self.g, {'get_lifecycle_program': original}):
                        self.Engine.start_stream('T1', 'new', '127.0.0.1')
                self.Engine.stop_stream('T1')
            finally:
                release.set()
            self.join_all()
        self.Engine.start_stream('T1', 'new', '127.0.0.1')
        self.assertEqual(self.t.channel_name, 'New channel')
        self.assertEqual((self.t.session_absorbed, self.t.session_recoveries), (0, 0))

    def test_old_stop_logging_cannot_relabel_or_reset_reused_tuner(self):
        entered, release = threading.Event(), threading.Event()
        self.gates.append(release)
        real_log = self.g['log']
        def gate(message, *args, **kwargs):
            if threading.current_thread().name == 'stop' and 'Stream stopped' in message:
                entered.set()
                if not release.wait(TIMEOUT):
                    raise TimeoutError('stop log gate')
            return real_log(message, *args, **kwargs)
        self.stack.enter_context(patch.dict(self.g, {'log': gate}))
        self.start('stop', lambda: self.Engine.stop_stream('T1'))
        self.assertTrue(entered.wait(TIMEOUT))
        try:
            self.Engine.start_stream('T1', 'new', '127.0.0.1')
            new_owner = (self.t.session_gen, self.t.writer_gen, self.t.session_recoveries)
        finally:
            release.set()
        self.join_all()
        self.assertEqual((self.t.session_gen, self.t.writer_gen, self.t.session_recoveries), new_owner)
        self.assertEqual(self.t.channel_name, 'New channel')
        stops = [x['msg'] for x in self.state.log_history if 'Stream stopped' in x['msg']]
        self.assertEqual(len(stops), 1)
        self.assertIn('Old channel', stops[0])
        self.assertNotIn('New channel', stops[0])

    def test_stale_completed_recovery_cannot_relabel_reused_tuner(self):
        old_session, old_writer = self.t.session_gen, self.t.writer_gen
        self.Engine.stop_stream('T1')
        self.Engine.start_stream('T1', 'new', '127.0.0.1')
        self.t.recovery_pending = True
        self.assertFalse(self.g['_record_recovery'](
            self.t, 'stale worker', expected_session_gen=old_session,
            expected_writer_gen=old_writer))
        self.assertEqual(self.t.session_recoveries, 0)
        self.assertTrue(self.t.recovery_pending)

    def test_stop_epg_callback_runs_without_tuner_ownership(self):
        original = self.g['get_lifecycle_program']
        def observe(*args, **kwargs):
            acquired = []
            th = threading.Thread(target=lambda: (
                self.t.lock.acquire(), acquired.append(True), self.t.lock.release()), daemon=True)
            th.start()
            th.join(TIMEOUT * 2)
            self.assertEqual(acquired, [True])
            return original(*args, **kwargs)
        with patch.dict(self.g, {'get_lifecycle_program': observe}):
            self.Engine.stop_stream('T1')
        self.assertEqual(self.errors, [])

    def test_repeated_rollover_with_concurrent_observers(self):
        for iteration in range(30):
            if iteration:
                self.establish(self.t)
            self.threads = []
            self.start('stop', lambda: self.Engine.stop_stream('T1'))
            self.start('admission', self.admission)
            self.observers()
            self.join_all()
            self.assertEqual(self.t.status, 'IDLE')
            # Real same-slot admission after stop, with only media endpoints mocked.
            self.Engine.start_stream('T1', 'new', '127.0.0.1')
            self.assertEqual(self.t.channel_id, 'new')
            self.assertEqual((self.t.session_absorbed, self.t.session_recoveries), (0, 0))
            self.Engine.stop_stream('T1')

    def test_no_observer_or_global_calls_inside_tuner_transactions(self):
        tree = ast.parse(SOURCE.read_text())
        forbidden = {'log', '_lp', 'get_current_program', 'get_lifecycle_program',
                     '_log_diagnostic_findings', '_record_analyzer_forensic_event',
                     '_record_syncguard_forensic_event', 'ManagedProcess.terminate_tree'}
        tuner_locks = {'t.lock', 'tuner.lock', 'self.tuner.lock', '_t.lock', 'session.lock', 't_sess.lock'}
        violations = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.With) or not any(ast.unparse(i.context_expr) in tuner_locks for i in node.items):
                continue
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    name = ast.unparse(child.func)
                    if (name in forbidden or '.diagnostic_analyzer.' in name
                        or '._syncguard_observer.' in name or name.startswith('_FORENSIC_REPORTS.')
                        or name.endswith(('.stop_monitoring', '.join', '.stop'))):
                        violations.append((child.lineno, name))
                if isinstance(child, ast.With):
                    for item in child.items:
                        if ast.unparse(item.context_expr) in {'_state.lock', '_lineup_lock', '_CONFIG_STATE_LOCK', 't.termination_lock'}:
                            violations.append((child.lineno, ast.unparse(item.context_expr)))
        self.assertEqual(violations, [])


if __name__ == '__main__':
    unittest.main()
