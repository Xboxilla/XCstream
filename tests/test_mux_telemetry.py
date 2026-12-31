from __future__ import annotations

import hashlib
import json
import runpy
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xcstream.continuity import ExactFrontierEvidence, OutputClock
from xcstream.mux_telemetry import (
    CommittedPacketMarker,
    MAX_PACKET_RECORDS,
    MuxTelemetryLedger,
    MuxTelemetryParseError,
    PacketEndState,
    TELEMETRY_FORMAT,
    parse_mux_telemetry_line,
)
from xcstream.ts_coverage import MpegTsTimestampObserver


def _line(
    kind: str,
    number: int,
    pts: int,
    size: int = 100,
    *,
    key: bool = False,
) -> str:
    stream = 0 if kind == "video" else 1
    return (
        f"XCMP|0|{stream}|{number}|{pts}|{pts}|1/90000|{size}|"
        f"{'K' if key else 'N'}"
    )


def _marker(
    kind: str,
    pts: int,
    logical_start: int,
    declared: int | None,
    *,
    complete: bool = True,
    generation: int = 7,
) -> CommittedPacketMarker:
    value = Fraction(pts, 90_000)
    return CommittedPacketMarker(
        generation=generation,
        kind=kind,
        pid=256 if kind == "video" else 257,
        pts=value,
        dts=None,
        logical_start=logical_start,
        logical_end=logical_start + 188,
        complete=complete,
        completion_reason="test commit",
        commit_identity="live:0",
        timeline_pts=value,
        declared_payload_size=declared,
        committed_payload_progress=declared or 0,
    )


