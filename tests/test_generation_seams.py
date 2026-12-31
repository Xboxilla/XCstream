from __future__ import annotations

import inspect
import json
import runpy
import shutil
import subprocess
import tempfile
import threading
import unittest
from dataclasses import asdict
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xcstream.media_timestamps import TrackBoundary

from xcstream.mux_telemetry import MuxTelemetryLedger, TELEMETRY_FORMAT, parse_mux_telemetry_line
from xcstream.ts_coverage import MpegTsTimestampObserver
from tests.test_ts_coverage import _fixture, _pes


def track(first, last=None):
    first = F(str(first))
    last = first if last is None else F(str(last))
    return TrackBoundary(first, last, first, last)


def output(video, audio, valid=True):
    return (video, audio, 256, video.first_pts, video.last_pts,
            "committed TS PES/PCR", valid)


class GenerationModelTests(unittest.TestCase):
















    def test_packet_endpoints_never_wait_for_analysis_or_join_locks(self):
        ledger = MuxTelemetryLedger(11)
        with ledger._lock:
            for i in range(1500):
                self.assertTrue(ledger.observe_line_nonblocking(f"XCMP|0|0|{i}|{i*3600}|{i*3600}|1/90000|100|K"))
        video, _, valid = ledger.timing_boundaries()
        self.assertTrue(valid)  # endpoints have no lossy queue; exact join still fences.
        self.assertEqual(video.first_pts, 0)
        self.assertEqual(video.last_pts, F(1499, 25))
        ledger.observe_line_nonblocking("XCMP|bad")
        self.assertFalse(ledger.timing_boundaries()[-1])
        self.assertIsNone(ledger.snapshot().video.end)

    def test_committed_pcr_and_pes_wrap_observations_are_bounded_metadata(self):
        wrap = 1 << 33
        def pcr_packet(base, extension=0):
            raw = ((base & (wrap - 1)) << 15) | (0x3F << 9) | extension
            return bytes((0x47, 0x01, 0x00, 0x20, 183, 0x10)) + raw.to_bytes(6, "big") + b"\xff" * 176
        observer = MpegTsTimestampObserver(F(25))
        payload = (pcr_packet(wrap - 90_000) + pcr_packet(0, 150)
                   + _fixture(video_start=wrap - 3600, audio_start=wrap - 1920, count=12))
        observer.feed(payload)
        video, audio, pid, first, last, domain, valid = observer.timing_boundaries()
        self.assertTrue(valid)
        self.assertEqual(pid, 0x100)
        self.assertEqual(last - first, 1 + F(150, 27_000_000))
        self.assertGreater(video.last_pts, F(wrap, 90_000))
        self.assertGreater(audio.last_pts, F(wrap, 90_000))
        self.assertEqual(domain, "committed TS PES/PCR")
        observer.feed(pcr_packet(90_000, 511))
        self.assertFalse(observer.timing_boundaries()[-1])
        observer = MpegTsTimestampObserver(F(25))
        observer.feed(_fixture())
        # Invalid timestamp marker bytes fail closed without changing media.
        malformed = bytearray(_pes(0x100, 90000, 12, video=True))
        malformed[13] &= 0xFE
        observer.feed(bytes(malformed))
        self.assertFalse(observer.timing_boundaries()[-1])


class GenerationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = runpy.run_path(str(Path(__file__).resolve().parents[1] / "xcstream_main.py"), run_name="generation_tests")
        cls.g = cls.module["StreamValidator"].__init__.__globals__

    def test_defaults_migrations_and_no_video_encoder_validation_for_passthrough(self):
        config = self.module["Config"]()
        self.assertEqual(config.output_format, "ts")
        self.assertFalse(config.transcode_enabled)
        self.assertFalse(config.hdhomerun_enabled)
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {}, clear=True):
            path = Path(directory) / "config.json"
            self.assertEqual(self.module["Config"].load(str(path)).output_format, "ts")
            path.write_text('{}')
            self.assertFalse(self.module["Config"].load(str(path)).transcode_enabled)
            for fmt in ("ts", "hls", "dash", "auto"):
                path.write_text(json.dumps({"output_format": fmt, "transcode_enabled": True,
                                           "videotoolbox_quality": "best", "transcode_bitrate": "8M"}))
                loaded = self.module["Config"].load(str(path))
                self.assertEqual(loaded.output_format, "ts")
                self.assertFalse(loaded.transcode_enabled)
                self.assertEqual(loaded.hw_accel, self.module["HWAccel"].NONE)
        with patch.dict(self.g, {"CFG": config}), patch.object(self.module["HWAccel"], "build_transcode_enc_args", side_effect=AssertionError("encoder used")):
            self.assertFalse(self.module["validate_transcode_profile"]().enabled)







    def test_session_counters_follow_only_existing_committed_operational_events(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self.module["EmulatorState"](Path(directory), 1)
            tuner = state.tuners["T1"]
            tuner.session_gen, tuner.writer_gen = 7, 11
            tuner.status, tuner.backend_mode, tuner.ts_public_mode = "STALLED", "UPSTREAM", "LIVE"
            tuner.stall_writer_gen, tuner.stall_since = 11, 1
            with patch.dict(self.g, {"_state": state, "log": Mock()}):
                self.assertTrue(self.module["_record_absorbed_stall"](tuner, "test", now=5))
                self.assertFalse(self.module["_record_absorbed_stall"](tuner, "duplicate", now=6))
                tuner.recovery_pending = True
                self.assertTrue(self.module["_record_recovery"](tuner, "test"))
                self.assertFalse(self.module["_record_recovery"](tuner, "duplicate"))
            self.assertEqual((tuner.session_absorbed, tuner.session_recoveries), (1, 1))
            self.assertEqual((state.total_absorbed, state.total_recoveries), (1, 1))

    def test_drain_and_media_authority_never_consume_seam_results(self):
        engine = self.module["Engine"]
        for method in (engine.watchdog_loop, engine._activate_sustained_ts_continuity,
                       self.module["_handle_ffmpeg_stderr_line"]):
            source = inspect.getsource(method)
            self.assertNotIn("seam_results", source)
            self.assertNotIn("abnormal_seams", source)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local media tools required")
class TimingOracleTests(unittest.TestCase):

    def test_offset_is_after_xcmp_and_committed_pes_matches_oracle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            records = []
            for offset in (0, 100):
                target = root / f"offset{offset}.ts"
                result = subprocess.run([
                    "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=25", "-f", "lavfi", "-i",
                    "sine=sample_rate=48000", "-t", "2", "-c:v", "libx264",
                    "-preset", "ultrafast", "-bf", "0", "-c:a", "aac",
                    "-output_ts_offset", str(offset), "-stats_mux_pre", "pipe:2",
                    "-stats_mux_pre_fmt", TELEMETRY_FORMAT, "-f", "mpegts", str(target),
                ], capture_output=True, check=True, timeout=20)
                lines = [s for s in result.stderr.decode().splitlines() if s.startswith("XCMP|")]
                self.assertTrue(lines)
                records.append([parse_mux_telemetry_line(s, 1) for s in lines])
                probe = json.loads(subprocess.run([
                    "ffprobe", "-v", "error", "-show_packets", "-of", "json", str(target),
                ], capture_output=True, check=True, timeout=20).stdout)
                observer = MpegTsTimestampObserver(generation=1)
                data = target.read_bytes()
                for start in range(0, len(data), 997):
                    observer.feed(data[start:start+997], logical_start=start)
                video, audio, pid, first_pcr, last_pcr, _, valid = observer.timing_boundaries()
                self.assertTrue(valid)
                self.assertIsNotNone(pid)
                self.assertGreater(last_pcr, first_pcr)
                for index, boundary in enumerate((video, audio)):
                    packets = [p for p in probe["packets"] if p["stream_index"] == index]
                    self.assertEqual(boundary.first_pts, F(int(packets[0]["pts"]), 90_000))
                    # Audio PES aggregates frames. Last PES PTS is an observation,
                    # never claimed to be the final audio packet exclusive end.
                    self.assertLessEqual(boundary.last_pts, F(int(packets[-1]["pts"]), 90_000))
                    self.assertGreaterEqual(boundary.last_pts, F(int(packets[-1]["pts"]), 90_000) - F(1, 2))
                self.assertGreater(video.first_pts, offset)
            for index in (0, 1):
                self.assertEqual([(p.pts, p.dts) for p in records[0] if p.stream_index == index],
                                 [(p.pts, p.dts) for p in records[1] if p.stream_index == index])
