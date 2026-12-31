"""Bounded MPEG-TS sustained-stall publication and re-entry evidence.

FFmpeg remains the media engine.  This module stores only already-produced TS
bytes plus PAT/PMT/PES timing metadata and commit-fenced mux telemetry.  It has
no tuner, watchdog, process, reader, or recovery authority.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
from typing import Optional

from xcstream.continuity import ContinuityProfile, FrontierEstimate
from xcstream.mux_telemetry import (
    CommittedPacketMarker,
    CommittedAccessPoint,
    MuxTelemetryLedger,
)
from xcstream.ts_coverage import TSCoverageWorker


MAX_PRIVATE_TS_BYTES = 16 * 1024 * 1024


class ReentryState(str, Enum):
    UNKNOWN = "UNKNOWN"
    ACCUMULATING = "ACCUMULATING"
    READY = "READY"


@dataclass(frozen=True)
class ReentryDecision:
    state: ReentryState
    reason: str
    access_point: Optional[CommittedAccessPoint] = None
    payload: bytes = b""
    video: Optional[FrontierEstimate] = None
    audio: Optional[FrontierEstimate] = None


@dataclass(frozen=True)
class _Chunk:
    start: int
    end: int
    payload: bytes


class BoundedTSByteSpool:
    """Generation-owned raw TS window; capacity is a resource bound, not a gate."""

    def __init__(self, generation: int, byte_cap: int = MAX_PRIVATE_TS_BYTES) -> None:
        self.generation = int(generation)
        self.byte_cap = max(188 * 32, min(MAX_PRIVATE_TS_BYTES, int(byte_cap)))
        self._chunks: deque[_Chunk] = deque()
        self._lock = threading.RLock()
        self._bytes = 0
        self._next: Optional[int] = None
        self._valid = True
        self._reason = ""

    @property
    def valid(self) -> bool:
        with self._lock:
            return self._valid

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    @property
    def byte_size(self) -> int:
        with self._lock:
            return self._bytes

    def invalidate(self, reason: str) -> None:
        with self._lock:
            self._valid = False
            self._reason = str(reason) or "private TS spool invalidated"
            self._chunks.clear()
            self._bytes = 0

    def append(self, generation: int, logical_start: int, payload: bytes) -> bool:
        with self._lock:
            if int(generation) != self.generation or not self._valid:
                return False
            data = bytes(payload)
            start = int(logical_start)
            if (
                not data
                or start < 0
                or (self._next is not None and start != self._next)
            ):
                self.invalidate("private TS byte sequence is discontinuous")
                return False
            end = start + len(data)
            self._chunks.append(_Chunk(start, end, data))
            self._bytes += len(data)
            self._next = end
            while self._chunks and self._bytes > self.byte_cap:
                removed = self._chunks.popleft()
                self._bytes -= len(removed.payload)
            return True

    def bytes_from(self, generation: int, logical_start: int) -> Optional[bytes]:
        with self._lock:
            if (
                int(generation) != self.generation
                or not self._valid
                or not self._chunks
            ):
                return None
            start = int(logical_start)
            if start < self._chunks[0].start or start >= self._chunks[-1].end:
                return None
            output = bytearray()
            found = False
            for chunk in self._chunks:
                if chunk.end <= start:
                    continue
                offset = max(0, start - chunk.start)
                output.extend(chunk.payload[offset:])
                found = True
            return bytes(output) if found else None

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._bytes = 0
            self._next = None
            self._valid = True
            self._reason = ""


class PrivateTSReentryObserver:
    """Independent committed A/V proof for withheld upstream TS bytes."""

    def __init__(
        self,
        generation: int,
        *,
        timeline_origin: Fraction = Fraction(0),
        frame_rate: Optional[Fraction] = None,
        byte_cap: int = MAX_PRIVATE_TS_BYTES,
    ) -> None:
        self.generation = int(generation)
        self._lock = threading.RLock()
        self._video = FrontierEstimate.unknown("private upstream not observed")
        self._audio = FrontierEstimate.unknown("private upstream not observed")
        self._baseline_video: Optional[Fraction] = None
        self._baseline_audio: Optional[Fraction] = None
        self._packets: tuple[CommittedPacketMarker, ...] = ()
        self._armed = False
        self._spool = BoundedTSByteSpool(generation, byte_cap)
        self._ledger = MuxTelemetryLedger(generation)
        self._worker = TSCoverageWorker(
            generation,
            self._publish_frontiers,
            timeline_origin=Fraction(timeline_origin),
            frame_rate=frame_rate,
            publish_packets=self._publish_packets,
        )
        self._worker.start()

    def _publish_packets(
        self,
        generation: int,
        packets: tuple[CommittedPacketMarker, ...],
    ) -> None:
        if int(generation) != self.generation:
            return
        self._ledger.observe_committed_packets(generation, packets)
        with self._lock:
            self._packets = tuple(packets)

    def _publish_frontiers(
        self,
        generation: int,
        video: FrontierEstimate,
        audio: FrontierEstimate,
    ) -> None:
        if int(generation) != self.generation:
            return
        with self._lock:
            self._video = video
            self._audio = audio

    def observe_telemetry(self, generation: int, line: str) -> bool:
        if int(generation) != self.generation:
            return False
        return self._ledger.observe_line_nonblocking(line)

    def observe_committed_bytes(
        self,
        generation: int,
        logical_start: int,
        payload: bytes,
        *,
        retain: bool,
    ) -> bool:
        if int(generation) != self.generation:
            return False
        if retain and not self._spool.append(generation, logical_start, payload):
            self._ledger.fence(generation, self._spool.reason)
            return False
        return self._worker.submit_bytes(generation, logical_start, payload)

    def arm(
        self,
        generation: int,
        *,
        video_end: Fraction,
        audio_end: Fraction,
    ) -> bool:
        if int(generation) != self.generation:
            return False
        with self._lock:
            self._baseline_video = Fraction(video_end)
            self._baseline_audio = Fraction(audio_end)
            self._armed = True
            self._spool.clear()
        return True

    @staticmethod
    def _within_seam(
        value: Fraction,
        frontier: Fraction,
        cadence: Fraction,
        uncertainty: Fraction,
    ) -> bool:
        tolerance = max(Fraction(1, 90_000), cadence + uncertainty)
        return frontier <= value <= frontier + tolerance

    def evaluate(
        self,
        generation: int,
        *,
        profile: ContinuityProfile,
        public_video_end: Fraction,
        public_audio_end: Fraction,
    ) -> ReentryDecision:
        if int(generation) != self.generation:
            return ReentryDecision(ReentryState.UNKNOWN, "stale writer generation")
        with self._lock:
            video = self._video
            audio = self._audio
            baseline_video = self._baseline_video
            baseline_audio = self._baseline_audio
            armed = self._armed
        if not armed or baseline_video is None or baseline_audio is None:
            return ReentryDecision(ReentryState.UNKNOWN, "private observer is not armed")
        if not self._spool.valid:
            return ReentryDecision(ReentryState.UNKNOWN, self._spool.reason)
        if (
            not profile.activation_ready
            or profile.has_b_frames != 0
            or profile.video_codec.lower() not in {"h264", "avc", "hevc", "h265"}
            or profile.audio_codec.lower() not in {"aac", "ac3", "eac3"}
            or profile.sample_rate != 48_000
            or profile.frame_rate is None
        ):
            return ReentryDecision(ReentryState.UNKNOWN, "output profile is not a qualified closed-GOP TS transcode")
        if not video.known or not audio.known:
            return ReentryDecision(ReentryState.ACCUMULATING, "independent A/V frontiers are not stable", video=video, audio=audio)
        if (
            video.estimated_end <= baseline_video
            or audio.estimated_end <= baseline_audio
        ):
            return ReentryDecision(ReentryState.ACCUMULATING, "both tracks have not advanced beyond the stall frontier", video=video, audio=audio)

        self._ledger.refresh()
        ledger = self._ledger.snapshot()
        access = ledger.video_access_point
        if ledger.fenced or access is None or access.generation != self.generation:
            return ReentryDecision(ReentryState.UNKNOWN, "decoder-safe committed video access point is unproven", video=video, audio=audio)
        if access.logical_start < 0 or access.pts < baseline_video or access.dts > access.pts:
            return ReentryDecision(ReentryState.UNKNOWN, "video access point is outside the sane committed timeline", video=video, audio=audio)

        with self._lock:
            packets = self._packets
        audio_after = [
            marker for marker in packets
            if marker.kind == "audio"
            and marker.complete
            and marker.logical_start >= access.logical_start
            and (marker.timeline_pts or marker.pts) >= access.pts - audio.cadence
        ]
        if not audio_after:
            return ReentryDecision(ReentryState.ACCUMULATING, "no committed audio boundary accompanies the video access point", video=video, audio=audio)
        first_audio = min(audio_after, key=lambda marker: marker.logical_start)
        first_audio_pts = first_audio.timeline_pts or first_audio.pts
        audio_offset = first_audio_pts - first_audio.pts
        first_audio_dts = (
            first_audio.dts + audio_offset
            if first_audio.dts is not None else None
        )
        if first_audio_dts is not None and first_audio_dts > first_audio_pts:
            return ReentryDecision(ReentryState.UNKNOWN, "audio decoder timestamp is not sane", video=video, audio=audio)
        if not self._within_seam(
            access.pts,
            Fraction(public_video_end),
            video.cadence,
            video.uncertainty,
        ):
            return ReentryDecision(ReentryState.ACCUMULATING, "video timestamp does not meet the public continuity frontier", video=video, audio=audio)
        if not self._within_seam(
            first_audio_pts,
            Fraction(public_audio_end),
            audio.cadence,
            audio.uncertainty,
        ):
            return ReentryDecision(ReentryState.ACCUMULATING, "audio timestamp does not meet the public continuity frontier", video=video, audio=audio)
        payload = self._spool.bytes_from(generation, access.logical_start)
        if payload is None or len(payload) < 188:
            return ReentryDecision(ReentryState.UNKNOWN, "decoder-safe TS bytes fell outside the bounded private spool", video=video, audio=audio)
        return ReentryDecision(
            ReentryState.READY,
            "private commit, independent A/V clocks, sane timestamps, and closed-GOP access point proven",
            access,
            payload,
            video,
            audio,
        )

    def invalidate(self, generation: int, reason: str) -> None:
        if int(generation) != self.generation:
            return
        self._spool.invalidate(reason)
        self._ledger.fence(generation, reason)

    def stop(self, timeout: float = 1.0) -> bool:
        self._ledger.stop()
        return self._worker.stop(timeout)
