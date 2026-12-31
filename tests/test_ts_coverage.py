from __future__ import annotations

import hashlib
import io
import json
import random
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from fractions import Fraction
from pathlib import Path

from xcstream.continuity import FrontierEstimate, OutputClock
from xcstream.ts_coverage import (
    MAX_PROGRAMS,
    MAX_QUEUE_JOBS,
    MAX_SECTION_BYTES,
    MAX_TRACK_PIDS,
    MpegTsTimestampObserver,
    PTS_TIMESCALE,
    PTS_WRAP,
    TS_PACKET_BYTES,
    TSCoverageWorker,
    _mpeg_crc32,
)


def _pts_field(value: int, prefix: int = 2) -> bytes:
    value &= PTS_WRAP - 1
    return bytes((
        (prefix << 4) | (((value >> 30) & 7) << 1) | 1,
        (value >> 22) & 0xFF,
        (((value >> 15) & 0x7F) << 1) | 1,
        (value >> 7) & 0xFF,
        ((value & 0x7F) << 1) | 1,
    ))


def _packet(pid: int, payload: bytes, *, start: bool, counter: int) -> bytes:
    header = bytes((
        0x47,
        (0x40 if start else 0) | ((pid >> 8) & 0x1F),
        pid & 0xFF,
        0x10 | (counter & 0x0F),
    ))
    return (header + payload + b"\xff" * TS_PACKET_BYTES)[:TS_PACKET_BYTES]


def _pat(counter: int = 0, pmt_pid: int = 0x1000) -> bytes:
    section = bytes((
        0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00,
        0x00, 0x01, 0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF,
    ))
    section += _mpeg_crc32(section).to_bytes(4, "big")
    return _packet(0, b"\x00" + section, start=True, counter=counter)


def _pmt(
    counter: int = 0,
    pmt_pid: int = 0x1000,
    video_pid: int = 0x0100,
    audio_pid: int = 0x0101,
) -> bytes:
    section_length = 13 + 10
    section = bytes((
        0x02, 0xB0 | (section_length >> 8), section_length & 0xFF,
        0x00, 0x01, 0xC1, 0x00, 0x00,
        0xE0 | (video_pid >> 8), video_pid & 0xFF,
        0xF0, 0x00,
        0x1B, 0xE0 | (video_pid >> 8), video_pid & 0xFF, 0xF0, 0x00,
        0x0F, 0xE0 | (audio_pid >> 8), audio_pid & 0xFF, 0xF0, 0x00,
    ))
    section += _mpeg_crc32(section).to_bytes(4, "big")
    return _packet(pmt_pid, b"\x00" + section, start=True, counter=counter)


def _pes(
    pid: int,
    pts: int,
    counter: int,
    *,
    video: bool,
    dts: int | None = None,
) -> bytes:
    stream_id = 0xE0 if video else 0xC0
    timestamp_flags = 0xC0 if dts is not None else 0x80
    timestamp_payload = (
        _pts_field(pts, 3) + _pts_field(dts, 1)
        if dts is not None else
        _pts_field(pts)
    )
    header = b"\x00\x00\x01" + bytes((
        stream_id,
        0,
        0,
        0x80,
        timestamp_flags,
        len(timestamp_payload),
    ))
    return _packet(
        pid,
        header + timestamp_payload + b"payload-is-never-parsed",
        start=True,
        counter=counter,
    )


def _fixture(
    *,
    video_start: int = 90_000,
    audio_start: int = 90_000,
    count: int = 12,
) -> bytes:
    packets = [_pat(), _pmt()]
    for index in range(count):
        packets.append(_pes(0x100, video_start + 3600 * index, index, video=True))
        packets.append(_pes(0x101, audio_start + 1920 * index, index, video=False))
    return b"".join(packets)