class ParserAndLedgerTests(unittest.TestCase):
    def test_strict_parser_accepts_only_fixed_contract(self) -> None:
        record = parse_mux_telemetry_line(_line("audio", 3, -1920, 267), 7)
        self.assertEqual(record.generation, 7)
        self.assertEqual(record.stream_index, 1)
        self.assertEqual(record.pts, -1920)
        self.assertEqual(record.packet_size, 267)
        for malformed in (
            " XCMP|0|1|3|-1920|-1920|1/90000|267|N",
            "XCMP|0|1|3|-1920|-1920|1/90000|267|N|extra",
            "XCMP|0|1|3|x|-1920|1/90000|267|N",
            "XCMP|0|1|3|-1920|-1920|0/90000|267|N",
            "XCMP|0|1|3|-1920|-1920|1/90000|267|?",
        ):
            with self.subTest(malformed=malformed):
                with self.assertRaises(MuxTelemetryParseError):
                    parse_mux_telemetry_line(malformed, 7)

    def test_pre_mux_records_alone_never_become_publication_truth(self) -> None:
        ledger = MuxTelemetryLedger(7)
        for number in range(20):
            ledger.observe_line_nonblocking(_line("audio", number, number * 1920))
        sample = ledger.snapshot()
        self.assertEqual(sample.audio.state, PacketEndState.UNKNOWN)
        self.assertFalse(sample.fenced)

    def test_grouped_audio_pes_reaches_exact_only_after_unique_terminal_match(self) -> None:
        published: list[tuple] = []
        ledger = MuxTelemetryLedger(7, lambda video, audio: published.append((video, audio)))
        packet_sizes = [100 + (index % 3) for index in range(12)]
        for number, size in enumerate(packet_sizes):
            ledger.observe_line_nonblocking(_line("audio", number, number * 1920, size))
        markers = []
        for group in range(3):
            group_sizes = packet_sizes[group * 4:(group + 1) * 4]
            markers.append(_marker(
                "audio",
                group * 4 * 1920,
                group * 1880,
                sum(group_sizes) + 7 * len(group_sizes),
            ))
        ledger.observe_committed_packets(7, markers)
        ledger.refresh()
        proof = ledger.snapshot().audio
        self.assertEqual(proof.state, PacketEndState.EXACT)
        self.assertEqual(proof.end, Fraction(12 * 1920, 90_000))
        self.assertIsNotNone(published[-1][1])

    def test_closed_gop_key_packet_is_exposed_only_after_pes_commit(self) -> None:
        ledger = MuxTelemetryLedger(7)
        for number in range(13):
            ledger.observe_line_nonblocking(
                _line(
                    "video",
                    number,
                    number * 3600,
                    key=number in (0, 8),
                )
            )
        markers = [
            _marker("video", group * 4 * 3600, group * 1880, 428)
            for group in range(3)
        ]
        markers.append(
            _marker("video", 12 * 3600, 3 * 1880, None, complete=False)
        )
        ledger.observe_committed_packets(7, markers)
        ledger.refresh()
        access = ledger.snapshot().video_access_point
        self.assertIsNotNone(access)
        assert access is not None
        self.assertEqual(access.packet_number, 8)
        self.assertEqual(access.logical_start, markers[2].logical_start)
        self.assertEqual(access.pts, Fraction(8 * 3600, 90_000))

        incomplete = MuxTelemetryLedger(7)
        for number in range(13):
            incomplete.observe_line_nonblocking(
                _line("video", number, number * 3600, key=number == 8)
            )
        incomplete.observe_committed_packets(
            7,
            [
                *markers[:2],
                replace(markers[2], complete=False),
                markers[3],
            ],
        )
        incomplete.refresh()
        self.assertIsNone(incomplete.snapshot().video_access_point)

    def test_terminal_incomplete_or_size_ambiguous_stays_unknown(self) -> None:
        ledger = MuxTelemetryLedger(7)
        for number in range(12):
            ledger.observe_line_nonblocking(_line("audio", number, number * 1920))
        markers = [
            _marker("audio", 0, 0, 428),
            _marker("audio", 4 * 1920, 1000, 428),
            _marker("audio", 8 * 1920, 2000, None, complete=False),
        ]
        ledger.observe_committed_packets(7, markers)
        ledger.refresh()
        self.assertEqual(ledger.snapshot().audio.state, PacketEndState.UNKNOWN)

    def test_missing_initial_anchor_and_stale_generation_fail_closed(self) -> None:
        ledger = MuxTelemetryLedger(7)
        for number in range(12):
            ledger.observe_line_nonblocking(_line("audio", number, number * 1920))
        marker = _marker("audio", 0, 0, 100)
        marker = replace(marker, commit_identity="non-anchor")
        self.assertFalse(ledger.observe_committed_packets(8, [marker]))
        ledger.observe_committed_packets(7, [marker])
        ledger.refresh()
        self.assertEqual(ledger.snapshot().audio.state, PacketEndState.UNKNOWN)
        self.assertFalse(ledger.snapshot().fenced)

    def test_constant_mux_shift_and_output_timeline_offset_are_learned(self) -> None:
        ledger = MuxTelemetryLedger(7)
        for number in range(12):
            ledger.observe_line_nonblocking(_line("audio", number, number * 1920))
        markers = []
        for group in range(3):
            raw_pts = 90_000 + group * 4 * 1920
            marker = _marker("audio", raw_pts, group * 1000, 428)
            markers.append(replace(marker, timeline_pts=marker.pts + Fraction(5)))
        ledger.observe_committed_packets(7, markers)
        ledger.refresh()
        proof = ledger.snapshot().audio
        self.assertEqual(proof.state, PacketEndState.EXACT)
        self.assertEqual(proof.end, Fraction(6) + Fraction(12 * 1920, 90_000))

    def test_malformed_and_lock_saturation_never_wait_and_fence_evidence(self) -> None:
        ledger = MuxTelemetryLedger(7)
        ledger._lock.acquire()
        try:
            started = time.perf_counter()
            self.assertTrue(ledger.observe_line_nonblocking(_line("audio", 0, 0)))
            self.assertLess(time.perf_counter() - started, 0.02)
        finally:
            ledger._lock.release()
        ledger.refresh()
        self.assertFalse(ledger.snapshot().fenced)

        overloaded = MuxTelemetryLedger(7)
        for number in range(MAX_PACKET_RECORDS + 8):
            overloaded.observe_line_nonblocking(
                _line("audio", number, number * 1920)
            )
        overloaded.refresh()
        self.assertTrue(overloaded.snapshot().fenced)
        self.assertGreaterEqual(overloaded.snapshot().dropped_records, 1)

        malformed = MuxTelemetryLedger(7)
        self.assertTrue(malformed.observe_line_nonblocking("XCMP|broken"))
        malformed.refresh()
        self.assertTrue(malformed.snapshot().fenced)

    def test_bounded_rolling_ledger_does_not_grow(self) -> None:
        ledger = MuxTelemetryLedger(7, max_records=32)
        sizes = [100] * 12
        for number, size in enumerate(sizes):
            ledger.observe_line_nonblocking(_line("audio", number, number * 1920, size))
        ledger.observe_committed_packets(7, [
            _marker("audio", group * 4 * 1920, group * 1000, 428)
            for group in range(3)
        ])
        ledger.refresh()
        self.assertEqual(ledger.snapshot().audio.state, PacketEndState.EXACT)
        for number in range(12, 80):
            ledger.observe_line_nonblocking(_line("audio", number, number * 1920))
        self.assertLessEqual(len(ledger._records[1]), 32)
        self.assertLessEqual(len(ledger._markers["audio"]), 32)

    def test_exact_frontiers_are_shadow_only_and_unknown_clears_them(self) -> None:
        clock = OutputClock()
        clock.reset(2)
        clock.begin_generation(2, 7)
        audio = ExactFrontierEvidence(7, Fraction(3), 10, 11, "test")
        self.assertTrue(clock.observe_exact_frontiers(7, None, audio))
        sample = clock.snapshot()
        self.assertEqual(sample.exact_audio, audio)
        self.assertIsNone(sample.published)
        self.assertIsNone(sample.committed.audio)
        self.assertTrue(clock.observe_exact_frontiers(7, None, None))
        self.assertIsNone(clock.snapshot().exact_audio)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
