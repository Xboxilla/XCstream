"""Application ownership and immutable media-generation settings."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class SessionSettings:
    """Media-generation settings frozen when a tuner session is admitted."""

    output_format: str
    ffmpeg_path: str
    ffprobe_path: str
    upstream_user_agent: str
    audio_codec: str
    audio_bitrate: str
    check_interval: float
    process_terminate_timeout_secs: float
    validator_enabled: bool
    validator_settle_secs: float
    validator_dead_air_ticks: int
    validator_probe_interval: float
    validator_probe_timeout: float
    validator_progress_period: float
    validator_progress_stale_secs: float
    max_buffer_bytes: int
    min_serve_bytes: int
    stream_map_timeout: float
    drop_retry_delay: int
    codec_max_strikes: int
    cornered_reprobe: float
    stall_detect_ticks: int
    stall_active_restart: int

    @classmethod
    def from_config(cls, config: Any, output_format: str) -> "SessionSettings":
        return cls(
            output_format="ts",
            ffmpeg_path=str(config.runtime_ffmpeg_path),
            ffprobe_path=str(config.runtime_ffprobe_path),
            upstream_user_agent=str(getattr(config, "runtime_user_agent", config.upstream_user_agent)),
            audio_codec="copy",
            audio_bitrate="128k",
            check_interval=float(config.check_interval),
            process_terminate_timeout_secs=float(config.process_terminate_timeout_secs),
            validator_enabled=bool(config.validator_enabled),
            validator_settle_secs=float(config.validator_settle_secs),
            validator_dead_air_ticks=int(config.validator_dead_air_ticks),
            validator_probe_interval=float(config.validator_probe_interval),
            validator_probe_timeout=float(config.validator_probe_timeout),
            validator_progress_period=float(config.validator_progress_period),
            validator_progress_stale_secs=float(config.validator_progress_stale_secs),
            max_buffer_bytes=int(config.max_buffer_bytes),
            min_serve_bytes=int(config.min_serve_bytes),
            stream_map_timeout=float(config.stream_map_timeout),
            drop_retry_delay=int(config.drop_retry_delay),
            codec_max_strikes=int(config.codec_max_strikes),
            cornered_reprobe=float(config.cornered_reprobe),
            stall_detect_ticks=int(config.stall_detect_ticks),
            stall_active_restart=int(config.stall_active_restart),
        )


    # Consumers can accept either Config (overrides) or an already frozen
    # SessionSettings (resolved values) without changing a live generation.
    @property
    def runtime_ffmpeg_path(self) -> str:
        return self.ffmpeg_path

    @property
    def runtime_ffprobe_path(self) -> str:
        return self.ffprobe_path

    @property
    def runtime_user_agent(self) -> str:
        return self.upstream_user_agent


@dataclass
class XCstreamApp:
    """Small composition root for process-wide lifecycle, not a state catch-all."""

    shutdown_event: threading.Event = field(default_factory=threading.Event)
    _closers: list[tuple[str, Callable[[], None]]] = field(default_factory=list)
    _workers: set[threading.Thread] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def request_shutdown(self) -> None:
        # Called only from ordinary execution/atexit, never directly from the
        # POSIX signal callback: threading.Event.set() owns an internal lock.
        # Worker actions recheck this fence before teardown, mutation,
        # scheduling, and spawning.
        self.shutdown_event.set()

    def wait(self, timeout: float) -> bool:
        return self.shutdown_event.wait(max(0.0, timeout))

    def register_closer(self, name: str, closer: Callable[[], None]) -> None:
        with self._lock:
            self._closers.append((str(name), closer))

    def start_worker(
        self,
        name: str,
        target: Callable[[], None],
    ) -> threading.Thread | None:
        """Start one application-owned daemon worker unless shutdown began.

        Recovery work is deliberately asynchronous so one slow media teardown
        cannot block unrelated tuners. Tracking those workers here gives
        shutdown a bounded opportunity to drain them and prevents new work from
        being admitted after the shutdown fence is raised.
        """

        def run_owned() -> None:
            try:
                # Deferred signal shutdown (or another application thread) can
                # raise the shutdown fence after the caller's admission check
                # but before Thread.start() runs.
                # Do not enter user work if that happened.
                if self.shutdown_event.is_set():
                    return
                target()
            finally:
                with self._lock:
                    self._workers.discard(threading.current_thread())

        with self._lock:
            if self.shutdown_event.is_set():
                return None
            thread = threading.Thread(
                target=run_owned,
                daemon=True,
                name=str(name),
            )
            # Thread construction can execute user-supplied or platform code.
            # Recheck the signal-safe fence before publishing the worker.
            if self.shutdown_event.is_set():
                return None
            self._workers.add(thread)
            try:
            # Start while the registry lock is held so ordinary shutdown cannot
            # observe a registered-but-unstarted Thread. A BaseException can
            # still interrupt native start publication; that uncertain entry is
            # deliberately retained and drained fail-closed below.
                thread.start()
            except Exception:
                if bool(getattr(thread, "is_alive", lambda: False)()):
                    # A custom/runtime start may raise after publishing a live
                    # worker. Preserve it for the shutdown drain.
                    self.shutdown_event.set()
                else:
                    self._workers.discard(thread)
                raise
            except BaseException:
                # SystemExit/KeyboardInterrupt can interrupt Thread.start()
                # after native creation but before _started/is_alive becomes
                # observable. Its state is uncertain, so never discard it.
                # Shutdown will either see run_owned remove it or fail its
                # bounded drain closed, preserving storage for safety.
                self.shutdown_event.set()
                raise
        return thread

    def join_workers(self, timeout: float) -> bool:
        """Wait a bounded time for application-owned workers to finish."""
        deadline = max(0.0, float(timeout))
        end = time.monotonic() + deadline
        while True:
            with self._lock:
                workers = [
                    worker for worker in self._workers
                    if worker is not threading.current_thread()
                ]
            if not workers:
                return True
            remaining = end - time.monotonic()
            if remaining <= 0.0:
                return False
            try:
                workers[0].join(timeout=remaining)
            except RuntimeError:
                # A signal may have interrupted Thread.start() before Python
                # published its started flag. Give a possibly native worker a
                # bounded chance to appear; an actually unstarted entry keeps
                # the drain false rather than being guessed safe.
                time.sleep(min(0.01, remaining))

    def active_worker_count(self) -> int:
        with self._lock:
            return len(self._workers)

    def close_registered(
        self,
        on_error: Callable[[str, BaseException], None] | None = None,
    ) -> None:
        with self._lock:
            closers = list(reversed(self._closers))
            self._closers.clear()
        for name, closer in closers:
            try:
                closer()
            except BaseException as exc:
                if on_error is not None:
                    on_error(name, exc)
