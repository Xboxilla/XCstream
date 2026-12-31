from __future__ import annotations

import inspect
import json
import runpy
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from collections import deque
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xcstream.continuity import ContinuityProfile, FrontierEstimate
from xcstream.mux_telemetry import CommittedAccessPoint, CommittedPacketMarker
from xcstream.mux_telemetry import TELEMETRY_FORMAT
from xcstream.stall_continuity import (
    BoundedTSByteSpool,
    PrivateTSReentryObserver,
    ReentryState,
)
from xcstream.ts_handoff import TSContinuityStreamAdapter


def _frontier(end: Fraction, cadence: Fraction) -> FrontierEstimate:
    return FrontierEstimate(
        last_pts=end - cadence,
        estimated_end=end,
        cadence=cadence,
        uncertainty=Fraction(0),
        sample_count=12,
        confidence="STABLE",
        reason="fixture",
    )


def _profile() -> ContinuityProfile:
    return ContinuityProfile(
        video_codec="hevc",
        video_profile="Main",
        width=1280,
        height=720,
        frame_rate=Fraction(30_000, 1001),
        pixel_format="yuv420p",
        video_timebase=Fraction(1, 90_000),
        bit_depth=8,
        has_b_frames=0,
        decoder_config_fingerprint="video",
        encoder_mode="videotoolbox",
        quality_mode="best",
        audio_codec="aac",
        audio_timebase=Fraction(1, 90_000),
        sample_rate=48_000,
        channels=2,
        channel_layout="stereo",
        audio_config_fingerprint="audio",
        container="mpegts",
        mux_fingerprint="ts",
    )


class _GatedDeque(deque):
    """Pause one spool reader after its first yielded chunk."""

    def __init__(self, values, entered: threading.Event, resume: threading.Event):
        super().__init__(values)
        self._entered = entered
        self._resume = resume

    def __iter__(self):
        iterator = super().__iter__()
        first = True
        for value in iterator:
            if first:
                first = False
                self._entered.set()
                if not self._resume.wait(2.0):
                    raise TimeoutError("spool reader gate was not released")
            yield value