class FFmpegMuxOracleTests(unittest.TestCase):
    def _run_fixture(
        self,
        root: Path,
        *,
        video_codec: str,
        audio_codec: str,
        frame_rate: str,
        sample_rate: int,
        name: str,
    ) -> tuple[Path, list[str]]:
        path = root / f"{name}.ts"
        video_args = ["-c:v", video_codec, "-g", "60"]
        if video_codec == "libx265":
            video_args += [
                "-preset", "ultrafast",
                "-x265-params", "pools=1:frame-threads=1:log-level=error",
            ]
        else:
            video_args += ["-preset", "ultrafast"]
        command = [
            shutil.which("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate={frame_rate}",
            "-f", "lavfi", "-i", f"sine=frequency=997:sample_rate={sample_rate}",
            "-t", "1.6", *video_args, "-bf", "2", "-threads", "1",
            "-c:a", audio_codec,
            "-stats_mux_pre:v", "pipe:2", "-stats_mux_pre:a", "pipe:2",
            "-stats_mux_pre_fmt:v", TELEMETRY_FORMAT,
            "-stats_mux_pre_fmt:a", TELEMETRY_FORMAT,
            "-f", "mpegts", str(path),
        ]
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=40,
            check=True,
        )
        records = [
            line for line in result.stderr.decode(errors="replace").splitlines()
            if line.startswith("XCMP|")
        ]
        return path, records

    def _audio_oracle_end(self, path: Path) -> Fraction:
        result = subprocess.run(
            [
                shutil.which("ffprobe"), "-v", "error", "-select_streams", "a:0",
                "-show_entries", "packet=pts,duration", "-of", "json", str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        packets = json.loads(result.stdout).get("packets", [])
        return max(
            Fraction(int(packet["pts"]) + int(packet["duration"]), 90_000)
            for packet in packets
        )

    def test_packet_oracle_matrix_audio_frontier_is_exact(self) -> None:
        matrix = (
            ("libx264", "aac", "25", 44100),
            ("libx264", "ac3", "25", 44100),
            ("libx264", "ac3", "30000/1001", 48000),
            ("libx265", "eac3", "30", 48000),
            ("libx265", "eac3", "30", 44100),
            ("libx264", "aac", "50", 48000),
            ("libx265", "aac", "60000/1001", 44100),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for index, values in enumerate(matrix):
                with self.subTest(profile=values):
                    path, records = self._run_fixture(
                        root,
                        video_codec=values[0],
                        audio_codec=values[1],
                        frame_rate=values[2],
                        sample_rate=values[3],
                        name=str(index),
                    )
                    observer = MpegTsTimestampObserver(generation=7)
                    data = path.read_bytes()
                    for start in range(0, len(data), 997):
                        observer.feed(data[start:start + 997], logical_start=start)
                    ledger = MuxTelemetryLedger(7)
                    for record in records:
                        ledger.observe_line_nonblocking(record)
                    ledger.observe_committed_packets(7, [
                        marker.rebased(Fraction(0))
                        for marker in observer.snapshot().committed_packets
                    ])
                    ledger.refresh()
                    proof = ledger.snapshot().audio
                    oracle_end = self._audio_oracle_end(path)
                    if values[3] == 48_000:
                        self.assertEqual(proof.state, PacketEndState.EXACT)
                        self.assertEqual(proof.end, oracle_end)
                    else:
                        self.assertEqual(proof.state, PacketEndState.CANDIDATE)
                        self.assertLessEqual(proof.lower, oracle_end)
                        self.assertGreaterEqual(proof.upper, oracle_end)
                        self.assertLessEqual(
                            proof.upper - proof.lower,
                            Fraction(3, 90_000),
                        )
                    # Continuous TS zero-length terminal video PES is not
                    # guessed merely because FFmpeg emitted its pre-mux row.
                    self.assertEqual(ledger.snapshot().video.state, PacketEndState.UNKNOWN)

    def test_stats_surface_is_byte_for_byte_non_interfering_for_stream_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source, _ = self._run_fixture(
                root,
                video_codec="libx264",
                audio_codec="aac",
                frame_rate="30",
                sample_rate=48000,
                name="source",
            )
            plain = root / "plain.ts"
            observed = root / "observed.ts"
            base = [
                shutil.which("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error",
                "-y", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
            ]
            subprocess.run(base + ["-f", "mpegts", str(plain)], check=True, timeout=20)
            result = subprocess.run(
                base + [
                    "-stats_mux_pre:v", "pipe:2", "-stats_mux_pre:a", "pipe:2",
                    "-stats_mux_pre_fmt:v", TELEMETRY_FORMAT,
                    "-stats_mux_pre_fmt:a", TELEMETRY_FORMAT,
                    "-f", "mpegts", str(observed),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
                timeout=20,
            )
            # FFmpeg 8.1 emits no pre-mux rows for this stream-copy path;
            # absence is an explicit UNKNOWN, while the output remains equal.
            self.assertEqual(
                hashlib.sha256(plain.read_bytes()).digest(),
                hashlib.sha256(observed.read_bytes()).digest(),
            )

    def test_stats_surface_is_byte_for_byte_non_interfering_for_transcode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            plain = root / "plain.ts"
            observed = root / "observed.ts"
            base = [
                shutil.which("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=997:sample_rate=48000",
                "-t", "2", "-c:v", "libx264", "-preset", "ultrafast",
                "-threads", "1", "-c:a", "aac",
            ]
            subprocess.run(base + ["-f", "mpegts", str(plain)], check=True, timeout=20)
            result = subprocess.run(
                base + [
                    "-stats_mux_pre:v", "pipe:2", "-stats_mux_pre:a", "pipe:2",
                    "-stats_mux_pre_fmt:v", TELEMETRY_FORMAT,
                    "-stats_mux_pre_fmt:a", TELEMETRY_FORMAT,
                    "-f", "mpegts", str(observed),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
                timeout=20,
            )
            self.assertIn(b"XCMP|", result.stderr)
            self.assertEqual(
                hashlib.sha256(plain.read_bytes()).digest(),
                hashlib.sha256(observed.read_bytes()).digest(),
            )



    def test_stalled_telemetry_consumer_cannot_backpressure_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "drained.ts"
            process = subprocess.Popen(
                [
                    shutil.which("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=60",
                    "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000",
                    "-t", "8", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac",
                    "-stats_mux_pre:v", "pipe:2", "-stats_mux_pre:a", "pipe:2",
                    "-stats_mux_pre_fmt:v", TELEMETRY_FORMAT,
                    "-stats_mux_pre_fmt:a", TELEMETRY_FORMAT,
                    "-f", "mpegts", str(output),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            ledger = MuxTelemetryLedger(7)
            lines = 0
            started = time.monotonic()
            assert process.stderr is not None
            for raw in process.stderr:
                line = raw.decode(errors="replace").strip()
                if line.startswith("XCMP|"):
                    lines += 1
                    # Intentionally never refresh the consumer while FFmpeg
                    # runs; ingress may fence, but the raw drain cannot stall.
                    ledger.observe_line_nonblocking(line)
            process.stderr.close()
            self.assertEqual(process.wait(timeout=10), 0)
            elapsed = time.monotonic() - started
            self.assertGreater(lines, MAX_PACKET_RECORDS)
            self.assertLess(elapsed, 10)
            ledger.refresh()
            self.assertTrue(ledger.snapshot().fenced)
            self.assertTrue(output.is_file())


class StderrDrainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(str(entry), run_name="xcstream_mux_test")

    def test_xcmp_is_demultiplexed_and_drain_continues_after_fatal(self) -> None:
        tuner = self.module["TunerSession"](
            tuner_id="T1",
            buffer_file=Path("/tmp/xcmp-stderr.ts"),
            writer_gen=7,
            session_gen=2,
        )
        tuner.status = "STREAMING"
        tuner.lifecycle = self.module["StreamState"].RUNNING
        consumed: list[bytes] = []

        class Drain:
            def __iter__(self):
                for line in (
                    b"XCMP|broken\n",
                    b"non-monotonous dts warning\n",
                    b"Error initializing output stream\n",
                    b"XCMP|0|1|0|0|0|1/90000|100|N\n",
                    b"after fatal ordinary text\n",
                ):
                    consumed.append(line)
                    yield line

        telemetry = Mock()
        validator = SimpleNamespace(mux_telemetry=telemetry)
        state = SimpleNamespace(tuners={"T1": tuner})
        logger = Mock()
        reader = self.module["_stderr_reader"]
        with patch.dict(reader.__globals__, {"_state": state, "log": logger}):
            reader("T1", SimpleNamespace(stderr=Drain()), 7, validator)
        self.assertEqual(len(consumed), 5)
        self.assertEqual(telemetry.observe_line_nonblocking.call_count, 2)
        self.assertTrue(tuner.ffmpeg_stderr_fatal)
        rendered = " ".join(str(call) for call in logger.call_args_list)
        self.assertNotIn("XCMP|", rendered)
        self.assertIn("Error initializing output stream", rendered)

    def test_stale_generation_is_still_fully_drained_without_classification(self) -> None:
        tuner = self.module["TunerSession"](
            tuner_id="T1",
            buffer_file=Path("/tmp/xcmp-stale.ts"),
            writer_gen=8,
            session_gen=2,
        )
        tuner.status = "STREAMING"
        lines = [b"XCMP|broken\n", b"Conversion failed\n", b"tail\n"]
        seen: list[bytes] = []

        class Drain:
            def __iter__(self):
                for line in lines:
                    seen.append(line)
                    yield line

        reader = self.module["_stderr_reader"]
        logger = Mock()
        with patch.dict(
            reader.__globals__,
            {"_state": SimpleNamespace(tuners={"T1": tuner}), "log": logger},
        ):
            reader("T1", SimpleNamespace(stderr=Drain()), 7, None)
        self.assertEqual(seen, lines)
        logger.assert_not_called()

    def test_crashed_telemetry_handler_does_not_stop_health_or_fatal_drain(self) -> None:
        tuner = self.module["TunerSession"](
            tuner_id="T1",
            buffer_file=Path("/tmp/xcmp-crash.ts"),
            writer_gen=7,
            session_gen=2,
        )
        tuner.status = "STREAMING"
        tuner.lifecycle = self.module["StreamState"].RUNNING
        lines = [
            b"XCMP|0|1|0|0|0|1/90000|100|N\n",
            b"non-monotonous dts warning\n",
            b"Error initializing output stream\n",
            b"tail\n",
        ]
        seen: list[bytes] = []

        class Drain:
            def __iter__(self):
                for line in lines:
                    seen.append(line)
                    yield line

        telemetry = Mock()
        telemetry.observe_line_nonblocking.side_effect = RuntimeError("consumer crashed")
        validator = SimpleNamespace(mux_telemetry=telemetry)
        reader = self.module["_stderr_reader"]
        logger = Mock()
        with patch.dict(
            reader.__globals__,
            {"_state": SimpleNamespace(tuners={"T1": tuner}), "log": logger},
        ):
            reader("T1", SimpleNamespace(stderr=Drain()), 7, validator)
        self.assertEqual(seen, lines)
        self.assertEqual(tuner.ffmpeg_media_health, "timestamp")
        self.assertTrue(tuner.ffmpeg_stderr_fatal)
        rendered = " ".join(str(call) for call in logger.call_args_list)
        self.assertIn("drain preserved", rendered)
        self.assertNotIn("XCMP|", rendered)


if __name__ == "__main__":
    unittest.main()
