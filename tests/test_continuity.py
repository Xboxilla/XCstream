from __future__ import annotations

import runpy
import inspect
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import Mock, patch

from xcstream.continuity import (
    FrontierEstimate,
    OutputClock,
    RationalGOPGrid,
)


class OutputClockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = OutputClock()
        self.clock.reset(7)
        self.assertTrue(
            self.clock.begin_generation(
                7,
                3,
                origin=Fraction(5, 1),
            )
        )

    def test_first_committed_output_anchors_session_clock(self) -> None:
        self.clock.observe_progress(3, Fraction(7), total_size=1000)
        self.clock.observe_ts_write(3, 1000)
        snapshot = self.clock.snapshot()
        self.assertEqual(snapshot.anchor, Fraction(5, 1))
        self.assertEqual(snapshot.published, Fraction(7, 1))

    def test_audio_video_frontiers_are_independent_and_monotonic(self) -> None:
        self.clock.observe_frontier_estimates(3, FrontierEstimate(
            Fraction(6), Fraction(7), Fraction(1, 25), Fraction(0), 20, "STABLE", "video"),
            FrontierEstimate(Fraction(5), Fraction(6), Fraction(1, 25), Fraction(0), 20, "STABLE", "audio"))
        self.clock.observe_frontier_estimates(3, FrontierEstimate(
            Fraction(6), Fraction(13, 2), Fraction(1, 25), Fraction(0), 20, "STABLE", "video regression"),
            FrontierEstimate(Fraction(7), Fraction(8), Fraction(1, 25), Fraction(0), 20, "STABLE", "audio"))
        snapshot = self.clock.snapshot()
        self.assertEqual(snapshot.committed.video, Fraction(7))
        self.assertEqual(snapshot.committed.audio, Fraction(8))
        self.assertIsNone(snapshot.published)

    def test_progress_cannot_advance_committed_coverage(self) -> None:
        self.clock.observe_progress(
            3,
            Fraction(12),
            total_size=12_000,
        )
        snapshot = self.clock.snapshot()
        self.assertEqual(snapshot.ffmpeg_progress, Fraction(12))
        self.assertIsNone(snapshot.published)
        self.assertIsNone(snapshot.committed.video)
        self.assertIsNone(snapshot.committed.audio)

    def test_bounded_frontier_estimates_never_publish_media(self) -> None:
        video = FrontierEstimate(
            last_pts=Fraction(6),
            estimated_end=Fraction(151, 25),
            cadence=Fraction(1, 25),
            uncertainty=Fraction(361, 9000),
            sample_count=20,
            confidence="STABLE",
            reason="test estimate",
        )
        unknown = FrontierEstimate.unknown("audio unavailable")
        self.assertTrue(
            self.clock.observe_frontier_estimates(3, video, unknown)
        )
        snapshot = self.clock.snapshot()
        self.assertEqual(snapshot.committed.video, Fraction(151, 25))
        self.assertIsNone(snapshot.committed.audio)
        self.assertIsNone(snapshot.published)
        self.assertTrue(snapshot.video_estimate.known)
        self.assertFalse(snapshot.audio_estimate.known)

    def test_ts_checkpoint_requires_corresponding_committed_bytes(self) -> None:
        self.clock.observe_progress(3, Fraction(7), total_size=1000)
        self.assertIsNone(self.clock.observe_ts_write(3, 999))
        self.assertIsNone(self.clock.snapshot().published)

        checkpoint = self.clock.observe_ts_write(3, 1000)
        self.assertIsNotNone(checkpoint)
        self.assertEqual(checkpoint.media_time, Fraction(7))
        self.assertEqual(checkpoint.written_bytes, 1000)
        self.assertEqual(self.clock.snapshot().published, Fraction(7))

        self.assertIsNone(self.clock.observe_ts_write(3, 900))
        self.assertEqual(self.clock.snapshot().written_bytes, 1000)


    def test_reader_state_has_no_clock_control_surface(self) -> None:
        before = self.clock.snapshot()
        simulated_slow_reader_position = Fraction(1, 10)
        simulated_stale_reader_position = Fraction(-500)
        self.assertNotEqual(
            simulated_slow_reader_position,
            simulated_stale_reader_position,
        )
        self.assertFalse(hasattr(self.clock, "observe_reader"))
        self.assertEqual(self.clock.snapshot(), before)


class RationalGOPGridTests(unittest.TestCase):
    def test_required_frame_rates_use_exact_rational_boundaries(self) -> None:
        cases = {
            Fraction(25, 1): {50},
            Fraction(30000, 1001): {59, 60},
            Fraction(30, 1): {60},
            Fraction(50, 1): {100},
            Fraction(60000, 1001): {119, 120},
        }
        for rate, expected_counts in cases.items():
            with self.subTest(rate=rate):
                grid = RationalGOPGrid(rate)
                counts = {grid.frames_in_gop(k) for k in range(200)}
                self.assertEqual(counts, expected_counts)
                frame_duration = Fraction(1, 1) / rate
                for k in (0, 1, 17, 199, 10_000):
                    boundary = grid.boundary(k)
                    ideal = Fraction(2 * k, 1)
                    self.assertGreaterEqual(boundary, ideal)
                    self.assertLess(boundary - ideal, frame_duration)

    def test_fractional_grid_does_not_accumulate_float_drift(self) -> None:
        for rate in (Fraction(30000, 1001), Fraction(60000, 1001)):
            grid = RationalGOPGrid(rate)
            boundary = grid.boundary(1_000_000)
            expected_index = -(
                -(2_000_000 * rate).numerator
                // (2_000_000 * rate).denominator
            )
            self.assertEqual(
                boundary,
                Fraction(expected_index, 1) / rate,
            )


class PipelineContinuityObservationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(str(entry), run_name="xcstream_continuity_test")

    def _tuner_and_validator(
        self,
        temp_dir: str,
        output_format: str,
        buffer_name: str,
        *,
        offset_us: int = 0,
    ):
        tuner = self.module["TunerSession"](
            tuner_id="T1",
            buffer_file=Path(temp_dir) / buffer_name,
            output_format=output_format,
            writer_gen=1,
            session_gen=1,
        )
        tuner.status = "STREAMING"
        tuner.lifecycle = self.module["StreamState"].RUNNING
        tuner.continuity_clock.reset(1)
        tuner.continuity_clock.begin_generation(
            1,
            1,
            origin=Fraction(offset_us, 1_000_000),
        )
        validator = self.module["StreamValidator"](
            "T1",
            tuner.buffer_file,
            self.module["Config"](),
            tuner,
            1,
            timeline_offset_us=offset_us,
        )
        return tuner, validator




    def test_ts_writer_checkpoint_is_separate_from_ffmpeg_progress(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            tuner, validator = self._tuner_and_validator(
                temp_dir,
                "ts",
                "stream.ts",
                offset_us=3_000_000,
            )
            try:
                validator._consume_progress(
                    {
                        "out_time_us": "1000000",
                        "frame": "30",
                        "total_size": "4096",
                    }
                )
                self.assertEqual(
                    tuner.continuity_clock.snapshot().ffmpeg_progress,
                    Fraction(4),
                )
                self.assertIsNone(tuner.continuity_clock.snapshot().published)
                tuner.continuity_clock.observe_ts_write(1, 4096)
                snapshot = tuner.continuity_clock.snapshot()
                self.assertEqual(snapshot.published, Fraction(4))
                self.assertEqual(snapshot.ts_checkpoints[-1].written_bytes, 4096)
            finally:
                validator.stop_monitoring()

    def test_mux_telemetry_is_enabled_only_after_runtime_capability_verification(self) -> None:
        initializer = self.module["StreamValidator"].__init__
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(
                initializer.__globals__,
                {"_ffmpeg_supports_mux_telemetry": lambda _path: False},
            ):
                _tuner, unavailable = self._tuner_and_validator(
                    temp_dir,
                    "ts",
                    "unavailable.ts",
                )
            try:
                self.assertIsNone(unavailable.mux_telemetry)
                self.assertEqual(unavailable.mux_telemetry_args, [])
            finally:
                unavailable.stop_monitoring()

            with patch.dict(
                initializer.__globals__,
                {"_ffmpeg_supports_mux_telemetry": lambda _path: True},
            ):
                _tuner, available = self._tuner_and_validator(
                    temp_dir,
                    "ts",
                    "available.ts",
                )
            try:
                self.assertIsNotNone(available.mux_telemetry)
                self.assertEqual(
                    available.mux_telemetry_args,
                    [
                        "-stats_mux_pre:v", "pipe:2",
                        "-stats_mux_pre:a:0", "pipe:2",
                        "-stats_mux_pre_fmt:v", self.module["TELEMETRY_FORMAT"],
                        "-stats_mux_pre_fmt:a:0", self.module["TELEMETRY_FORMAT"],
                    ],
                )
            finally:
                available.stop_monitoring()

    def test_zero_loss_resume_preserves_process_generation_and_timeline(self) -> None:
        tuner = self.module["TunerSession"](
            tuner_id="T1",
            buffer_file=Path("/tmp/xcstream-zero-loss.ts"),
            writer_gen=9,
            session_gen=4,
        )
        tuner.status = "STALLED"
        tuner.lifecycle = self.module["StreamState"].RUNNING
        tuner.backend_mode = "UPSTREAM"
        tuner.stall_writer_gen = 9
        tuner.stall_since = 100.0
        tuner.timeline_next_us = 12_345_678
        process_identity = Mock(name="unchanged-ffmpeg")
        tuner.ffmpeg_proc = process_identity
        tuner.continuity_clock.reset(4)
        tuner.continuity_clock.begin_generation(4, 9)
        before_clock = tuner.continuity_clock.snapshot()
        state = self.module["EmulatorState"](Path("/tmp"), 1)
        state.active_stalls = 1
        absorbed = self.module["_record_absorbed_stall"]

        with patch.dict(
            absorbed.__globals__,
            {"_state": state, "log": Mock()},
        ):
            self.assertTrue(absorbed(tuner, "deterministic test", now=105.0))

        self.assertEqual(tuner.status, "STREAMING")
        self.assertEqual(tuner.writer_gen, 9)
        self.assertIs(tuner.ffmpeg_proc, process_identity)
        self.assertEqual(tuner.timeline_next_us, 12_345_678)
        self.assertEqual(tuner.continuity_clock.snapshot(), before_clock)
        self.assertNotIn("RecoveryGap", self.module)

    def test_observational_layer_is_absent_from_media_command_and_reader_paths(self) -> None:
        engine = self.module["Engine"]
        for builder in (
            engine._segment_alignment_args,
            engine._timeline_output_args,
            engine._mux_output_args,
        ):
            self.assertNotIn("continuity_clock", inspect.getsource(builder))
        handler = self.module["XCstreamProxyHandler"]
        self.assertNotIn(
            "continuity_clock",
            inspect.getsource(handler._handle_stream),
        )


if __name__ == "__main__":
    unittest.main()