class TimestampObserverUnitTests(unittest.TestCase):
    def test_pat_pmt_pes_yield_independent_frontiers(self) -> None:
        observer = MpegTsTimestampObserver(Fraction(25, 1))
        observer.feed(_fixture())
        sample = observer.snapshot()
        self.assertTrue(sample.video.known)
        self.assertTrue(sample.audio.known)
        self.assertEqual(sample.video.cadence, Fraction(1, 25))
        self.assertEqual(sample.audio.cadence, Fraction(1024, 48_000))
        self.assertGreater(sample.video.estimated_end, sample.audio.estimated_end)

    def test_arbitrary_input_splits_are_incremental(self) -> None:
        payload = _fixture()
        observer = MpegTsTimestampObserver(Fraction(25))
        cursor = 0
        steps = (1, 7, 187, 3, 401, 29)
        index = 0
        while cursor < len(payload):
            size = steps[index % len(steps)]
            observer.feed(payload[cursor:cursor + size])
            cursor += size
            index += 1
        sample = observer.snapshot()
        self.assertTrue(sample.video.known)
        self.assertTrue(sample.audio.known)

    def test_pts_unwrap_across_33_bit_boundary(self) -> None:
        observer = MpegTsTimestampObserver(Fraction(25))
        observer.feed(_fixture(
            video_start=PTS_WRAP - 4 * 3600,
            audio_start=PTS_WRAP - 4 * 1920,
            count=12,
        ))
        sample = observer.snapshot()
        self.assertTrue(sample.video.known)
        self.assertTrue(sample.audio.known)
        self.assertGreater(sample.video.last_pts, Fraction(PTS_WRAP, PTS_TIMESCALE))
        self.assertGreater(sample.audio.last_pts, Fraction(PTS_WRAP, PTS_TIMESCALE))

    def test_bounded_dts_header_observation_does_not_parse_payload(self) -> None:
        observer = MpegTsTimestampObserver(Fraction(25))
        packets = [_pat(), _pmt()]
        for index in range(5):
            packets.append(_pes(
                0x100,
                90_000 + 3600 * index,
                index,
                video=True,
                dts=86_400 + 3600 * index,
            ))
        observer.feed(b"".join(packets))
        sample = observer.snapshot()
        self.assertTrue(sample.video.known)
        self.assertEqual(sample.last_video_dts, Fraction(100_800, 90_000))

    def test_malformed_and_fuzz_input_fail_unknown_with_bounded_state(self) -> None:
        random_source = random.Random(0xC0DE)
        observer = MpegTsTimestampObserver()
        for _ in range(4000):
            observer.feed(random_source.randbytes(random_source.randrange(0, 600)))
        sample = observer.snapshot()
        self.assertFalse(sample.video.known)
        self.assertFalse(sample.audio.known)
        self.assertLess(len(observer._carry), TS_PACKET_BYTES)
        self.assertLessEqual(len(observer._pmt_pids), MAX_PROGRAMS)
        self.assertLessEqual(len(observer._stream_kinds), MAX_TRACK_PIDS)
        self.assertLessEqual(
            len(observer._continuity),
            1 + MAX_PROGRAMS + MAX_TRACK_PIDS,
        )
        self.assertLessEqual(len(observer._streams_by_pmt), MAX_PROGRAMS)
        self.assertTrue(all(
            len(streams) <= MAX_TRACK_PIDS
            for streams in observer._streams_by_pmt.values()
        ))
        self.assertTrue(all(
            len(item._buffer) <= MAX_SECTION_BYTES
            for item in observer._assemblers.values()
        ))

    def test_codec_payload_is_irrelevant_and_input_is_not_modified(self) -> None:
        payload = bytearray(_fixture())
        before = hashlib.sha256(payload).digest()
        observer = MpegTsTimestampObserver(Fraction(25))
        observer.feed(payload)
        self.assertEqual(hashlib.sha256(payload).digest(), before)
        self.assertTrue(observer.snapshot().video.known)

    def test_continuity_counter_gap_invalidates_confidence(self) -> None:
        payload = _fixture(count=5)
        observer = MpegTsTimestampObserver(Fraction(25))
        observer.feed(payload)
        self.assertTrue(observer.snapshot().video.known)
        observer.feed(_pes(0x100, 200_000, 12, video=True))
        self.assertFalse(observer.snapshot().video.known)



