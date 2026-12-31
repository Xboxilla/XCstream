from __future__ import annotations

import io
import queue
import runpy
import signal
import shutil
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xcstream.processes import ManagedProcess
from xcstream.runtime import SessionSettings, XCstreamApp


EVENT_TIMEOUT = 2.0


class GateLock:
    """Context-manager lock that exposes the point before ownership is acquired."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def __enter__(self) -> "GateLock":
        self.entered.set()
        if not self.release.wait(EVENT_TIMEOUT):
            raise TimeoutError("termination-lock gate was not released")
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        return None


class WriterDrainGate:
    """Generation-local writer completion event with an observable wait point."""

    def __init__(self) -> None:
        self.waiting = threading.Event()
        self.released = threading.Event()
        self._set = False
        self._lock = threading.Lock()

    def wait(self, timeout: float | None = None) -> bool:
        del timeout
        self.waiting.set()
        if not self.released.wait(EVENT_TIMEOUT):
            raise TimeoutError("writer-drain gate was not released")
        with self._lock:
            return self._set

    def set(self) -> None:
        with self._lock:
            self._set = True
        self.released.set()

    def is_set(self) -> bool:
        with self._lock:
            return self._set


class PauseAfterReleaseLock:
    """Pause one named owner immediately after releasing a tuner lock."""

    def __init__(self, owner_name: str) -> None:
        self._lock = threading.RLock()
        self._owner_name = owner_name
        self._paused = False
        self.released = threading.Event()
        self.resume = threading.Event()

    def __enter__(self) -> "PauseAfterReleaseLock":
        self._lock.acquire()
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self._lock.release()
        if (
            not self._paused
            and threading.current_thread().name == self._owner_name
        ):
            self._paused = True
            self.released.set()
            if not self.resume.wait(EVENT_TIMEOUT):
                raise TimeoutError("post-release tuner gate was not released")


class BlockingBufferPath:
    """Pause one watchdog pass after its ownership snapshot, before stat."""

    def __init__(
        self,
        path: Path,
        owner_name: str,
        entered: threading.Event,
        resume: threading.Event,
    ) -> None:
        self._path = path
        self._owner_name = owner_name
        self._entered = entered
        self._resume = resume

    def __fspath__(self) -> str:
        return str(self._path)

    def __str__(self) -> str:
        return str(self._path)

    def exists(self) -> bool:
        if threading.current_thread().name == self._owner_name:
            self._entered.set()
            if not self._resume.wait(EVENT_TIMEOUT):
                raise TimeoutError("watchdog buffer gate was not released")
        return self._path.exists()

    def stat(self):
        return self._path.stat()


class RecoveryConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(str(entry), run_name="xcstream_recovery_test")
        cls.Engine = cls.module["Engine"]
        cls.EmulatorState = cls.module["EmulatorState"]
        cls.StreamState = cls.module["StreamState"]
        cls.engine_globals = cls.Engine._claim_recovery.__globals__

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.buffer_dir = Path(self.temp_dir.name)
        self.state = self.EmulatorState(self.buffer_dir, 2)
        self.app = XCstreamApp()
        self.settings = SessionSettings.from_config(
            self.engine_globals["CFG"],
            "ts",
        )
        for tuner in self.state.tuners.values():
            tuner.settings = self.settings
            tuner.output_format = "ts"
            tuner.status = "STREAMING"
            tuner.lifecycle = self.StreamState.RUNNING
            tuner.session_gen = 1
            tuner.writer_gen = 1
            tuner.channel_id = "1"
            tuner.channel_name = f"Channel {tuner.tuner_id}"
            tuner.upstream_url = "https://example.invalid/live.ts"

        self.globals_patch = patch.dict(
            self.engine_globals,
            {
                "_state": self.state,
                "APP": self.app,
                "BUFFER_DIR": self.buffer_dir,
                "log": lambda *_args, **_kwargs: None,
            },
        )
        self.globals_patch.start()
        self.release_events: list[threading.Event] = []

    def tearDown(self) -> None:
        try:
            self.app.request_shutdown()
            for event in self.release_events:
                event.set()
            self.assertTrue(
                self.app.join_workers(EVENT_TIMEOUT),
                "recovery worker leaked past test cleanup",
            )
        finally:
            self.globals_patch.stop()
            self.temp_dir.cleanup()

    def _wait(self, event: threading.Event, message: str) -> None:
        self.assertTrue(event.wait(EVENT_TIMEOUT), message)

    def _join_workers(self) -> None:
        self.assertTrue(
            self.app.join_workers(EVENT_TIMEOUT),
            "recovery worker did not finish",
        )

    def test_validator_drain_bound_matches_diagnostic_timeout_floor(self) -> None:
        low_timeout = replace(self.settings, validator_probe_timeout=0.1)
        drain_timeout = self.engine_globals["_validator_drain_timeout"](
            low_timeout
        )
        self.assertEqual(drain_timeout, 5.0)

    def test_stale_watchdog_snapshot_cannot_commit_after_final_stop(self) -> None:
        tuner = self.state.tuners["T1"]
        self.state.tuners = {"T1": tuner}
        path = tuner.buffer_file
        path.write_bytes(b"")
        entered = threading.Event()
        resume = threading.Event()
        tuner.buffer_file = BlockingBufferPath(
            path,
            "stale-watchdog",
            entered,
            resume,
        )  # type: ignore[assignment]
        tuner.settings = replace(self.settings, stall_detect_ticks=1)
        tuner.stall_count = 0
        watchdog = threading.Thread(
            target=self.Engine.watchdog_loop,
            daemon=True,
            name="stale-watchdog",
        )

        with patch.dict(
            self.engine_globals,
            {"_retire_buffer_path": lambda *_args, **_kwargs: None},
        ):
            watchdog.start()
            self._wait(
                entered,
                "watchdog did not pass its ownership snapshot",
            )
            self.Engine.stop_stream("T1")
            with tuner.lock:
                self.assertEqual(tuner.status, "IDLE")
                self.assertEqual(tuner.lifecycle, self.StreamState.IDLE)
            self.app.request_shutdown()
            resume.set()
            watchdog.join(EVENT_TIMEOUT)

        self.assertFalse(watchdog.is_alive())
        with tuner.lock:
            immediately_selectable = (
                tuner.status == "IDLE"
                and tuner.lifecycle == self.StreamState.IDLE
                and not tuner.cleanup_scheduled
            )
            self.assertEqual(tuner.status, "IDLE")
            self.assertEqual(tuner.lifecycle, self.StreamState.IDLE)
            self.assertEqual(tuner.stall_writer_gen, 0)
            self.assertFalse(tuner.cleanup_scheduled)
            self.assertEqual(tuner.active_recovery_token, 0)
            self.assertEqual(tuner.respawn_after, 0.0)
        self.assertTrue(immediately_selectable)
        self.assertEqual(self.state.active_stalls, 0)


    def test_failed_ts_rollback_cannot_stop_new_ts_publication_owner(self) -> None:
        tuner = self.state.tuners["T1"]
        owner_name = "failed-ts-new-ts-rollback"
        gate = PauseAfterReleaseLock(owner_name)
        tuner.lock = gate  # type: ignore[assignment]
        tuner.session_gen = 2
        tuner.writer_gen = 1
        tuner.status = "TUNING"
        tuner.lifecycle = self.StreamState.STARTING
        tuner.output_format = "ts"
        tuner.channel_id = "1"
        old_stop = threading.Event()
        old_queue: queue.Queue = queue.Queue(maxsize=4)
        old_thread = Mock()
        tuner.ts_public_stop = old_stop
        tuner.ts_public_queue = old_queue
        tuner.ts_public_thread = old_thread
        result: list[bool] = []

        def rollback() -> None:
            result.append(
                self.Engine._rollback_start_failure(
                    tuner,
                    "1",
                    reservation_session_gen=1,
                    reservation_writer_gen=1,
                )
            )

        worker = threading.Thread(target=rollback, daemon=True, name=owner_name)
        with patch.dict(
            self.engine_globals,
            {"_retire_buffer_path": lambda *_args, **_kwargs: None},
        ):
            worker.start()
            self._wait(gate.released, "rollback did not publish IDLE")
            new_stop = threading.Event()
            new_queue: queue.Queue = queue.Queue(maxsize=4)
            new_thread = Mock()
            with tuner.lock:
                self.assertEqual(tuner.status, "IDLE")
                tuner.session_gen += 1
                new_session_gen = tuner.session_gen
                tuner.output_format = "ts"
                tuner.status = "TUNING"
                tuner.lifecycle = self.StreamState.STARTING
                tuner.ts_public_stop = new_stop
                tuner.ts_public_queue = new_queue
                tuner.ts_public_thread = new_thread
            gate.resume.set()
            worker.join(EVENT_TIMEOUT)

        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [True])
        self.assertTrue(old_stop.is_set())
        old_thread.join.assert_called_once()
        self.assertFalse(new_stop.is_set())
        new_thread.join.assert_not_called()
        self.assertTrue(new_queue.empty())
        with tuner.lock:
            self.assertEqual(tuner.session_gen, new_session_gen)
            self.assertEqual(tuner.output_format, "ts")
            self.assertEqual(tuner.status, "TUNING")
            self.assertEqual(tuner.lifecycle, self.StreamState.STARTING)
            self.assertIs(tuner.ts_public_thread, new_thread)

    def test_ctrl_c_is_owned_by_xcstream_then_tears_down_active_ffmpeg(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            self.skipTest("FFmpeg is unavailable")
        tuner = self.state.tuners["T1"]
        self.state.tuners = {"T1": tuner}
        tuner.output_format = "ts"
        tuner.writer_done_event.set()
        proc = self.engine_globals["_spawn_ffmpeg_process"](
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-v",
                "error",
                "-re",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=8000:cl=mono",
                "-t",
                "30",
                "-f",
                "null",
                "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **ManagedProcess.spawn_group_kwargs(),
        )
        tuner.ffmpeg_proc = proc
        handler = self.engine_globals["_deferred_signal_handler"]

        with patch.dict(
            self.engine_globals,
            {"_PENDING_SIGNAL_EXIT": 0, "_EXITING": False},
        ):
            with self.assertRaisesRegex(SystemExit, "130"):
                handler(signal.SIGINT, None)
            self.assertEqual(
                self.engine_globals["_PENDING_SIGNAL_EXIT"],
                signal.SIGINT,
            )
            self.assertFalse(self.app.shutdown_event.is_set())
            self.assertIsNone(
                proc.poll(),
                "SIGINT was passed through to FFmpeg before XCstream teardown",
            )

            # atexit/ironclad_exit owns this phase in the real process: raise
            # the application fence, then retire every active media group.
            self.app.request_shutdown()
            self.assertTrue(self.Engine.kill_all_backends())

        self.assertIsNotNone(proc.poll())
        self.assertEqual(tuner.status, "DEAD")
        self.assertEqual(tuner.lifecycle, self.StreamState.IDLE)

    def test_buffer_reader_fence_blocks_retirement_until_release(self) -> None:
        path = self.buffer_dir / "T1-g0001.ts"
        acquire = self.engine_globals["_buffer_reader_acquire"]
        release = self.engine_globals["_buffer_reader_release"]
        wait_for_readers = self.engine_globals["_wait_for_buffer_readers"]

        acquire(path)
        try:
            self.assertFalse(wait_for_readers(0.0))
        finally:
            release(path)
        self.assertTrue(wait_for_readers(0.0))

    def test_validator_start_stop_admission_is_serialized(self) -> None:
        tuner = self.state.tuners["T1"]
        validator_cls = self.engine_globals["StreamValidator"]
        validator = validator_cls(
            "T1",
            tuner.buffer_file,
            self.settings,
            tuner,
            tuner.writer_gen,
        )
        entered_start = threading.Event()
        release_start = threading.Event()
        self.release_events.append(release_start)
        fake_threads = []

        class FakeThread:
            def __init__(self, *, target, daemon: bool, name: str) -> None:
                self.target = target
                self.daemon = daemon
                self.name = name
                self.started = False
                self.joined = False
                fake_threads.append(self)

            def start(self) -> None:
                self.started = True
                entered_start.set()
                if not release_start.wait(EVENT_TIMEOUT):
                    raise TimeoutError("validator admission gate was not released")

            def join(self, timeout=None) -> None:
                del timeout
                self.joined = True

            def is_alive(self) -> bool:
                return False

        original_thread = threading.Thread
        start_done = threading.Event()
        stop_done = threading.Event()
        stop_result = []

        def run_start() -> None:
            validator.start_monitoring()
            start_done.set()

        def run_stop() -> None:
            stop_result.append(validator.stop_monitoring(wait=1.0))
            stop_done.set()

        with patch.object(self.engine_globals["threading"], "Thread", FakeThread):
            starter = original_thread(target=run_start, daemon=True)
            starter.start()
            self._wait(entered_start, "validator did not reach Thread.start")
            stopper = original_thread(target=run_stop, daemon=True)
            stopper.start()
            release_start.set()
            starter.join(EVENT_TIMEOUT)
            stopper.join(EVENT_TIMEOUT)

        self.assertTrue(start_done.is_set())
        self.assertTrue(stop_done.is_set())
        self.assertEqual(stop_result, [True])
        self.assertEqual(len(fake_threads), 1)

    def test_partial_validator_start_failure_drains_started_monitor(self) -> None:
        tuner = self.state.tuners["T1"]
        validator_cls = self.engine_globals["StreamValidator"]
        validator = validator_cls(
            "T1",
            tuner.buffer_file,
            self.settings,
            tuner,
            tuner.writer_gen,
        )
        fake_threads = []

        class FakeThread:
            def __init__(self, *, target, daemon: bool, name: str) -> None:
                self.target = target
                self.daemon = daemon
                self.name = name
                self.alive = False
                self.joined = False
                fake_threads.append(self)

            def start(self) -> None:
                if len(fake_threads) == 2:
                    raise RuntimeError("synthetic second monitor failure")
                self.alive = True

            def join(self, timeout=None) -> None:
                del timeout
                self.joined = True
                self.alive = False

            def is_alive(self) -> bool:
                return self.alive

        with patch.object(self.engine_globals["threading"], "Thread", FakeThread):
            with self.assertRaisesRegex(RuntimeError, "second monitor"):
                validator.start_monitoring()

        self.assertEqual(len(fake_threads), 2)
        self.assertTrue(fake_threads[0].joined)
        self.assertFalse(fake_threads[0].is_alive())
        self.assertTrue(validator._stop_event.is_set())

    def test_validator_interrupted_before_started_publication_fails_closed(self) -> None:
        tuner = self.state.tuners["T1"]
        validator_cls = self.engine_globals["StreamValidator"]
        validator = validator_cls(
            "T1",
            tuner.buffer_file,
            self.settings,
            tuner,
            tuner.writer_gen,
        )
        child_reached_publication = threading.Event()
        release_publication = threading.Event()
        self.release_events.append(release_publication)
        original_thread = threading.Thread
        created_threads = []

        class DelayedStartedEvent:
            def __init__(self) -> None:
                self._published = threading.Event()

            def is_set(self) -> bool:
                return self._published.is_set()

            def set(self) -> None:
                child_reached_publication.set()
                if not release_publication.wait(EVENT_TIMEOUT):
                    raise TimeoutError("validator publication gate was not released")
                self._published.set()

            def wait(self, timeout=None) -> bool:
                del timeout
                raise SystemExit(143)

        class DelayedPublicationThread(original_thread):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self._started = DelayedStartedEvent()
                created_threads.append(self)

        try:
            with (
                patch.object(
                    self.engine_globals["threading"],
                    "Thread",
                    DelayedPublicationThread,
                ),
                patch.dict(
                    self.engine_globals,
                    {"_validator_drain_timeout": lambda _settings: 0.02},
                ),
            ):
                with self.assertRaisesRegex(SystemExit, "143"):
                    validator.start_monitoring()

            self.assertEqual(len(created_threads), 1)
            self._wait(
                child_reached_publication,
                "native validator never reached _started publication",
            )
            self.assertTrue(validator._stop_event.is_set())
            self.assertFalse(validator.stop_monitoring(wait=0.02))

            release_publication.set()
            self.assertTrue(validator.stop_monitoring(wait=EVENT_TIMEOUT))
            self.assertFalse(validator._starting_threads)
        finally:
            release_publication.set()
            for thread in created_threads:
                if thread.ident is not None:
                    thread.join(timeout=EVENT_TIMEOUT)




    def test_disconnect_after_command_build_is_fenced_before_popen(self) -> None:
        tuner = self.state.tuners["T1"]
        tuner.settings = replace(self.settings, validator_enabled=False)
        build_entered = threading.Event()
        release_build = threading.Event()
        self.release_events.append(release_build)
        result: list[bool] = []

        def gated_mux(*_args, **_kwargs):
            build_entered.set()
            if not release_build.wait(EVENT_TIMEOUT):
                raise TimeoutError("command-build gate was not released")
            return ["-f", "mpegts", "pipe:1"]

        def run_spawn() -> None:
            result.append(
                self.Engine._spawn_backend(
                    "T1",
                    expected_session_gen=1,
                    expected_writer_gen=1,
                )
            )

        with (
            patch.object(self.Engine, "_mux_output_args", side_effect=gated_mux),
            patch.object(
                self.engine_globals["subprocess"],
                "Popen",
            ) as mocked_popen,
        ):
            thread = threading.Thread(target=run_spawn, daemon=True)
            thread.start()
            try:
                self._wait(build_entered, "spawn never reached command build")
                with tuner.lock:
                    tuner.session_gen += 1
                    tuner.writer_gen += 1
                    tuner.status = "DEAD"
                    tuner.lifecycle = self.StreamState.TERMINATING
                release_build.set()
                thread.join(EVENT_TIMEOUT)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result, [False])
                mocked_popen.assert_not_called()
            finally:
                release_build.set()
                thread.join(EVENT_TIMEOUT)

    def test_stale_setup_exception_cannot_teardown_successor_writer(self) -> None:
        tuner = self.state.tuners["T1"]
        tuner.settings = replace(self.settings, validator_enabled=False)
        build_entered = threading.Event()
        release_build = threading.Event()
        self.release_events.append(release_build)
        result: list[bool] = []
        successor_process = object()

        def gated_mux(*_args, **_kwargs):
            build_entered.set()
            if not release_build.wait(EVENT_TIMEOUT):
                raise TimeoutError("command-build gate was not released")
            raise RuntimeError("stale builder failed")

        def run_spawn() -> None:
            result.append(
                self.Engine._spawn_backend(
                    "T1",
                    expected_session_gen=1,
                    expected_writer_gen=1,
                )
            )

        with (
            patch.object(self.Engine, "_mux_output_args", side_effect=gated_mux),
            patch.object(self.Engine, "kill_backend") as kill,
        ):
            thread = threading.Thread(target=run_spawn, daemon=True)
            thread.start()
            try:
                self._wait(build_entered, "spawn never reached command build")
                with tuner.lock:
                    self.assertEqual(tuner.writer_gen, 2)
                    tuner.writer_gen = 3
                    tuner.ffmpeg_proc = successor_process
                    tuner.lifecycle = self.StreamState.RUNNING
                    tuner.status = "STREAMING"
                release_build.set()
                thread.join(EVENT_TIMEOUT)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result, [False])
                self.assertIs(tuner.ffmpeg_proc, successor_process)
                kill.assert_not_called()
            finally:
                release_build.set()
                thread.join(EVENT_TIMEOUT)

    def test_stale_worker_cannot_touch_or_release_new_session_owner(self) -> None:
        tuner = self.state.tuners["T1"]
        old_process = object()
        replacement_process = object()
        tuner.ffmpeg_proc = old_process
        tuner.writer_done_event.set()
        old_ticket = self.Engine._claim_recovery("T1")
        self.assertIsNotNone(old_ticket)
        assert old_ticket is not None

        gate = GateLock()
        tuner.termination_lock = gate  # type: ignore[assignment]
        self.release_events.append(gate.release)
        callback = Mock()

        with patch.object(ManagedProcess, "terminate_tree") as terminate_tree:
            try:
                self.assertTrue(
                    self.Engine._dispatch_recovery(old_ticket, "old", callback)
                )
                self._wait(
                    gate.entered,
                    "old recovery never reached the termination lock",
                )

                with tuner.lock:
                    tuner.session_gen += 1
                    tuner.writer_gen += 1
                    tuner.recovery_sequence += 1
                    tuner.active_recovery_token = 0
                    tuner.cleanup_scheduled = False
                    tuner.lifecycle = self.StreamState.RUNNING
                    tuner.status = "STREAMING"
                    tuner.ffmpeg_proc = replacement_process

                new_ticket = self.Engine._claim_recovery("T1")
                self.assertIsNotNone(new_ticket)
                assert new_ticket is not None

                gate.release.set()
                self._join_workers()

                terminate_tree.assert_not_called()
                callback.assert_not_called()
                self.assertIs(tuner.ffmpeg_proc, replacement_process)
                self.assertTrue(tuner.cleanup_scheduled)
                self.assertEqual(
                    tuner.active_recovery_token,
                    new_ticket.token,
                )
                self.Engine._release_recovery(tuner, new_ticket)
            finally:
                gate.release.set()
                self._join_workers()


    def test_delayed_respawn_is_generation_and_owner_fenced(self) -> None:
        tuner = self.state.tuners["T1"]

        def set_respawn(
            session_gen: int,
            writer_gen: int,
            deadline: float,
            mode: str = "SLATE",
        ) -> None:
            tuner.respawn_after = deadline
            tuner.respawn_session_gen = session_gen
            tuner.respawn_writer_gen = writer_gen
            tuner.respawn_mode = mode

        def assert_cleared() -> None:
            self.assertEqual(tuner.respawn_after, 0.0)
            self.assertEqual(tuner.respawn_session_gen, 0)
            self.assertEqual(tuner.respawn_writer_gen, 0)
            self.assertEqual(tuner.respawn_mode, "UPSTREAM")

        with patch.object(
            self.Engine,
            "_spawn_backend",
            return_value=True,
        ) as spawn:
            tuner.session_gen = 2
            tuner.writer_gen = 2

            set_respawn(1, 1, deadline=100.0)
            self.assertTrue(self.Engine._service_respawn("T1", tuner, now=10.0))
            spawn.assert_not_called()
            assert_cleared()

            set_respawn(2, 2, deadline=5.0)
            tuner.cleanup_scheduled = True
            tuner.active_recovery_token = 99
            self.assertTrue(self.Engine._service_respawn("T1", tuner, now=10.0))
            spawn.assert_not_called()
            assert_cleared()

            tuner.cleanup_scheduled = False
            tuner.active_recovery_token = 0
            set_respawn(2, 2, deadline=5.0)
            self.assertTrue(self.Engine._service_respawn("T1", tuner, now=10.0))
            spawn.assert_called_once_with(
                "T1",
                mode="SLATE",
                expected_session_gen=2,
                expected_writer_gen=2,
            )
            assert_cleared()

    def test_failed_process_termination_retries_before_recovery_callback(self) -> None:
        tuner = self.state.tuners["T1"]
        process = object()
        tuner.ffmpeg_proc = process
        tuner.writer_done_event.set()
        ticket = self.Engine._claim_recovery("T1")
        self.assertIsNotNone(ticket)
        assert ticket is not None
        callback = Mock()
        termination_results = iter(
            (
                SimpleNamespace(exited=False),
                SimpleNamespace(exited=True),
            )
        )

        with (
            patch.object(
                ManagedProcess,
                "terminate_tree",
                side_effect=lambda *_args, **_kwargs: next(termination_results),
            ) as terminate_tree,
            patch.object(ManagedProcess, "close_pipes") as close_pipes,
        ):
            self.assertTrue(
                self.Engine._dispatch_recovery(ticket, "failed-kill", callback)
            )
            self._join_workers()

        self.assertEqual(terminate_tree.call_count, 2)
        close_pipes.assert_called_once_with(process)
        callback.assert_called_once_with(tuner, ticket)
        self.assertIsNone(tuner.ffmpeg_proc)
        self.assertEqual(tuner.lifecycle, self.StreamState.STARTING)


    def test_setup_failure_teardown_handoff_retries_without_prior_owner(self) -> None:
        tuner = self.state.tuners["T1"]
        tuner.settings = replace(self.settings, validator_enabled=False)
        teardown_results = iter((False, True))

        with (
            patch.object(
                self.Engine,
                "_mux_output_args",
                side_effect=RuntimeError("synthetic setup failure"),
            ),
            patch.object(
                self.Engine,
                "kill_backend",
                side_effect=lambda *_args, **_kwargs: next(teardown_results),
            ) as kill,
        ):
            result = self.Engine._spawn_backend(
                "T1",
                expected_session_gen=1,
                expected_writer_gen=1,
            )
            self.assertFalse(result)
            self._join_workers()

        self.assertEqual(kill.call_count, 2)
        self.assertEqual(tuner.writer_gen, 2)
        self.assertGreater(tuner.respawn_after, 0.0)
        self.assertEqual(tuner.respawn_writer_gen, 2)
        self.assertFalse(tuner.cleanup_scheduled)
        self.assertEqual(tuner.active_recovery_token, 0)


    def test_writer_thread_start_failure_kills_process_and_schedules_retry(self) -> None:
        tuner = self.state.tuners["T1"]
        tuner.settings = replace(self.settings, validator_enabled=False)
        process = SimpleNamespace(
            stdout=io.BytesIO(b""),
            stderr=None,
            poll=lambda: None,
        )
        original_thread = threading.Thread

        class FailingWriterThread:
            def start(self) -> None:
                raise RuntimeError("synthetic writer Thread.start failure")

        def thread_factory(*args, **kwargs):
            if kwargs.get("name") == "writer-T1":
                return FailingWriterThread()
            return original_thread(*args, **kwargs)

        with (
            patch.object(
                self.engine_globals["subprocess"],
                "Popen",
                return_value=process,
            ),
            patch.object(
                self.engine_globals["threading"],
                "Thread",
                side_effect=thread_factory,
            ),
            patch.object(
                ManagedProcess,
                "terminate_tree",
                return_value=SimpleNamespace(exited=True),
            ) as terminate_tree,
            patch.object(ManagedProcess, "close_pipes") as close_pipes,
        ):
            result = self.Engine._spawn_backend(
                "T1",
                expected_session_gen=1,
                expected_writer_gen=1,
            )

        self.assertFalse(result)
        terminate_tree.assert_called_once()
        close_pipes.assert_called_once_with(process)
        self.assertIsNone(tuner.ffmpeg_proc)
        self.assertEqual(tuner.writer_gen, 2)
        self.assertEqual(tuner.lifecycle, self.StreamState.STARTING)
        self.assertGreater(tuner.respawn_after, 0.0)
        self.assertEqual(tuner.respawn_writer_gen, 2)

    def test_final_kill_invalidates_and_joins_validator_generation(self) -> None:
        tuner = self.state.tuners["T1"]
        waits: list[float] = []
        observed_generations: list[int] = []

        class Validator:
            def stop_monitoring(self, wait: float = 0.0) -> bool:
                waits.append(wait)
                observed_generations.append(tuner.writer_gen)
                return wait > 0.0

        validator = Validator()
        tuner.validator = validator  # type: ignore[assignment]

        self.assertTrue(self.Engine.kill_backend(tuner, final=True))
        self.assertEqual(tuner.writer_gen, 2)
        self.assertEqual(tuner.lifecycle, self.StreamState.IDLE)
        self.assertEqual(tuner.status, "DEAD")
        self.assertIsNone(tuner.validator)
        self.assertEqual(waits[0], 0.0)
        self.assertGreaterEqual(waits[-1], 1.0)
        self.assertTrue(observed_generations)
        self.assertTrue(all(generation == 2 for generation in observed_generations))

    def test_final_kill_rejects_a_stale_exact_generation(self) -> None:
        tuner = self.state.tuners["T1"]
        process = object()
        tuner.ffmpeg_proc = process

        with patch.object(ManagedProcess, "terminate_tree") as terminate_tree:
            self.assertFalse(
                self.Engine.kill_backend(
                    tuner,
                    final=True,
                    expected_session_gen=1,
                    expected_writer_gen=99,
                )
            )

        terminate_tree.assert_not_called()
        self.assertIs(tuner.ffmpeg_proc, process)
        self.assertEqual(tuner.writer_gen, 1)
        self.assertEqual(tuner.status, "STREAMING")

    def test_final_stall_fence_is_idempotent_across_teardown_retry(self) -> None:
        tuner = self.state.tuners["T1"]
        tuner.status = "STALLED"
        tuner.stall_since = 1.0
        tuner.stall_writer_gen = 1
        tuner.ffmpeg_proc = object()
        tuner.writer_done_event.set()
        self.state.active_stalls = 1
        results = iter(
            (
                SimpleNamespace(exited=False),
                SimpleNamespace(exited=True),
            )
        )

        with (
            patch.object(
                ManagedProcess,
                "terminate_tree",
                side_effect=lambda *_args, **_kwargs: next(results),
            ),
            patch.object(ManagedProcess, "close_pipes"),
        ):
            self.assertFalse(self.Engine.kill_backend(tuner, final=True))
            self.assertEqual(tuner.writer_gen, 2)
            self.assertEqual(self.state.active_stalls, 0)
            self.assertEqual(tuner.status, "DEAD")

            self.assertTrue(self.Engine.kill_backend(tuner, final=True))

        self.assertEqual(tuner.writer_gen, 2)
        self.assertEqual(self.state.active_stalls, 0)
        self.assertEqual(tuner.status, "DEAD")
        self.assertEqual(tuner.lifecycle, self.StreamState.IDLE)

    def test_final_stop_retries_exact_generation_and_resets_once(self) -> None:
        tuner = self.state.tuners["T1"]
        process = object()
        tuner.ffmpeg_proc = process
        tuner.writer_done_event.set()
        tuner.buffer_file.write_bytes(b"media")
        results = iter(
            (
                SimpleNamespace(exited=False),
                SimpleNamespace(exited=True),
            )
        )

        with (
            patch.object(
                ManagedProcess,
                "terminate_tree",
                side_effect=lambda *_args, **_kwargs: next(results),
            ) as terminate_tree,
            patch.object(ManagedProcess, "close_pipes") as close_pipes,
        ):
            self.Engine.stop_stream("T1")
            self._join_workers()

        self.assertEqual(terminate_tree.call_count, 2)
        close_pipes.assert_called_once_with(process)
        self.assertEqual(tuner.writer_gen, 2)
        self.assertEqual(tuner.status, "IDLE")
        self.assertEqual(tuner.lifecycle, self.StreamState.IDLE)
        self.assertFalse(tuner.cleanup_scheduled)
        self.assertEqual(tuner.active_recovery_token, 0)
        self.assertFalse(tuner.buffer_file.exists())

        self.Engine.stop_stream("T1")
        self.assertEqual(terminate_tree.call_count, 2)

    def test_unjoined_validator_fences_final_storage_retirement(self) -> None:
        tuner = self.state.tuners["T1"]

        class Validator:
            def stop_monitoring(self, wait: float = 0.0) -> bool:
                del wait
                return False

        validator = Validator()
        tuner.validator = validator  # type: ignore[assignment]

        self.assertFalse(self.Engine.kill_backend(tuner, final=True))
        self.assertEqual(tuner.writer_gen, 2)
        self.assertEqual(tuner.lifecycle, self.StreamState.TERMINATING)
        self.assertIs(tuner.validator, validator)
        self.assertFalse(tuner.cleanup_scheduled)
        self.assertEqual(tuner.active_recovery_token, 0)

    def test_writer_drain_precedes_pipe_close_and_recovery_callback(self) -> None:
        tuner = self.state.tuners["T1"]
        process = object()
        drain = WriterDrainGate()
        tuner.ffmpeg_proc = process
        tuner.writer_done_event = drain  # type: ignore[assignment]
        ticket = self.Engine._claim_recovery("T1")
        self.assertIsNotNone(ticket)
        assert ticket is not None
        order: list[str] = []

        def terminate(*_args, **_kwargs):
            order.append("terminate")
            return SimpleNamespace(exited=True)

        def close(_process) -> None:
            order.append("close-pipes")

        def callback(_tuner, _ticket) -> None:
            order.append("callback")

        with (
            patch.object(ManagedProcess, "terminate_tree", side_effect=terminate),
            patch.object(ManagedProcess, "close_pipes", side_effect=close),
        ):
            try:
                self.assertTrue(
                    self.Engine._dispatch_recovery(ticket, "writer-drain", callback)
                )
                self._wait(drain.waiting, "backend teardown never waited for writer")
                self.assertEqual(order, ["terminate"])

                order.append("writer-done")
                drain.set()
                self._join_workers()
            finally:
                drain.set()
                self._join_workers()

        self.assertEqual(
            order,
            ["terminate", "writer-done", "close-pipes", "callback"],
        )

    def test_reader_admission_closes_atomically_before_shutdown_drain(self) -> None:
        path = self.buffer_dir / "T1-g0001.ts"
        condition = self.engine_globals["_BUFFER_READER_CONDITION"]
        acquire = self.engine_globals["_buffer_reader_acquire"]
        close_and_wait = self.engine_globals[
            "_close_buffer_reader_admission_and_wait"
        ]
        with condition:
            self.engine_globals["_BUFFER_READER_ADMISSION_OPEN"] = True
        try:
            self.assertTrue(close_and_wait(0.0))
            self.assertFalse(acquire(path))
            self.assertTrue(close_and_wait(0.0))
        finally:
            with condition:
                self.engine_globals["_BUFFER_READER_ADMISSION_OPEN"] = True

    def test_retired_generation_rejects_reader_during_delete(self) -> None:
        path = self.buffer_dir / "T1-g0001"
        path.mkdir()
        child = path / "chunk.ts"
        child.write_bytes(b"media")
        entered_delete = threading.Event()
        release_delete = threading.Event()
        self.release_events.append(release_delete)
        result: list[tuple[bool, str]] = []
        item = self.engine_globals["RetiredBufferPath"](
            "T1", path, 0.0, 0.0
        )

        def gated_rmtree(_path) -> None:
            entered_delete.set()
            if not release_delete.wait(EVENT_TIMEOUT):
                raise TimeoutError("retired-delete gate was not released")

        def remove() -> None:
            result.append(
                self.engine_globals["_remove_retired_buffer_path"](item)
            )

        with patch.object(
            self.engine_globals["shutil"],
            "rmtree",
            side_effect=gated_rmtree,
        ):
            worker = threading.Thread(target=remove, daemon=True)
            worker.start()
            self._wait(entered_delete, "retired generation did not enter delete")
            self.assertFalse(
                self.engine_globals["_buffer_reader_acquire"](child)
            )
            release_delete.set()
            worker.join(timeout=EVENT_TIMEOUT)

        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [(True, "")])

    def test_setup_teardown_exception_hands_off_exact_generation(self) -> None:
        tuner = self.state.tuners["T1"]
        tuner.settings = replace(self.settings, validator_enabled=False)

        with (
            patch.object(
                self.Engine,
                "_mux_output_args",
                side_effect=RuntimeError("synthetic setup failure"),
            ),
            patch.object(
                self.Engine,
                "kill_backend",
                side_effect=(RuntimeError("synthetic teardown failure"), True),
            ) as kill,
        ):
            self.assertFalse(
                self.Engine._spawn_backend(
                    "T1",
                    expected_session_gen=1,
                    expected_writer_gen=1,
                )
            )
            self._join_workers()

        self.assertEqual(kill.call_count, 2)
        self.assertEqual(tuner.writer_gen, 2)
        self.assertGreater(tuner.respawn_after, 0.0)
        self.assertEqual(tuner.respawn_writer_gen, 2)
        self.assertFalse(tuner.cleanup_scheduled)

    def test_final_stop_exception_retries_exact_generation(self) -> None:
        tuner = self.state.tuners["T1"]
        tuner.buffer_file.write_bytes(b"media")
        calls = 0

        def final_kill(session, **_kwargs) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("synthetic final teardown failure")
            session.status = "DEAD"
            session.lifecycle = self.StreamState.IDLE
            return True

        with patch.object(
            self.Engine,
            "kill_backend",
            side_effect=final_kill,
        ) as kill:
            self.Engine.stop_stream("T1")
            self._join_workers()

        self.assertEqual(kill.call_count, 2)
        self.assertEqual(tuner.writer_gen, 2)
        self.assertEqual(tuner.status, "IDLE")
        self.assertEqual(tuner.lifecycle, self.StreamState.IDLE)
        self.assertFalse(tuner.cleanup_scheduled)
        self.assertFalse(tuner.buffer_file.exists())

    def test_shutdown_final_worker_start_failure_uses_inline_fallback(self) -> None:
        tuner = self.state.tuners["T1"]
        self.state.tuners = {"T1": tuner}
        original_thread = threading.Thread

        class FailingThread:
            def start(self) -> None:
                raise RuntimeError("synthetic final worker failure")

            def is_alive(self) -> bool:
                return False

        def thread_factory(*args, **kwargs):
            if kwargs.get("name") == "final-kill-T1":
                return FailingThread()
            return original_thread(*args, **kwargs)

        def final_kill(session, **_kwargs) -> bool:
            session.status = "DEAD"
            session.lifecycle = self.StreamState.IDLE
            return True

        with (
            patch.object(
                self.engine_globals["threading"],
                "Thread",
                side_effect=thread_factory,
            ),
            patch.object(
                self.Engine,
                "kill_backend",
                side_effect=final_kill,
            ) as kill,
        ):
            self.assertTrue(self.Engine.kill_all_backends())

        kill.assert_called_once()
        self.assertEqual(tuner.status, "DEAD")

    def test_shutdown_retry_worker_start_failure_uses_inline_fallback(self) -> None:
        tuner = self.state.tuners["T1"]
        self.state.tuners = {"T1": tuner}
        original_thread = threading.Thread
        calls = 0

        class FailingThread:
            def start(self) -> None:
                raise RuntimeError("synthetic final retry worker failure")

            def is_alive(self) -> bool:
                return False

        def thread_factory(*args, **kwargs):
            if kwargs.get("name") == "final-kill-retry-T1":
                return FailingThread()
            return original_thread(*args, **kwargs)

        def final_kill(session, **_kwargs) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                return False
            session.status = "DEAD"
            session.lifecycle = self.StreamState.IDLE
            return True

        with (
            patch.object(
                self.engine_globals["threading"],
                "Thread",
                side_effect=thread_factory,
            ),
            patch.object(
                self.Engine,
                "kill_backend",
                side_effect=final_kill,
            ),
        ):
            self.assertTrue(self.Engine.kill_all_backends())

        self.assertEqual(calls, 2)
        self.assertEqual(tuner.status, "DEAD")

    def test_shutdown_backend_exception_returns_false_without_escaping(self) -> None:
        tuner = self.state.tuners["T1"]
        self.state.tuners = {"T1": tuner}

        with patch.object(
            self.Engine,
            "kill_backend",
            side_effect=RuntimeError("synthetic shutdown teardown failure"),
        ):
            self.assertFalse(self.Engine.kill_all_backends())

        self.assertEqual(tuner.status, "STREAMING")

    def test_start_admission_rechecks_finalizer_generation(self) -> None:
        tuner = self.state.tuners["T1"]
        # Admission now rejects missing IDs before touching the tuner. This
        # race exercises a resolved channel reaching the existing drain gate.
        lineup = patch.dict(self.engine_globals, UPSTREAM_LINEUP={
            "1": {"name": tuner.channel_name, "url": tuner.upstream_url},
        })
        lineup.start()
        self.addCleanup(lineup.stop)
        tuner.status = "TUNING"
        tuner.lifecycle = self.StreamState.STARTING
        entered_drain = threading.Event()
        release_drain = threading.Event()
        self.release_events.append(release_drain)
        failures: list[BaseException] = []

        class GatedValidator:
            def stop_monitoring(self, wait: float = 0.0) -> bool:
                del wait
                entered_drain.set()
                if not release_drain.wait(EVENT_TIMEOUT):
                    raise TimeoutError("validator gate was not released")
                return True

        tuner.validator = GatedValidator()  # type: ignore[assignment]

        def start() -> None:
            try:
                self.Engine.start_stream("T1", "1", "127.0.0.1", "ts")
            except BaseException as exc:
                failures.append(exc)

        worker = threading.Thread(target=start, daemon=True)
        worker.start()
        self._wait(entered_drain, "start admission did not enter validator drain")
        with tuner.lock:
            tuner.session_gen += 1
            tuner.writer_gen += 1
            tuner.status = "DEAD"
            tuner.lifecycle = self.StreamState.TERMINATING
            tuner.cleanup_scheduled = True
            tuner.active_recovery_token = 99
        release_drain.set()
        worker.join(timeout=EVENT_TIMEOUT)

        self.assertFalse(worker.is_alive())
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], RuntimeError)
        self.assertEqual(tuner.status, "DEAD")
        self.assertEqual(tuner.lifecycle, self.StreamState.TERMINATING)
        self.assertTrue(tuner.cleanup_scheduled)
        self.assertEqual(tuner.active_recovery_token, 99)

    def test_stale_start_rollback_cannot_erase_finalizer(self) -> None:
        tuner = self.state.tuners["T1"]
        tuner.session_gen = 3
        tuner.writer_gen = 4
        tuner.status = "DEAD"
        tuner.lifecycle = self.StreamState.TERMINATING
        tuner.cleanup_scheduled = True
        tuner.active_recovery_token = 7

        rolled_back = self.Engine._rollback_start_failure(
            tuner,
            "1",
            reservation_session_gen=1,
            reservation_writer_gen=1,
        )

        self.assertFalse(rolled_back)
        self.assertEqual(tuner.status, "DEAD")
        self.assertEqual(tuner.lifecycle, self.StreamState.TERMINATING)
        self.assertTrue(tuner.cleanup_scheduled)
        self.assertEqual(tuner.active_recovery_token, 7)

    def test_signal_during_recovery_worker_start_is_not_swallowed(self) -> None:
        tuner = self.state.tuners["T1"]
        ticket = self.Engine._claim_recovery("T1")
        self.assertIsNotNone(ticket)
        assert ticket is not None

        with patch.object(
            self.app,
            "start_worker",
            side_effect=SystemExit(143),
        ):
            with self.assertRaisesRegex(SystemExit, "143"):
                self.Engine._dispatch_recovery(
                    ticket,
                    "signal-test",
                    lambda *_args: None,
                    inline_fallback=True,
                )

        self.assertTrue(tuner.cleanup_scheduled)
        self.assertEqual(tuner.active_recovery_token, ticket.token)
        self.Engine._release_recovery(tuner, ticket)

    def test_stale_setup_failure_releases_only_captured_writer_event(self) -> None:
        tuner = self.state.tuners["T1"]
        failed_writer_done = threading.Event()
        successor_writer_done = threading.Event()

        def fail_after_claim(*_args, **kwargs):
            context = kwargs["_spawn_context"]
            context["session_gen"] = 1
            context["writer_gen"] = 2
            context["writer_done_event"] = failed_writer_done
            with tuner.lock:
                tuner.session_gen = 2
                tuner.writer_gen = 3
                tuner.writer_done_event = successor_writer_done
                tuner.status = "DEAD"
                tuner.lifecycle = self.StreamState.TERMINATING
                tuner.cleanup_scheduled = True
                tuner.active_recovery_token = 9
            raise RuntimeError("synthetic stale writer-start failure")

        with patch.object(
            self.Engine,
            "_spawn_backend_owned",
            side_effect=fail_after_claim,
        ):
            self.assertFalse(self.Engine._spawn_backend("T1"))

        self.assertTrue(failed_writer_done.is_set())
        self.assertFalse(successor_writer_done.is_set())
        self.assertIs(tuner.writer_done_event, successor_writer_done)



if __name__ == "__main__":
    unittest.main()
