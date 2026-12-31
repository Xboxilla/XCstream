"""Owned, local-only counterexamples for session-ring producer replacement."""
import ast
import io
import queue
import runpy
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'xcstream_main.py'


def method_tree(cls, name):
    tree = ast.parse(ENTRY.read_text())
    return next(n for c in tree.body if isinstance(c, ast.ClassDef) and c.name == cls
                for n in c.body if isinstance(n, ast.FunctionDef) and n.name == name)


def execute_node(node, namespace):
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                 str(ENTRY), 'exec'), namespace)


class ReaderReplacementTests(unittest.TestCase):
    def test_pending_storage_wrap_survives_producer_admission(self):
        node = method_tree('Engine', '_spawn_backend_owned')
        assignments = [n for n in ast.walk(node) if isinstance(n, ast.Assign)
                       and any(isinstance(x, ast.Name) and x.id in
                               ('writer_wrap_event', 'writer_restart_event') for x in n.targets)]
        t = NS(writer_wrap_event=threading.Event(), writer_restart_event=threading.Event())
        t.writer_wrap_event.set()
        namespace = dict(threading=threading, t=t)
        for assignment in assignments: execute_node(assignment, namespace)
        self.assertIs(namespace['writer_wrap_event'], t.writer_wrap_event)
        self.assertTrue(namespace['writer_wrap_event'].is_set())
        self.assertIs(namespace['writer_restart_event'], t.writer_restart_event)

    def delivery(self, modes, wrap_at=None, disconnect_at=None):
        handler = method_tree('XCstreamProxyHandler', '_handle_stream')
        block = next(n for n in ast.walk(handler) if isinstance(n, ast.With)
                     and any(isinstance(i.context_expr, ast.Call)
                             and isinstance(i.context_expr.func, ast.Name)
                             and i.context_expr.func.id == 'open'
                             and isinstance(i.context_expr.args[0], ast.Name)
                             and i.context_expr.args[0].id == 'reader_path' for i in n.items))
        drain = next(n for n in ast.walk(method_tree('Engine', '_spawn_backend_owned'))
                     if isinstance(n, ast.FunctionDef) and n.name == 'upstream_drain')
        class Ring(io.BytesIO):
            def __exit__(self, *args): pass
            def fileno(self): return 0
        payloads = [f'{i}:{mode}|'.encode() for i, mode in enumerate(modes)]
        ring = Ring(payloads[0])
        t = NS(lock=threading.RLock(), session_gen=1, writer_gen=1, status='STREAMING',
               writer_restart_event=threading.Event(), writer_wrap_event=threading.Event(),
               upstream_profile_sample=None, ts_public_mode='LIVE', ts_upstream_bytes_total=0, ts_public_queue=queue.Queue(128),
               buffer_file=NS(exists=lambda: True, stat=lambda: NS(st_size=131072)))
        received = []
        def write(chunk):
            received.append(chunk)
            index = len(received)
            if index == len(payloads) or index == disconnect_at:
                t.status = 'DEAD'
                return
            t.writer_gen += 1
            t.writer_restart_event = threading.Event()
            namespace = dict(t=t, writer_session_gen=1, my_gen=t.writer_gen,
                             writer_restart_event=t.writer_restart_event,
                             writer_done_event=threading.Event(),
                             _proc_snap=NS(stdout=io.BytesIO(payloads[index])),
                             reentry_observer=None, queue=queue, log=Mock(), _lp=Mock(), tuner_id='T1')
            execute_node(drain, namespace)
            namespace['upstream_drain']()
            item = t.ts_public_queue.get_nowait()
            position = ring.tell()
            if index == wrap_at:
                ring.seek(0); ring.truncate()
                t.writer_wrap_event.set()
            else:
                ring.seek(0, 2)
            ring.write(item[-1]); ring.seek(position)
        namespace = dict(t_sess=t, reader_path='memory-only', open=lambda *a: ring,
                         _apply_nocache=lambda fd: None, self=NS(wfile=NS(write=write)),
                         time=time, CFG=NS(buffer_gate_timeout=90, min_serve_bytes=1),
                         log=Mock(), _lp=Mock(), assigned_tuner='T1')
        execute_node(block, namespace)
        self.assertEqual(received, payloads[:disconnect_at] if disconnect_at else payloads)

    def test_ordinary_restart_never_replays_old_media(self): self.delivery(['UPSTREAM'] * 2)
    def test_repeated_restarts_never_replay(self): self.delivery(['UPSTREAM'] * 5)
    def test_slate_entry(self): self.delivery(['UPSTREAM', 'SLATE'])
    def test_slate_return(self): self.delivery(['SLATE', 'UPSTREAM'])
    def test_repeated_cycles(self): self.delivery(['UPSTREAM', 'SLATE'] * 4)
    def test_genuine_wrap(self): self.delivery(['UPSTREAM'] * 3, wrap_at=1)
    def test_replacement_near_wrap(self): self.delivery(['UPSTREAM', 'SLATE'] * 3, wrap_at=3)
    def test_disconnect_during_replacement(self): self.delivery(['UPSTREAM'] * 4, disconnect_at=2)


class FinalPipeDrainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.drain = next(n for n in ast.walk(method_tree('Engine', '_spawn_backend_owned'))
                         if isinstance(n, ast.FunctionDef) and n.name == 'upstream_drain')

    def run_drain(self, case):
        done = threading.Event()
        states = NS(TERMINATING='terminating')
        proc = NS(stdout=Mock())
        t = NS(lock=threading.Lock(), status='STREAMING', lifecycle='running',
               session_gen=1, writer_gen=2, ffmpeg_proc=proc, writer_done_event=done,
               ts_upstream_bytes_total=0, upstream_profile_sample=None,
               ts_public_mode='UPSTREAM', ts_public_queue=Mock())

        def fence():
            t.writer_gen += 1
            t.lifecycle = states.TERMINATING
            if case != 'recovery':
                t.status = 'DEAD'
                t.session_gen += 1
            if case == 'different process':
                t.ffmpeg_proc = NS(stdout=Mock())
            if case == 'different writer':
                t.writer_done_event = threading.Event()

        def read(size):
            self.assertFalse(t.lock.locked())
            self.assertFalse(done.is_set())
            if proc.stdout.read.call_count == 1:
                if case != 'full':
                    fence()
                return b'in flight'
            return b'flush' if proc.stdout.read.call_count == 2 else b''

        def full(*args, **kwargs):
            fence()
            raise queue.Full

        proc.stdout.read.side_effect = read
        if case == 'full':
            t.ts_public_queue.put.side_effect = full
        ns = dict(t=t, _proc_snap=proc, my_gen=2, writer_session_gen=1,
                  writer_done_event=done, StreamState=states, log=Mock(),
                  _lp=Mock(), tuner_id='T1', queue=queue)
        execute_node(self.drain, ns)
        ns['upstream_drain']()
        ns['log'].assert_not_called()
        self.assertTrue(done.is_set())
        self.assertEqual(t.ts_public_queue.put.call_count, int(case == 'full'))
        self.assertEqual(t.ts_upstream_bytes_total, len(b'in flight') if case == 'full' else 0)
        if t.ffmpeg_proc is not proc:
            t.ffmpeg_proc.stdout.read.assert_not_called()
        return proc.stdout.read.call_count

    def test_final_stop_drains_to_eof_without_publication(self):
        self.assertEqual(self.run_drain('final'), 3)

    def test_final_stop_during_queue_pressure_still_drains(self):
        self.assertEqual(self.run_drain('full'), 3)

    def test_no_extra_reads_on_recovery_or_stale_ownership(self):
        for case in ('recovery', 'different process', 'different writer'):
            with self.subTest(case=case):
                self.assertEqual(self.run_drain(case), 1)


class ReadinessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ENTRY), run_name='publication_hardening')
        cls.engine = cls.m['Engine']

    def tick(self, retained, committed, progress=0):
        t = self.m['TunerSession']('T1', Path('memory-only'))
        t.buffer_file = NS(exists=lambda: True, stat=lambda: NS(st_size=retained))
        t.settings = self.m['SessionSettings'].from_config(self.m['Config'](), 'ts')
        t.status = 'TUNING'; t.lifecycle = self.m['StreamState'].RUNNING
        t.session_gen = 1; t.writer_gen = 2
        t.writer_bytes_total = committed; t.writer_last_commit = 99 if committed else 0
        t.validator_progress_out_us = progress
        t.ffmpeg_proc = NS(poll=lambda: None)
        app = NS(shutdown_event=NS(is_set=lambda: False), wait=lambda n: True, start_worker=Mock())
        logs = Mock(); recovery = Mock()
        with patch.dict(self.engine.watchdog_loop.__globals__,
                        APP=app, _state=NS(lock=threading.RLock(), tuners={'T1': t}),
                        time=NS(monotonic=lambda: 100), log=logs, _lp=lambda *a: 'T1',
                        _record_recovery=recovery):
            self.engine.watchdog_loop()
        self.assertFalse(any('Watchdog error' in str(c) for c in logs.call_args_list), logs.call_args_list)
        return t, recovery

    def test_retained_upstream_does_not_secure_silent_replacement(self):
        t, recovered = self.tick(262144, 0)
        self.assertFalse(t.secured); recovered.assert_not_called()

    def test_retained_slate_does_not_secure_silent_replacement(self):
        t, recovered = self.tick(512*1024*1024, 0)
        self.assertFalse(t.secured); recovered.assert_not_called()

    def test_processing_progress_is_not_committed_output(self):
        t, recovered = self.tick(262144, 0, 99000000)
        self.assertFalse(t.secured); recovered.assert_not_called()

    def test_subthreshold_delayed_output_remains_unready(self):
        t, recovered = self.tick(262144, 188)
        self.assertFalse(t.secured); recovered.assert_not_called()

    def test_commits_secure_even_when_physical_ring_wrapped(self):
        t, recovered = self.tick(188, 262144)
        self.assertTrue(t.secured); recovered.assert_called_once()

    def test_real_commits_secure_near_full_ring(self):
        t, recovered = self.tick(512*1024*1024, 262144)
        self.assertTrue(t.secured); recovered.assert_called_once()


class PublicWriterRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ENTRY), run_name='writer_recovery_hardening')
        cls.engine = cls.m['Engine']

    def test_partial_aligned_write_is_resumed_exactly_before_replacement(self):
        from test_publication_timeline import sample
        from xcstream.publication_timeline import PublicationTimeline
        with tempfile.TemporaryDirectory() as directory:
            t = self.m['TunerSession']('T1', Path(directory)/'ring.ts')
            t.status = 'STREAMING'; t.lifecycle = self.m['StreamState'].RUNNING
            t.session_gen = 1; t.writer_gen = 2
            t.settings = self.m['SessionSettings'].from_config(self.m['Config'](), 'ts')
            t.ts_timeline = PublicationTimeline(); t.ts_timeline.begin_generation(2)
            data = sample()
            real_open = open
            class PartialWriter:
                def __init__(self, *args, **kwargs):
                    self.file = real_open(*args, **kwargs); self.calls = 0
                def __enter__(self): return self
                def __exit__(self, *args): self.file.close()
                def __getattr__(self, name): return getattr(self.file, name)
                def write(self, payload):
                    self.calls += 1
                    if self.calls == 1: return self.file.write(payload[:100])
                    raise OSError('injected failure after partial public commit')
            ns = self.engine._start_ts_public_writer.__globals__
            try:
                with patch.dict(ns, open=PartialWriter, log=Mock()):
                    self.engine._start_ts_public_writer(t, 1, t.settings)
                    t.ts_public_queue.put(('UPSTREAM', 2, 0, 0, data))
                    t.ts_public_thread.join(2)
                    self.assertFalse(t.ts_public_thread.is_alive())
                self.assertEqual(t.buffer_file.read_bytes(), data[:100])
                self.assertTrue(t.ts_timeline.partial_commit_pending)
                with patch.dict(ns, _state=NS(tuners={'T1': t})):
                    with self.assertRaisesRegex(RuntimeError, 'partially committed'):
                        self.engine._spawn_backend_owned('T1')
                self.assertEqual(t.writer_gen, 2)
                q = t.ts_public_queue
                t.ts_public_retry_after = 0
                self.engine._start_ts_public_writer(t, 1, t.settings)
                deadline = time.monotonic()+2
                while t.writer_bytes_total < len(data) and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(t.buffer_file.read_bytes(), data)
                self.assertEqual(t.writer_bytes_total, len(data))
                self.assertFalse(t.ts_timeline.partial_commit_pending)
                self.assertIs(t.ts_public_queue, q)
                owner = t.ts_public_thread
                self.engine._start_ts_public_writer(t, 1, t.settings)
                self.assertIs(t.ts_public_thread, owner)
            finally:
                self.engine._stop_ts_publication(t)

    def test_dead_writer_recovers_same_queue_without_rewind_or_stale_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            t = self.m['TunerSession']('T1', Path(directory)/'ring.ts')
            t.status = 'STREAMING'; t.lifecycle = self.m['StreamState'].RUNNING
            t.session_gen = 1; t.writer_gen = 2
            t.settings = self.m['SessionSettings'].from_config(self.m['Config'](), 'ts')
            t.buffer_file.write_bytes(b'ALREADY-DELIVERED|')
            dead = threading.Thread(target=lambda: None); dead.start(); dead.join()
            t.ts_public_thread = dead
            original_queue = t.ts_public_queue
            for _ in range(127): original_queue.put(('UPSTREAM', 1, 0, 0, b'STALE|'))
            original_queue.put(('UPSTREAM', 2, 0, 0, b'NEW|'))
            try:
                self.engine._start_ts_public_writer(t, 1, t.settings)
                deadline = time.monotonic()+2
                while t.writer_last_commit == 0 and time.monotonic() < deadline: time.sleep(.01)
                self.assertGreater(t.writer_last_commit, 0)
                self.assertIs(t.ts_public_queue, original_queue)
                self.assertEqual(t.buffer_file.read_bytes(), b'ALREADY-DELIVERED|NEW|')
                self.assertFalse(t.writer_restart_event.is_set())
                owner = t.ts_public_thread
                self.engine._start_ts_public_writer(t, 1, t.settings)
                self.assertIs(t.ts_public_thread, owner)
            finally:
                self.engine._stop_ts_publication(t)

    def injected_failure(self, mode='UPSTREAM', replacement=False, disconnect=False, pressure=False):
        with tempfile.TemporaryDirectory() as directory:
            t = self.m['TunerSession']('T1', Path(directory)/'ring.ts')
            t.status = 'OUTAGE' if mode == 'SLATE' else 'STREAMING'
            t.backend_mode = mode; t.lifecycle = self.m['StreamState'].RUNNING
            t.session_gen = 1; t.writer_gen = 2
            t.settings = self.m['SessionSettings'].from_config(self.m['Config'](), 'ts')
            real_open = open
            fault = threading.Event()
            class FailingWriter:
                def __init__(self, *a, **kw): self.file = real_open(*a, **kw)
                def __enter__(self): return self
                def __exit__(self, *a): self.file.close()
                def __getattr__(self, name): return getattr(self.file, name)
                def write(self, data):
                    fault.set()
                    raise OSError('injected writer failure before commit')
            ns = self.engine._start_ts_public_writer.__globals__
            with patch.dict(ns, open=FailingWriter, log=Mock()):
                self.engine._start_ts_public_writer(t, 1, t.settings)
                t.ts_public_queue.put(('UPSTREAM', 2, 0, 0, b'FAILED|'))
                self.assertTrue(fault.wait(2))
                t.ts_public_thread.join(2)
                self.assertFalse(t.ts_public_thread.is_alive())
            q = t.ts_public_queue
            if replacement:
                t.writer_gen = 3
                q.put(('UPSTREAM', 2, 0, 0, b'STALE|'))
            count = 127 if pressure else 3
            for i in range(count): q.put(('UPSTREAM', t.writer_gen, 0, 0, b'GOOD|'))
            t.ts_public_retry_after = 0  # Advance past fixed anti-thrash deadline.
            if disconnect:
                t.session_gen += 1; t.status = 'DEAD'
            try:
                threads = [threading.Thread(target=self.engine._start_ts_public_writer,
                           args=(t, 1, t.settings)) for _ in range(5)]
                for thread in threads: thread.start()
                for thread in threads: thread.join(2)
                if disconnect:
                    self.assertFalse(t.ts_public_thread.is_alive())
                    self.assertEqual(t.writer_bytes_total, 0)
                    return
                deadline=time.monotonic()+2
                while t.writer_bytes_total < count*5 and time.monotonic()<deadline: time.sleep(.01)
                self.assertEqual(t.buffer_file.read_bytes(), b'GOOD|'*count)
                self.assertEqual(t.writer_bytes_total, count*5)
                self.assertIs(t.ts_public_queue, q)
                self.assertTrue(q.empty())
                self.assertTrue(t.ts_public_thread.is_alive())
            finally:
                self.engine._stop_ts_publication(t)

    def test_failure_healthy_source(self): self.injected_failure()
    def test_failure_queue_pressure(self): self.injected_failure(pressure=True)
    def test_failure_during_replacement(self): self.injected_failure(replacement=True)
    def test_failure_during_slate(self): self.injected_failure(mode='SLATE')
    def test_failure_during_disconnect(self): self.injected_failure(disconnect=True)
    def test_failure_replacement_and_queue_pressure(self): self.injected_failure(replacement=True, pressure=True)

    def test_watchdog_unwedges_full_queue_even_while_producer_retirement_waits(self):
        with tempfile.TemporaryDirectory() as directory:
            t=self.m['TunerSession']('T1',Path(directory)/'ring.ts')
            t.buffer_file.write_bytes(b'OLD|')
            t.settings=self.m['SessionSettings'].from_config(self.m['Config'](),'ts')
            t.status='STREAMING'; t.lifecycle=self.m['StreamState'].RUNNING
            t.session_gen=1; t.writer_gen=2; t.cleanup_scheduled=True
            dead=threading.Thread(target=lambda:None); dead.start(); dead.join()
            t.ts_public_thread=dead
            for _ in range(128): t.ts_public_queue.put(('UPSTREAM',2,0,0,b'NEW|'))
            drained=threading.Event()
            def producer():
                t.ts_public_queue.put(('UPSTREAM',2,0,0,b'LAST|'))
                drained.set()
            blocked=threading.Thread(target=producer); blocked.start()
            self.assertFalse(drained.wait(.02))
            app=NS(shutdown_event=NS(is_set=lambda:False),wait=lambda n:True)
            try:
                with patch.dict(self.engine.watchdog_loop.__globals__,
                        APP=app,_state=NS(lock=threading.RLock(),tuners={'T1':t})):
                    self.engine.watchdog_loop()
                self.assertTrue(drained.wait(2))
                blocked.join(2)
                deadline=time.monotonic()+2
                while t.writer_bytes_total<517 and time.monotonic()<deadline: time.sleep(.005)
                self.assertEqual(t.buffer_file.read_bytes(),b'OLD|'+b'NEW|'*128+b'LAST|')
                self.assertFalse(t.writer_restart_event.is_set())
            finally:
                self.engine._stop_ts_publication(t)

    def commit_race(self, teardown=False, aligned=False):
        with tempfile.TemporaryDirectory() as directory:
            t=self.m['TunerSession']('T1',Path(directory)/'ring.ts')
            t.settings=self.m['SessionSettings'].from_config(self.m['Config'](),'ts')
            t.status='STREAMING'; t.lifecycle=self.m['StreamState'].RUNNING
            t.session_gen=1; t.writer_gen=2
            stale, fresh = b'STALE|', b'NEW|'
            if aligned:
                from test_publication_timeline import sample
                from xcstream.publication_timeline import PublicationTimeline
                t.ts_timeline = PublicationTimeline(); t.ts_timeline.begin_generation(2)
                stale, fresh = sample(), sample(180000, 180000)
            entered=threading.Event(); release=threading.Event()
            def observation(*args,**kwargs):
                entered.set(); release.wait(2)
            t.ts_reentry_observer=NS(observe_committed_bytes=observation,stop=lambda n:None)
            self.engine._start_ts_public_writer(t,1,t.settings)
            try:
                self.assertTrue(t.writer_restart_event.wait(2))
                t.writer_restart_event.clear()
                t.ts_public_queue.put(('UPSTREAM',2,0,0,stale))
                self.assertTrue(entered.wait(2))
                # Ownership changes after dequeue/preparation, before write.
                with t.lock:
                    t.writer_gen=3
                    if aligned: t.ts_timeline.begin_generation(3)
                    if teardown: t.status='DEAD'
                release.set()
                if teardown:
                    t.ts_public_thread.join(2)
                    self.assertFalse(t.ts_public_thread.is_alive())
                    self.assertEqual(t.buffer_file.read_bytes(),b'')
                else:
                    t.ts_public_queue.put(('UPSTREAM',3,0,0,fresh))
                    deadline=time.monotonic()+2
                    while t.writer_bytes_total<len(fresh) and time.monotonic()<deadline: time.sleep(.005)
                    self.assertEqual(t.buffer_file.read_bytes(),fresh)
                    self.assertEqual(t.writer_bytes_total,len(fresh))
                self.assertFalse(t.writer_restart_event.is_set())
            finally:
                release.set()
                self.engine._stop_ts_publication(t)

    def test_replacement_between_dequeue_and_commit_rejects_old_payload(self): self.commit_race()
    def test_final_teardown_between_dequeue_and_commit_rejects_payload(self): self.commit_race(teardown=True)
    def test_aligned_replacement_between_dequeue_and_commit(self): self.commit_race(aligned=True)
    def test_aligned_teardown_between_dequeue_and_commit(self): self.commit_race(teardown=True, aligned=True)

    def test_real_storage_wrap_at_aligned_generation_replacement(self):
        from dataclasses import replace
        from test_publication_timeline import sample
        from xcstream.publication_timeline import PublicationTimeline
        with tempfile.TemporaryDirectory() as directory:
            t = self.m['TunerSession']('T1', Path(directory)/'ring.ts')
            t.status='STREAMING'; t.lifecycle=self.m['StreamState'].RUNNING
            t.session_gen=1; t.writer_gen=2
            old = sample(180000, 180000)
            t.settings = replace(self.m['SessionSettings'].from_config(self.m['Config'](), 'ts'),
                                 max_buffer_bytes=len(old))
            t.ts_timeline=PublicationTimeline(); t.ts_timeline.begin_generation(2)
            try:
                self.engine._start_ts_public_writer(t,1,t.settings)
                self.assertTrue(t.writer_restart_event.wait(2)); t.writer_restart_event.clear()
                t.ts_public_queue.put(('UPSTREAM',2,0,0,old))
                deadline=time.monotonic()+2
                while t.writer_bytes_total<len(old) and time.monotonic()<deadline: time.sleep(.005)
                self.assertEqual(t.buffer_file.read_bytes(),old)
                expected = PublicationTimeline(); expected.begin_generation(2)
                expected.feed(2,old); expected.commit(2); expected.begin_generation(3)
                wanted=expected.feed(3,sample(0,0))
                with t.lock:
                    t.writer_gen=3; t.writer_bytes_total=0; t.ts_timeline.begin_generation(3)
                t.ts_public_queue.put(('UPSTREAM',2,0,0,old))
                t.ts_public_queue.put(('UPSTREAM',3,0,0,sample(0,0)))
                self.assertTrue(t.writer_wrap_event.wait(2))
                deadline=time.monotonic()+2
                while t.writer_bytes_total<len(wanted) and time.monotonic()<deadline: time.sleep(.005)
                self.assertEqual(t.buffer_file.read_bytes(),wanted)
                self.assertEqual(t.writer_bytes_total,len(wanted))
                self.assertFalse(t.writer_restart_event.is_set())
            finally:
                self.engine._stop_ts_publication(t)


class SlateSupervisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = runpy.run_path(str(ENTRY), run_name='slate_supervision_hardening')
        cls.engine = cls.m['Engine']

    def tuner(self):
        t=self.m['TunerSession']('T1', Path('memory-only'))
        t.settings=self.m['SessionSettings'].from_config(self.m['Config'](), 'ts')
        t.status='OUTAGE'; t.backend_mode='SLATE'
        t.lifecycle=self.m['StreamState'].RUNNING
        t.session_gen=1; t.writer_gen=2
        t.secured=True; t.ffmpeg_proc=NS(poll=lambda:1)
        return t

    def globals(self,t):
        return dict(APP=NS(shutdown_event=NS(is_set=lambda:False),wait=lambda n:True),
                    _state=NS(lock=threading.RLock(),tuners={'T1':t}),
                    time=NS(monotonic=lambda:100),log=Mock(),_lp=lambda *a:'T1',
                    _record_backend_fault=Mock())

    def test_dead_slate_is_supervised_before_return_pacing(self):
        t=self.tuner(); t.source_return_after=200
        with patch.dict(self.engine.watchdog_loop.__globals__, self.globals(t)), \
                patch.object(self.engine,'_schedule_process_ended_recycle') as restart:
            self.engine.watchdog_loop()
        restart.assert_called_once_with('T1',1,2)

    def test_failed_slate_restores_slate_not_upstream(self):
        t=self.tuner()
        def dispatch(ticket,label,action): action(t,ticket)
        with patch.dict(self.engine.watchdog_loop.__globals__, self.globals(t)), \
                patch.object(self.engine,'_dispatch_recovery',side_effect=dispatch), \
                patch.object(self.engine,'_spawn_backend') as spawn:
            self.engine._schedule_process_ended_recycle('T1',1,2)
        self.assertEqual(t.respawn_mode,'SLATE')
        self.assertEqual(t.respawn_after,103)
        spawn.assert_not_called()

    def test_failed_source_return_restores_containment(self):
        t=self.tuner(); t.backend_mode='UPSTREAM';t.status='TUNING';t.secured=False
        t.return_to_slate_on_failure=True;t.map_started_at=99
        def dispatch(ticket,label,action): action(t,ticket)
        with patch.dict(self.engine.watchdog_loop.__globals__, self.globals(t)), \
                patch.object(self.engine,'_dispatch_recovery',side_effect=dispatch):
            self.engine._schedule_process_ended_recycle('T1',1,2)
        self.assertEqual(t.respawn_mode,'SLATE')
        self.assertEqual(t.respawn_after,103)

    def test_slate_fatal_is_supervised_before_source_return(self):
        t=self.tuner(); t.ffmpeg_proc=NS(poll=lambda:None)
        t.ffmpeg_stderr_fatal=True; t.source_return_after=99
        with patch.dict(self.engine.watchdog_loop.__globals__, self.globals(t)), \
                patch.object(self.engine,'_schedule_stderr_fatal_recycle') as restart, \
                patch.object(self.engine,'_schedule_source_return') as source:
            self.engine.watchdog_loop()
        restart.assert_called_once_with('T1',1,2)
        source.assert_not_called()

    def test_slate_missing_commits_enters_normal_stall_observation(self):
        t=self.tuner(); t.ffmpeg_proc=NS(poll=lambda:None)
        t.source_return_after=200
        t.buffer_file=NS(exists=lambda:True,stat=lambda:NS(st_size=500000))
        t.stall_count=t.settings.stall_detect_ticks-1
        g=self.globals(t); g['_state'].active_stalls=0
        with patch.dict(self.engine.watchdog_loop.__globals__,g):
            self.engine.watchdog_loop()
        self.assertEqual(t.status,'STALLED')
        self.assertEqual(t.stall_since,100)
        self.assertEqual(g['_state'].active_stalls,1)

    def test_qualified_slate_stall_restores_slate_at_unchanged_threshold(self):
        t=self.tuner(); t.status='STALLED'; t.stall_since=56
        t.ffmpeg_proc=NS(poll=lambda:None)
        def dispatch(ticket,label,action): action(t,ticket)
        with patch.dict(self.engine.watchdog_loop.__globals__,self.globals(t)), \
                patch.object(self.engine,'_dispatch_recovery',side_effect=dispatch) as recovery:
            self.engine._schedule_stall_recycle('T1',44,1,2)
            recovery.assert_not_called()
            t.stall_since=55
            self.engine._schedule_stall_recycle('T1',45,1,2)
        self.assertEqual(t.respawn_mode,'SLATE')
        self.assertEqual(t.respawn_after,103)

    def test_repeated_failed_returns_keep_forward_publication_and_fixed_pacing(self):
        # Actual bounded public writer and watchdog; only external producers
        # and clock waiting are replaced. The ring and its reader stay open.
        with tempfile.TemporaryDirectory() as directory:
            t=self.tuner(); t.buffer_file=Path(directory)/'ring.ts'
            t.ffmpeg_proc=NS(poll=lambda:None)
            g=self.globals(t); g['APP'].start_worker=Mock()
            clock=[100.0]; g['time']=NS(monotonic=lambda:clock[0])
            g['_record_recovery']=Mock()
            def dispatch(ticket,label,action):
                try: action(t,ticket)
                finally: self.engine._release_recovery(t,ticket)
            def spawn(tid,mode,**kwargs):
                with t.lock:
                    t.writer_gen+=1; t.writer_bytes_total=0; t.watchdog_committed_bytes=0
                    t.secured=False; t.backend_mode=mode
                    t.ffmpeg_proc=NS(poll=lambda:None)
                    t.respawn_after=0; t.source_return_after=0
                    t.lifecycle=self.m['StreamState'].RUNNING
                    t.status='OUTAGE' if mode=='SLATE' else 'TUNING'
            with patch.dict(self.engine.watchdog_loop.__globals__,g), \
                    patch.object(self.engine,'_dispatch_recovery',side_effect=dispatch), \
                    patch.object(self.engine,'_spawn_backend',side_effect=spawn):
                self.engine._start_ts_public_writer(t,1,t.settings)
                self.assertTrue(t.writer_restart_event.wait(2))
                self.assertTrue(t.buffer_file.exists())
                t.writer_restart_event.clear() # Reader consumes genuine initial creation.
                owner=t.ts_public_thread; q=t.ts_public_queue
                try:
                    with t.buffer_file.open('rb') as reader:
                        for cycle in range(4):
                            payload=(f'SLATE-{cycle}|'.encode()*20000)
                            t.ts_public_queue.put(('UPSTREAM',t.writer_gen,0,0,payload))
                            deadline=time.monotonic()+2
                            while t.writer_bytes_total<len(payload) and time.monotonic()<deadline: time.sleep(.005)
                            t.secured=False
                            self.engine.watchdog_loop()
                            self.assertTrue(t.secured)
                            self.assertEqual(reader.read(),payload)
                            self.assertEqual(t.source_return_after,clock[0]+3)
                            old_gen=t.writer_gen
                            clock[0]+=3
                            self.engine.watchdog_loop() # Ordinary owned source replacement.
                            self.assertEqual(t.backend_mode,'UPSTREAM')
                            self.engine.watchdog_loop() # Retained Slate cannot secure source.
                            self.assertFalse(t.secured)
                            self.assertEqual(t.writer_bytes_total,0)
                            self.assertEqual(reader.read(),b'')
                            q.put(('UPSTREAM',old_gen,0,0,b'STALE'))
                            t.ffmpeg_proc=NS(poll=lambda:1)
                            self.engine.watchdog_loop()
                            self.assertEqual(t.respawn_mode,'SLATE')
                            self.assertEqual(t.respawn_after,clock[0]+3)
                            clock[0]+=3
                            self.engine.watchdog_loop()
                            self.assertEqual(t.backend_mode,'SLATE')
                            self.assertIs(t.ts_public_thread,owner)
                            self.assertIs(t.ts_public_queue,q)
                            self.assertFalse(t.writer_restart_event.is_set())
                        g['_record_recovery'].assert_not_called()
                        self.assertFalse(any('Watchdog error' in str(c) for c in g['log'].call_args_list))
                finally:
                    self.engine._stop_ts_publication(t)

    def test_stale_recovery_cannot_credit_reused_session(self):
        t=self.tuner(); t.backend_mode='UPSTREAM'; t.status='STREAMING'
        t.recovery_pending=True; t.recovery_fault_at=90
        g=self.globals(t)
        with patch.dict(self.m['_record_recovery'].__globals__,g):
            self.assertFalse(self.m['_record_recovery'](t,'test',expected_session_gen=0,expected_writer_gen=2))
            self.assertFalse(self.m['_record_recovery'](t,'test',expected_session_gen=1,expected_writer_gen=1))
        self.assertTrue(t.recovery_pending)

    def test_slate_setup_failure_before_mode_assignment_keeps_containment(self):
        t=self.tuner(); t.backend_mode='UPSTREAM'; t.secured=True
        with patch.dict(self.engine.watchdog_loop.__globals__,self.globals(t)):
            self.assertTrue(self.engine._publish_setup_failure(t,tuner_id='T1',
                mode='SLATE',failure='injected before mode assignment',
                session_gen=1,writer_gen=2,settings=t.settings,recovery_token=None))
        self.assertEqual(t.respawn_mode,'SLATE')
        self.assertEqual(t.respawn_after,103)

    def test_no_attempt_or_forgiveness_policy_remains(self):
        source=ENTRY.read_text()
        for token in ('outage_retry_count','last_circuit_test','drop_forgive_secs',
                      'max_drops','min_drop_interval','outage_retry_secs','Scheduling restart'):
            self.assertFalse(token in source, token)

    def test_stall_intervention_threshold_unchanged(self):
        self.assertEqual(self.m['Config']().stall_active_restart,45)
        self.assertFalse(self.m['_PASS_THROUGH_SUSTAINED_REENTRY'])