class CoverageWorkerTests(unittest.TestCase):
    def test_observer_enabled_and_disabled_writes_are_byte_identical(self) -> None:
        payload = _fixture(count=24)
        disabled_output = io.BytesIO()
        enabled_output = io.BytesIO()
        disabled_output.write(payload)

        worker = TSCoverageWorker(1, lambda *_args: None, frame_rate=Fraction(25))
        worker.start()
        try:
            for start in range(0, len(payload), 1024):
                chunk = payload[start:start + 1024]
                enabled_output.write(chunk)
                self.assertTrue(worker.submit_bytes(1, start, chunk))
                deadline = time.monotonic() + 1.0
                expected_jobs = start // 1024 + 1
                while (
                    worker.metrics().processed_jobs < expected_jobs
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.001)
        finally:
            self.assertTrue(worker.stop(2.0))
        self.assertEqual(enabled_output.getvalue(), disabled_output.getvalue())
        self.assertEqual(
            hashlib.sha256(enabled_output.getvalue()).digest(),
            hashlib.sha256(disabled_output.getvalue()).digest(),
        )

    def test_live_submission_rebases_and_is_generation_fenced(self) -> None:
        published = []
        ready = threading.Event()

        def publish(generation, video, audio):
            published.append((generation, video, audio))
            if video.known and audio.known:
                ready.set()

        worker = TSCoverageWorker(
            3,
            publish,
            timeline_origin=Fraction(10),
            frame_rate=Fraction(25),
        )
        worker.start()
        payload = _fixture()
        try:
            self.assertFalse(worker.submit_bytes(2, 0, payload))
            self.assertTrue(worker.submit_bytes(3, 0, payload))
            self.assertTrue(ready.wait(2.0))
            _, video, audio = published[-1]
            self.assertGreaterEqual(video.last_pts, Fraction(10))
            self.assertGreaterEqual(audio.last_pts, Fraction(10))
        finally:
            self.assertTrue(worker.stop(2.0))

    def test_queue_overload_is_nonblocking_and_publishes_unknown(self) -> None:
        published = []
        worker = TSCoverageWorker(
            1,
            lambda generation, video, audio: published.append((video, audio)),
        )
        payload = _fixture()
        started = time.perf_counter_ns()
        accepted = [
            worker.submit_bytes(1, index * len(payload), payload)
            for index in range(MAX_QUEUE_JOBS + 1)
        ]
        elapsed = time.perf_counter_ns() - started
        self.assertEqual(accepted.count(True), MAX_QUEUE_JOBS)
        self.assertFalse(accepted[-1])
        self.assertLess(elapsed / len(accepted), 1_000_000)  # <1 ms/call, generous CI bound
        worker.start()
        self.assertTrue(worker.stop(3.0))
        self.assertGreaterEqual(worker.metrics().dropped_jobs, 1)
        self.assertTrue(any(not video.known and not audio.known for video, audio in published))
        self.assertFalse(published[-1][0].known)
        self.assertFalse(published[-1][1].known)

    def test_ring_wrap_uses_monotonic_logical_bytes(self) -> None:
        published = []
        worker = TSCoverageWorker(
            1,
            lambda generation, video, audio: published.append((video, audio)),
        )
        worker.start()
        first = _fixture(count=12)
        second = _fixture(video_start=200_000, audio_start=200_000, count=12)
        try:
            self.assertTrue(worker.submit_bytes(1, 0, first))
            deadline = time.monotonic() + 2
            while worker.metrics().processed_jobs < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            # Physical ring position may return to zero; logical commit bytes do not.
            self.assertTrue(worker.submit_bytes(1, len(first), second))
        finally:
            self.assertTrue(worker.stop(2.0))
        self.assertEqual(worker.metrics().dropped_jobs, 0)


    def test_unknown_estimates_do_not_advance_output_clock(self) -> None:
        clock = OutputClock()
        clock.reset(1)
        clock.begin_generation(1, 1)
        unknown = FrontierEstimate.unknown("test uncertainty")
        self.assertTrue(clock.observe_frontier_estimates(1, unknown, unknown))
        sample = clock.snapshot()
        self.assertIsNone(sample.committed.video)
        self.assertIsNone(sample.committed.audio)
        self.assertFalse(sample.video_estimate.known)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
class FFmpegOracleTests(unittest.TestCase):
    def _assert_oracle(self, video_codec: str, audio_codec: str) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "oracle.ts"
            video_args = ["-c:v", video_codec]
            if video_codec == "libx265":
                video_args += [
                    "-preset", "ultrafast",
                    "-x265-params", "pools=1:frame-threads=1:log-level=error",
                ]
            elif video_codec == "libx264":
                video_args += ["-preset", "ultrafast"]
            subprocess.run(
                [
                    shutil.which("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000",
                    "-t", "2.4", *video_args, "-g", "50", "-threads", "1",
                    "-c:a", audio_codec, "-f", "mpegts", str(path),
                ],
                check=True,
                timeout=30,
            )
            observer = MpegTsTimestampObserver(Fraction(25))
            with path.open("rb") as stream:
                while payload := stream.read(997):
                    observer.feed(payload)
            sample = observer.snapshot()
            self.assertTrue(sample.video.known)
            self.assertTrue(sample.audio.known)
            oracle = json.loads(subprocess.run(
                [
                    shutil.which("ffprobe"), "-v", "error", "-show_packets",
                    "-show_entries", "packet=codec_type,pts_time,duration_time",
                    "-of", "json", str(path),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout)
            ends = {"video": [], "audio": []}
            for packet in oracle.get("packets", []):
                kind = packet.get("codec_type")
                if kind not in ends or "pts_time" not in packet:
                    continue
                start = Fraction(packet["pts_time"])
                duration = Fraction(packet.get("duration_time", "0"))
                ends[kind].append(start + duration)
            for kind, estimate in (("video", sample.video), ("audio", sample.audio)):
                self.assertTrue(ends[kind])
                oracle_end = max(ends[kind])
                self.assertLessEqual(
                    abs(estimate.estimated_end - oracle_end),
                    estimate.uncertainty,
                )

    def test_generated_ts_frontiers_match_ffprobe_within_reported_uncertainty(self) -> None:
        for video_codec, audio_codec in (
            ("libx264", "aac"),
            ("libx265", "ac3"),
            ("libx264", "eac3"),
        ):
            with self.subTest(video=video_codec, audio=audio_codec):
                self._assert_oracle(video_codec, audio_codec)


if __name__ == "__main__":
    unittest.main()