class BoundedTSByteSpoolConcurrencyTests(unittest.TestCase):
    def test_same_spool_append_and_read_are_serialized(self) -> None:
        spool = BoundedTSByteSpool(7, 188 * 64)
        self.assertTrue(spool.append(7, 0, b"a" * 188))
        self.assertTrue(spool.append(7, 188, b"b" * 188))
        entered = threading.Event()
        resume = threading.Event()
        spool._chunks = _GatedDeque(spool._chunks, entered, resume)
        read_results: list[bytes | None] = []
        read_errors: list[BaseException] = []
        append_results: list[bool] = []

        def read() -> None:
            try:
                read_results.append(spool.bytes_from(7, 0))
            except BaseException as exc:
                read_errors.append(exc)

        def append() -> None:
            append_results.append(spool.append(7, 376, b"c" * 188))

        reader = threading.Thread(target=read, daemon=True)
        writer = threading.Thread(target=append, daemon=True)
        reader.start()
        self.assertTrue(entered.wait(1.0))
        writer.start()
        time.sleep(0.05)
        self.assertTrue(
            writer.is_alive(),
            "same-instance writer mutated the spool during iteration",
        )
        resume.set()
        reader.join(1.0)
        writer.join(1.0)
        self.assertFalse(reader.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertEqual(read_errors, [])
        self.assertEqual(read_results, [b"a" * 188 + b"b" * 188])
        self.assertEqual(append_results, [True])


class _Ledger:
    def __init__(self, access: CommittedAccessPoint | None, *, fenced: bool = False):
        self.access = access
        self.fenced = fenced

    def refresh(self) -> None:
        return None

    def snapshot(self):
        return SimpleNamespace(
            video_access_point=self.access,
            fenced=self.fenced,
        )


class _Worker:
    def __init__(self, markers: tuple[CommittedPacketMarker, ...]):
        self.markers = markers

    def snapshot(self):
        return SimpleNamespace(committed_packets=self.markers)


def _observer(
    *,
    access_pts: Fraction = Fraction(10),
    audio_pts: Fraction = Fraction(10),
    video_end: Fraction = Fraction(11),
    audio_end: Fraction = Fraction(11),
    with_access: bool = True,
) -> PrivateTSReentryObserver:
    generation = 7
    instance = PrivateTSReentryObserver.__new__(PrivateTSReentryObserver)
    instance.generation = generation
    instance._lock = threading.RLock()
    instance._video = _frontier(video_end, Fraction(1001, 30_000))
    instance._audio = _frontier(audio_end, Fraction(1920, 90_000))
    instance._baseline_video = Fraction(9)
    instance._baseline_audio = Fraction(9)
    instance._armed = True
    instance._spool = BoundedTSByteSpool(generation, 188 * 64)
    instance._spool.append(generation, 1000, b"\x47" + b"\x00" * (188 * 8 - 1))
    access = (
        CommittedAccessPoint(
            generation,
            50,
            access_pts,
            access_pts,
            1000,
            "fixture closed GOP",
        )
        if with_access else None
    )
    instance._ledger = _Ledger(access)
    audio = CommittedPacketMarker(
        generation,
        "audio",
        257,
        audio_pts,
        audio_pts,
        1188,
        1376,
        True,
        "fixture",
        "live:0",
        audio_pts,
        100,
        100,
    )
    instance._worker = _Worker((audio,))
    instance._packets = (audio,)
    return instance


class PrivateReentryGateTests(unittest.TestCase):
    def test_private_commit_av_frontiers_and_access_point_authorize_reentry(self) -> None:
        observer = _observer()
        decision = observer.evaluate(
            7,
            profile=_profile(),
            public_video_end=Fraction(10),
            public_audio_end=Fraction(10),
        )
        self.assertEqual(decision.state, ReentryState.READY)
        self.assertGreaterEqual(len(decision.payload), 188)

    def test_bytes_only_or_one_track_return_never_authorizes(self) -> None:
        observer = _observer(audio_end=Fraction(9))
        decision = observer.evaluate(
            7,
            profile=_profile(),
            public_video_end=Fraction(10),
            public_audio_end=Fraction(10),
        )
        self.assertEqual(decision.state, ReentryState.ACCUMULATING)

    def test_pathological_star_trek_timestamp_jump_stays_on_continuity(self) -> None:
        observer = _observer(
            access_pts=Fraction(988704333, 1_000_000),
            audio_pts=Fraction(10),
            video_end=Fraction(990),
        )
        decision = observer.evaluate(
            7,
            profile=_profile(),
            public_video_end=Fraction(19),
            public_audio_end=Fraction(19),
        )
        self.assertEqual(decision.state, ReentryState.ACCUMULATING)

    def test_packet_motion_without_decoder_safe_point_is_unknown(self) -> None:
        observer = _observer(with_access=False)
        decision = observer.evaluate(
            7,
            profile=_profile(),
            public_video_end=Fraction(10),
            public_audio_end=Fraction(10),
        )
        self.assertEqual(decision.state, ReentryState.UNKNOWN)

    def test_stale_generation_cannot_reenter(self) -> None:
        decision = _observer().evaluate(
            8,
            profile=_profile(),
            public_video_end=Fraction(10),
            public_audio_end=Fraction(10),
        )
        self.assertEqual(decision.state, ReentryState.UNKNOWN)

    def test_b_frames_and_stream_copy_profiles_abstain(self) -> None:
        profile = _profile()
        for changed in (
            ContinuityProfile(**{**profile.__dict__, "has_b_frames": 2}),
            ContinuityProfile(**{**profile.__dict__, "video_codec": "mpeg2video"}),
        ):
            with self.subTest(profile=changed):
                decision = _observer().evaluate(
                    7,
                    profile=changed,
                    public_video_end=Fraction(10),
                    public_audio_end=Fraction(10),
                )
                self.assertEqual(decision.state, ReentryState.UNKNOWN)

    def test_spool_is_bounded_and_missing_access_bytes_fail_closed(self) -> None:
        spool = BoundedTSByteSpool(7, 188 * 32)
        for index in range(48):
            self.assertTrue(spool.append(7, index * 188, b"\x47" + b"\x00" * 187))
        self.assertLessEqual(spool.byte_size, 188 * 32)
        self.assertIsNone(spool.bytes_from(7, 0))
        self.assertIsNotNone(spool.bytes_from(7, 47 * 188))


class EngineContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(str(entry), run_name="xcstream_stall_contract")
        cls.Engine = cls.module["Engine"]

    def test_existing_watchdog_remains_panic_and_restart_authority(self) -> None:
        activation = inspect.getsource(self.Engine._activate_sustained_ts_continuity)
        panic = inspect.getsource(self.Engine._schedule_stall_recycle)
        self.assertNotIn("stall_active_restart =", activation)
        self.assertNotIn("SIGKILL", activation)
        self.assertIn("stall_active_restart", panic)
        self.assertIn("_dispatch_recovery", panic)

    def test_beta_explicitly_abstains_from_unqualified_pass_through_reentry(self) -> None:
        source = inspect.getsource(self.Engine._activate_sustained_ts_continuity)
        self.assertIn("_PASS_THROUGH_SUSTAINED_REENTRY", source)
        self.assertFalse(self.module["_PASS_THROUGH_SUSTAINED_REENTRY"])
        self.assertIn("HWAccel.slate_cmd", source)
        self.assertIn("_spawn_ffmpeg_process", source)
        self.assertNotIn("subprocess.Popen", source)

    def test_publication_is_session_owned_and_no_tuner_is_admitted(self) -> None:
        source = inspect.getsource(self.Engine._start_ts_public_writer)
        activation = inspect.getsource(self.Engine._activate_sustained_ts_continuity)
        self.assertIn("session_generation", source)
        self.assertIn("ts_public_mode", source)
        self.assertNotIn("TUNER_POOL.acquire", activation)

    def test_absorbed_return_requires_bridge_reentry_gate(self) -> None:
        absorbed = inspect.getsource(self.module["_record_absorbed_stall"])
        writer = inspect.getsource(self.Engine._start_ts_public_writer)
        self.assertIn("continuity_bridge_active", absorbed)
        self.assertIn("kind == \"REJOIN\"", writer)
        self.assertIn("_record_absorbed_stall", writer)

    def test_11_and_42_second_absorbed_returns_keep_the_same_producer(self) -> None:
        absorbed = self.module["_record_absorbed_stall"]
        runtime_globals = absorbed.__globals__
        original_state = runtime_globals["_state"]
        original_log = runtime_globals["log"]
        try:
            runtime_globals["_state"] = SimpleNamespace(
                lock=threading.Lock(),
                active_stalls=1,
                total_absorbed=0,
            )
            runtime_globals["log"] = lambda *args, **kwargs: None
            for elapsed in (11, 42):
                with self.subTest(elapsed=elapsed):
                    tuner = self.module["TunerSession"](
                        f"T{elapsed}",
                        Path(f"/tmp/absorbed-{elapsed}.ts"),
                    )
                    producer = object()
                    tuner.ffmpeg_proc = producer
                    tuner.status = "STALLED"
                    tuner.lifecycle = self.module["StreamState"].RUNNING
                    tuner.session_gen = 2
                    tuner.writer_gen = 9
                    tuner.stall_writer_gen = 9
                    tuner.stall_since = 100.0
                    tuner.backend_mode = "UPSTREAM"
                    tuner.ts_public_mode = "LIVE"
                    self.assertTrue(
                        absorbed(
                            tuner,
                            "fixture re-entry",
                            100.0 + elapsed,
                        )
                    )
                    self.assertIs(tuner.ffmpeg_proc, producer)
                    self.assertEqual(tuner.writer_gen, 9)
                    self.assertEqual(tuner.status, "STREAMING")
                    runtime_globals["_state"].active_stalls = 1
        finally:
            runtime_globals["_state"] = original_state
            runtime_globals["log"] = original_log

    def test_over_45_second_recycle_cannot_retire_session_continuity_writer(self) -> None:
        tuner = self.module["TunerSession"]("T45", Path("/tmp/panic.ts"))
        tuner.settings = self.module["SessionSettings"].from_config(
            self.module["Config"](),
            "ts",
        )
        tuner.session_gen = 4
        tuner.writer_gen = 6
        tuner.status = "STALLED"
        tuner.lifecycle = self.module["StreamState"].RUNNING
        tuner.stall_since = time.monotonic() - 46
        tuner.stall_writer_gen = 6
        tuner.continuity_bridge_active = True
        public_writer_owner = object()
        tuner.ts_public_thread = public_writer_owner
        tuner.stderr_done_event.set()
        tuner.writer_done_event.set()

        class Proc:
            stderr = None

            @staticmethod
            def poll():
                return None

        tuner.ffmpeg_proc = Proc()
        with patch.object(
            self.module["ManagedProcess"],
            "terminate_tree",
            return_value=SimpleNamespace(exited=True),
        ), patch.object(
            self.module["ManagedProcess"],
            "close_pipes",
            return_value=None,
        ):
            self.assertTrue(
                self.Engine.kill_backend(
                    tuner,
                    expected_session_gen=4,
                    expected_writer_gen=6,
                )
            )
        self.assertIs(tuner.ts_public_thread, public_writer_owner)
        self.assertTrue(tuner.continuity_bridge_active)
        self.assertEqual(tuner.status, "STALLED")
        self.assertIsNone(tuner.ffmpeg_proc)

    def test_one_public_writer_never_mixes_withheld_upstream_and_continuity(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "ring.ts"
            tuner = self.module["TunerSession"]("T9", path)
            tuner.output_format = "ts"
            tuner.session_gen = 3
            tuner.writer_gen = 7
            tuner.status = "STREAMING"
            tuner.lifecycle = self.module["StreamState"].RUNNING
            tuner.settings = self.module["SessionSettings"].from_config(
                self.module["Config"](),
                "ts",
            )
            tuner.continuity_clock.reset(3)
            tuner.continuity_clock.begin_generation(3, 7)
            self.Engine._start_ts_public_writer(tuner, 3, tuner.settings)
            live = (b"\x47" + b"\x00" * 187) * 400
            tuner.ts_upstream_bytes_total = len(live)
            tuner.ts_public_queue.put(("UPSTREAM", 7, 0, 0, live))
            deadline = time.monotonic() + 2
            while tuner.writer_last_commit <= 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(path.read_bytes(), live)

            class BridgeWorker:
                def __init__(self):
                    self.payloads = []

                def submit_bytes(self, generation, start, payload):
                    self.payloads.append((generation, start, payload))
                    return True

                def stop(self, timeout):
                    return True

            bridge = BridgeWorker()
            tuner.ts_public_mode = "CONTINUITY"
            tuner.ts_continuity_token = 11
            tuner.ts_bridge_worker = bridge
            withheld = (b"\x47" + b"\x01" * 187) * 400
            continuity = (b"\x47" + b"\x02" * 187) * 400
            tuner.ts_public_queue.put(("UPSTREAM", 7, 0, len(live), withheld))
            tuner.ts_public_queue.put(("CONTINUITY", 7, 11, 0, continuity))
            deadline = time.monotonic() + 2
            while path.stat().st_size < len(live) + len(continuity) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(path.read_bytes(), live + continuity)
            self.assertNotIn(withheld, path.read_bytes())
            self.assertEqual(bridge.payloads[0][2], continuity)
            self.Engine._stop_ts_publication(tuner)
            self.assertEqual(tuner.ts_public_mode, "STOPPED")
            self.assertIsNone(tuner.ts_public_thread)

    def test_outage_display_log_requires_first_committed_continuity_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            tuner = self.module["TunerSession"](
                "TLOG",
                Path(temp_dir) / "ring.ts",
            )
            tuner.channel_name = "Star Trek"
            tuner.output_format = "ts"
            tuner.session_gen = 4
            tuner.writer_gen = 8
            tuner.status = "STREAMING"
            tuner.lifecycle = self.module["StreamState"].RUNNING
            tuner.settings = self.module["SessionSettings"].from_config(
                self.module["Config"](),
                "ts",
            )
            tuner.continuity_clock.reset(4)
            tuner.continuity_clock.begin_generation(4, 8)
            messages = []
            runtime_globals = self.Engine._start_ts_public_writer.__globals__
            original_log = runtime_globals["log"]
            runtime_globals["log"] = lambda message, *args, **kwargs: messages.append(
                message
            )
            try:
                self.Engine._start_ts_public_writer(tuner, 4, tuner.settings)
                upstream = (b"\x47" + b"\x10" * 187) * 100
                tuner.ts_public_queue.put(("UPSTREAM", 8, 0, 0, upstream))
                deadline = time.monotonic() + 2
                while tuner.writer_last_commit <= 0 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(
                    any(
                        "CONTINUITY — OUTAGE DISPLAY ENGAGED" in message
                        for message in messages
                    ),
                    "ordinary upstream/telemetry progress must not claim engagement",
                )

                tuner.ts_continuity_token = 12
                tuner.ts_public_mode = "CONTINUITY"
                first = (b"\x47" + b"\x20" * 187) * 100
                second = (b"\x47" + b"\x30" * 187) * 100
                tuner.ts_public_queue.put(("CONTINUITY", 8, 12, 0, first))
                tuner.ts_public_queue.put(("CONTINUITY", 8, 12, 0, second))
                deadline = time.monotonic() + 2
                while (
                    tuner.ts_continuity_bytes_total < len(first) + len(second)
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                engaged = [
                    message for message in messages
                    if "CONTINUITY — OUTAGE DISPLAY ENGAGED" in message
                ]
                self.assertEqual(len(engaged), 1)
                self.assertIn("TLOG", engaged[0])
                self.assertIn("Star Trek", engaged[0])
            finally:
                runtime_globals["log"] = original_log
                self.Engine._stop_ts_publication(tuner)

    def test_concurrent_tuner_publication_is_file_and_generation_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            tuners = []
            for index in (1, 2):
                tuner = self.module["TunerSession"](
                    f"T{index}",
                    root / f"T{index}.ts",
                )
                tuner.output_format = "ts"
                tuner.session_gen = index
                tuner.writer_gen = 3
                tuner.status = "STREAMING"
                tuner.lifecycle = self.module["StreamState"].RUNNING
                tuner.settings = self.module["SessionSettings"].from_config(
                    self.module["Config"](),
                    "ts",
                )
                tuner.continuity_clock.reset(index)
                tuner.continuity_clock.begin_generation(index, 3)
                self.Engine._start_ts_public_writer(tuner, index, tuner.settings)
                tuners.append(tuner)
            payloads = [
                (b"\x47" + bytes([index]) * 187) * 400
                for index in (1, 2)
            ]
            for tuner, payload in zip(tuners, payloads):
                tuner.ts_public_queue.put(("UPSTREAM", 3, 0, 0, payload))
            deadline = time.monotonic() + 2
            while (
                any(tuner.writer_last_commit <= 0 for tuner in tuners)
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            self.assertEqual(tuners[0].buffer_file.read_bytes(), payloads[0])
            self.assertEqual(tuners[1].buffer_file.read_bytes(), payloads[1])
            self.assertNotEqual(payloads[0], payloads[1])
            for tuner in tuners:
                self.Engine._stop_ts_publication(tuner)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
class MediaSeamOracleTests(unittest.TestCase):
    @staticmethod
    def _fixture(root: Path, name: str, offset: int) -> Path:
        path = root / f"{name}.ts"
        subprocess.run(
            [
                shutil.which("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25",
                "-f", "lavfi", "-i", "sine=sample_rate=48000",
                "-t", "2", "-c:v", "libx264", "-preset", "ultrafast",
                "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
                "-flags", "+cgop", "-bf", "0",
                "-af", "asetpts=PTS-STARTPTS+(1024/48000)/TB", "-c:a", "aac",
                "-output_ts_offset", str(offset),
                "-f", "mpegts", "-muxpreload", "0", "-muxdelay", "0",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=30,
            check=True,
        )
        return path

    def test_original_continuity_recovered_ts_has_monotonic_av_decode_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            original = self._fixture(root, "original", 0)
            continuity = self._fixture(root, "continuity", 2)
            recovered = self._fixture(root, "recovered", 4)
            adapter = TSContinuityStreamAdapter()
            published = original.read_bytes() + continuity.read_bytes()
            self.assertTrue(adapter.observe(published))
            recovered_bytes = adapter.handoff(recovered.read_bytes())
            self.assertIsNotNone(recovered_bytes)
            healed = root / "healed.ts"
            healed.write_bytes(published + (recovered_bytes or b""))
            probe = subprocess.run(
                [
                    shutil.which("ffprobe"), "-v", "error", "-show_packets",
                    "-show_entries", "packet=codec_type,pts_time,dts_time,flags",
                    "-of", "json", str(healed),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            packets = json.loads(probe.stdout)["packets"]
            for kind in ("video", "audio"):
                dts = [
                    Fraction(packet["dts_time"])
                    for packet in packets
                    if packet.get("codec_type") == kind
                    and packet.get("dts_time") not in (None, "N/A")
                ]
                self.assertGreater(len(dts), 20)
                self.assertTrue(all(right > left for left, right in zip(dts, dts[1:])))
            video_packets = [
                packet for packet in packets
                if packet.get("codec_type") == "video"
            ]
            key_times = [
                Fraction(packet["pts_time"])
                for packet in video_packets
                if "K" in packet.get("flags", "")
            ]
            self.assertTrue(any(abs(value - Fraction(2)) < Fraction(1, 25) for value in key_times))
            self.assertTrue(any(abs(value - Fraction(4)) < Fraction(1, 25) for value in key_times))

    def test_real_ffmpeg_mux_telemetry_proves_private_closed_gop_access(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "candidate.ts"
            result = subprocess.run(
                [
                    shutil.which("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25",
                    "-f", "lavfi", "-i", "sine=sample_rate=48000",
                    "-t", "6", "-c:v", "libx264", "-preset", "ultrafast",
                    "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
                    "-flags", "+cgop", "-bf", "0", "-c:a", "aac",
                    "-stats_mux_pre:v", "pipe:2", "-stats_mux_pre:a", "pipe:2",
                    "-stats_mux_pre_fmt:v", TELEMETRY_FORMAT,
                    "-stats_mux_pre_fmt:a", TELEMETRY_FORMAT,
                    "-f", "mpegts", "-muxpreload", "0", "-muxdelay", "0",
                    str(path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=30,
                check=True,
            )
            observer = PrivateTSReentryObserver(
                7,
                frame_rate=Fraction(25),
                byte_cap=16 * 1024 * 1024,
            )
            try:
                self.assertTrue(
                    observer.arm(7, video_end=Fraction(0), audio_end=Fraction(0))
                )
                for line in result.stderr.decode(errors="replace").splitlines():
                    if line.startswith("XCMP|"):
                        observer.observe_telemetry(7, line)
                data = path.read_bytes()
                for start in range(0, len(data), 65_536):
                    observer.observe_committed_bytes(
                        7,
                        start,
                        data[start:start + 65_536],
                        retain=True,
                    )
                    time.sleep(0.002)
                deadline = time.monotonic() + 3
                access = None
                while time.monotonic() < deadline:
                    observer._ledger.refresh()
                    access = observer._ledger.snapshot().video_access_point
                    if access is not None and observer._video.known and observer._audio.known:
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(
                    access,
                    msg=(
                        f"ledger={observer._ledger.snapshot()} "
                        f"packets={len(observer._packets)}"
                    ),
                )
                assert access is not None
                audio = next(
                    marker for marker in observer._packets
                    if marker.kind == "audio"
                    and marker.complete
                    and marker.logical_start >= access.logical_start
                    and (marker.timeline_pts or marker.pts)
                    >= access.pts - observer._audio.cadence
                )
                audio_start = audio.timeline_pts or audio.pts
                decision = observer.evaluate(
                    7,
                    profile=ContinuityProfile(
                        **{
                            **_profile().__dict__,
                            "video_codec": "h264",
                            "frame_rate": Fraction(25),
                        }
                    ),
                    public_video_end=access.pts,
                    public_audio_end=audio_start,
                )
                self.assertEqual(decision.state, ReentryState.READY)
                self.assertGreater(len(decision.payload), 188)
            finally:
                observer.stop(1.0)


if __name__ == "__main__":
    unittest.main()
