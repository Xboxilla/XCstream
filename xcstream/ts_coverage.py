"""Bounded, observational MPEG-TS committed-coverage telemetry.

This module is intentionally not a demuxer.  It observes only the TS container
header, PAT/PMT tables, and PES PTS/DTS header fields needed to estimate the
exclusive committed ends of audio and video.  It never examines codec payloads
and has no recovery, publication, reader, or process-control authority.
"""

from __future__ import annotations

import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from fractions import Fraction
from typing import Callable, Optional

from xcstream.continuity import FrontierEstimate
from xcstream.mux_telemetry import CommittedPacketMarker
from xcstream.media_timestamps import TrackBoundary


TS_PACKET_BYTES = 188
PTS_TIMESCALE = 90_000
PTS_WRAP = 1 << 33
PTS_HALF_WRAP = 1 << 32
MAX_INPUT_CHUNK_BYTES = 256 * 1024
MAX_QUEUE_JOBS = 8
MAX_SECTION_BYTES = 4096
MAX_PES_HEADER_BYTES = 64
MAX_HISTORY_SAMPLES = 32
MAX_PACKET_MARKERS = 512
MAX_PROGRAMS = 16
MAX_TRACK_PIDS = 32

_VIDEO_STREAM_TYPES = frozenset((0x01, 0x02, 0x10, 0x1B, 0x24, 0x42))
_AUDIO_STREAM_TYPES = frozenset((0x03, 0x04, 0x0F, 0x11, 0x81, 0x87))
_PRIVATE_AUDIO_DESCRIPTORS = frozenset((0x6A, 0x7A))
_PRIVATE_AUDIO_REGISTRATIONS = frozenset((b"AC-3", b"EAC3", b"EC-3"))


def _mpeg_crc32(payload: bytes) -> int:
    crc = 0xFFFFFFFF
    for value in payload:
        crc ^= value << 24
        for _ in range(8):
            crc = (
                ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
                if crc & 0x80000000 else
                (crc << 1) & 0xFFFFFFFF
            )
    return crc


@dataclass(frozen=True)
class TSCoverageSnapshot:
    video: FrontierEstimate
    audio: FrontierEstimate
    first_pts: Optional[Fraction]
    last_video_dts: Optional[Fraction]
    last_audio_dts: Optional[Fraction]
    parsed_packets: int
    malformed_packets: int
    reason: str
    committed_packets: tuple[CommittedPacketMarker, ...] = ()


@dataclass(frozen=True)
class TSCoverageMetrics:
    submitted_jobs: int
    submitted_bytes: int
    processed_jobs: int
    processed_bytes: int
    dropped_jobs: int
    stale_jobs: int
    max_queue_depth: int
    processing_ns: int


class _TimestampUnwrapper:
    def __init__(self) -> None:
        self._last_raw: Optional[int] = None
        self._epoch = 0

    def reset(self) -> None:
        self._last_raw = None
        self._epoch = 0

    def unwrap(self, value: int) -> int:
        raw = int(value) & (PTS_WRAP - 1)
        previous = self._last_raw
        if previous is not None:
            delta = raw - previous
            if delta < -PTS_HALF_WRAP:
                self._epoch += PTS_WRAP
            elif delta > PTS_HALF_WRAP:
                # A late/reordered packet from the preceding wrap epoch.
                return raw + self._epoch - PTS_WRAP
        self._last_raw = raw
        return raw + self._epoch


class _TrackTiming:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._pts = deque(maxlen=MAX_HISTORY_SAMPLES)
        self._ticks = deque(maxlen=MAX_HISTORY_SAMPLES)
        self._estimate_cache: Optional[FrontierEstimate] = None
        self._dts = deque(maxlen=MAX_HISTORY_SAMPLES)
        self._unwrap = _TimestampUnwrapper()
        self._dts_unwrap = _TimestampUnwrapper()
        self._nominal_cadence: Optional[Fraction] = None
        self._reason = "insufficient committed timestamps"

    def reset(self, reason: str, *, reset_unwrap: bool = False) -> None:
        self._pts.clear()
        self._ticks.clear()
        self._estimate_cache = None
        self._dts.clear()
        self._reason = str(reason)
        if reset_unwrap:
            self._unwrap.reset()
            self._dts_unwrap.reset()

    def set_frame_rate(self, frame_rate: Optional[Fraction]) -> None:
        if self.kind != "video":
            return
        previous = self._nominal_cadence
        if frame_rate is None or frame_rate <= 0:
            self._nominal_cadence = None
        else:
            self._nominal_cadence = Fraction(1, 1) / frame_rate
        if self._nominal_cadence != previous:
            self._estimate_cache = None

    def observe(self, pts: int) -> Fraction:
        ticks = self._unwrap.unwrap(pts)
        observed = Fraction(ticks, PTS_TIMESCALE)
        self._pts.append(observed)
        self._ticks.append(ticks)
        self._estimate_cache = None
        return observed

    def observe_dts(self, dts: int) -> Fraction:
        observed = Fraction(self._dts_unwrap.unwrap(dts), PTS_TIMESCALE)
        self._dts.append(observed)
        return observed

    @property
    def last_dts(self) -> Optional[Fraction]:
        return self._dts[-1] if self._dts else None

    def estimate(self) -> FrontierEstimate:
        if self._estimate_cache is None:
            self._estimate_cache = self._estimate_ticks()
        return self._estimate_cache

    def _estimate_ticks(self) -> FrontierEstimate:
        # PTS is integral at 90 kHz; one tick is exactly the existing tolerance.
        ordered = sorted(set(self._ticks))
        if len(ordered) < 4:
            return FrontierEstimate.unknown(self._reason)
        deltas = [right - left for left, right in zip(ordered, ordered[1:])]
        maximum = PTS_TIMESCALE // (10 if self.kind == "video" else 2)
        deltas = [item for item in deltas if 0 < item <= maximum]
        if len(deltas) < 3:
            return FrontierEstimate.unknown("timestamp cadence is not bounded")

        cadence: Optional[Fraction] = None
        supporting = 0
        if self._nominal_cadence is not None:
            nominal = self._nominal_cadence
            if isinstance(nominal, Fraction):
                numerator = nominal.numerator * PTS_TIMESCALE
                denominator = nominal.denominator
                supporting = sum(abs(item * denominator - numerator) <= denominator for item in deltas)
            else:
                # Preserve legacy behaviour for callers supplying a float rate.
                supporting = sum(abs(Fraction(item, PTS_TIMESCALE) - nominal) <= Fraction(1, PTS_TIMESCALE)
                                 for item in deltas)
            if supporting >= 3 and supporting * 5 >= len(deltas) * 3:
                cadence = self._nominal_cadence
        if cadence is None:
            counts = Counter(deltas)
            # max keeps the first maximum, exactly as the original groups did.
            candidate = max(deltas, key=lambda item: counts[item-1] + counts[item] + counts[item+1])
            group = [item for item in deltas if abs(item - candidate) <= 1]
            supporting = len(group)
            if supporting < 3 or supporting * 5 < len(deltas) * 3:
                return FrontierEstimate.unknown("timestamp cadence is unstable")
            cadence = Fraction(sorted(group)[supporting // 2], PTS_TIMESCALE)

        last_pts = Fraction(ordered[-1], PTS_TIMESCALE)
        return FrontierEstimate(
            last_pts=last_pts,
            estimated_end=last_pts + cadence,
            cadence=cadence,
            uncertainty=cadence + Fraction(1, PTS_TIMESCALE),
            sample_count=len(ordered),
            confidence="STABLE",
            reason="stable committed PES timestamp cadence",
        )


@dataclass
class _ActivePES:
    pid: int
    kind: str
    logical_start: int
    declared_total: Optional[int]
    observed_payload: int = 0
    pts: Optional[Fraction] = None
    dts: Optional[Fraction] = None
    elementary_payload_size: Optional[int] = None


class _PSIAssembler:
    def __init__(self) -> None:
        self._buffer = bytearray()

    def reset(self) -> None:
        self._buffer.clear()

    def feed(self, payload: bytes, payload_unit_start: bool) -> list[bytes]:
        sections: list[bytes] = []
        if payload_unit_start:
            if not payload:
                self.reset()
                return sections
            pointer = payload[0]
            if pointer + 1 > len(payload):
                self.reset()
                return sections
            prefix = payload[1:1 + pointer]
            if self._buffer and prefix:
                self._buffer.extend(prefix)
                sections.extend(self._take_sections(allow_partial=False))
            elif self._buffer:
                self.reset()
            self._buffer.clear()
            payload = payload[1 + pointer:]
        if payload:
            self._buffer.extend(payload)
            sections.extend(self._take_sections(allow_partial=True))
        if len(self._buffer) > MAX_SECTION_BYTES:
            self.reset()
        return sections

    def _take_sections(self, *, allow_partial: bool) -> list[bytes]:
        found: list[bytes] = []
        while self._buffer:
            if self._buffer[0] == 0xFF:
                self._buffer.clear()
                break
            if len(self._buffer) < 3:
                break
            section_length = ((self._buffer[1] & 0x0F) << 8) | self._buffer[2]
            total = 3 + section_length
            if total < 8 or total > MAX_SECTION_BYTES:
                self._buffer.clear()
                break
            if len(self._buffer) < total:
                if not allow_partial:
                    self._buffer.clear()
                break
            found.append(bytes(self._buffer[:total]))
            del self._buffer[:total]
        return found


class MpegTsTimestampObserver:
    """Incremental PAT/PMT/PES timestamp observer with bounded state."""

    def __init__(
        self,
        frame_rate: Optional[Fraction] = None,
        *,
        generation: int = 0,
    ) -> None:
        self._generation = int(generation)
        self._carry = bytearray()
        self._carry_start = 0
        self._next_input_byte = 0
        self._assemblers: dict[int, _PSIAssembler] = {0: _PSIAssembler()}
        self._pmt_pids: set[int] = set()
        self._stream_kinds: dict[int, str] = {}
        self._streams_by_pmt: dict[int, dict[int, str]] = {}
        self._continuity: dict[int, int] = {}
        self._pes_headers: dict[int, bytearray] = {}
        self._active_pes: dict[int, _ActivePES] = {}
        self._packet_markers: deque[CommittedPacketMarker] = deque(
            maxlen=MAX_PACKET_MARKERS,
        )
        self._commit_identity = "live:0"
        self._video = _TrackTiming("video")
        self._audio = _TrackTiming("audio")
        self._video.set_frame_rate(frame_rate)
        self._first_pts: Optional[Fraction] = None
        self._parsed_packets = 0
        self._malformed_packets = 0
        self._reason = "no committed TS timestamps"
        self._forensic_tracks = (TrackBoundary(), TrackBoundary())
        self._forensic_pids = [None, None]
        self._forensic_valid = True
        self._pcr_pid = None
        self._pcr_unwrap = _TimestampUnwrapper()
        self._first_pcr = self._last_pcr = None

    def set_video_frame_rate(self, frame_rate: Optional[Fraction]) -> None:
        self._video.set_frame_rate(frame_rate)

    def reset(self, reason: str, *, reset_unwrap: bool = True) -> None:
        self._forensic_valid = False
        self._carry.clear()
        self._carry_start = 0
        self._next_input_byte = 0
        self._assemblers = {0: _PSIAssembler()}
        self._pmt_pids.clear()
        self._stream_kinds.clear()
        self._streams_by_pmt.clear()
        self._continuity.clear()
        self._pes_headers.clear()
        self._active_pes.clear()
        self._packet_markers.clear()
        self._commit_identity = "live:0"
        self._video.reset(reason, reset_unwrap=reset_unwrap)
        self._audio.reset(reason, reset_unwrap=reset_unwrap)
        self._first_pts = None
        self._reason = str(reason)


    def invalidate(self, reason: str) -> None:
        self._forensic_valid = False
        self._video.reset(reason)
        self._audio.reset(reason)
        self._reason = str(reason)

    def feed(self, data: bytes, *, logical_start: Optional[int] = None) -> None:
        if not data:
            return
        if len(data) > MAX_INPUT_CHUNK_BYTES:
            self.invalidate("observer input exceeds chunk bound")
            return
        view = bytes(data)
        start = self._next_input_byte if logical_start is None else int(logical_start)
        if start < 0:
            self.invalidate("negative observer byte position")
            return
        if self._carry and start != self._next_input_byte:
            self.invalidate("TS logical byte discontinuity")
            self._carry.clear()
            self._active_pes.clear()
        if not self._carry:
            self._carry_start = start
        self._next_input_byte = start + len(view)
        self._carry.extend(view)
        while len(self._carry) >= TS_PACKET_BYTES:
            if self._carry[0] != 0x47:
                next_sync = self._carry.find(b"\x47", 1, TS_PACKET_BYTES * 3)
                self._malformed_packets += 1
                self.invalidate("TS sync loss")
                if next_sync < 0:
                    consumed = len(self._carry) - TS_PACKET_BYTES + 1
                    del self._carry[:consumed]
                    self._carry_start += consumed
                    break
                del self._carry[:next_sync]
                self._carry_start += next_sync
                continue
            packet_start = self._carry_start
            packet = bytes(self._carry[:TS_PACKET_BYTES])
            del self._carry[:TS_PACKET_BYTES]
            self._carry_start += TS_PACKET_BYTES
            try:
                self._parse_packet(packet, packet_start)
            except (IndexError, ValueError):
                self._malformed_packets += 1
                self.invalidate("malformed TS metadata")

    def _parse_packet(self, packet: bytes, logical_start: int) -> None:
        self._parsed_packets += 1
        if len(packet) != TS_PACKET_BYTES or packet[0] != 0x47:
            raise ValueError("invalid TS packet")
        if packet[1] & 0x80:  # transport_error_indicator
            self.invalidate("TS transport error")
            return
        payload_unit_start = bool(packet[1] & 0x40)
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        adaptation_control = (packet[3] >> 4) & 0x03
        continuity_counter = packet[3] & 0x0F
        if packet[3] & 0xC0:
            self.invalidate("scrambled TS payload")
            return
        if adaptation_control == 0:
            raise ValueError("reserved adaptation control")
        offset = 4
        discontinuity = False
        if adaptation_control & 0x02:
            if offset >= len(packet):
                raise ValueError("missing adaptation length")
            adaptation_length = packet[offset]
            offset += 1
            if offset + adaptation_length > len(packet):
                raise ValueError("adaptation exceeds packet")
            if adaptation_length:
                discontinuity = bool(packet[offset] & 0x80)
                # PCR base/extension are TS adaptation metadata, not payload.
                # Forensic output clock only; never used by coverage authority.
                if packet[offset] & 0x10 and adaptation_length >= 7:
                    p = packet[offset + 1:offset + 7]
                    extension = ((p[4] & 1) << 8) | p[5]
                    if (p[4] & 0x7E) == 0x7E and extension < 300:
                        if self._pcr_pid is None:
                            self._pcr_pid = pid
                        if pid == self._pcr_pid:
                            if discontinuity:
                                self._forensic_valid = False
                            base = (p[0] << 25) | (p[1] << 17) | (p[2] << 9) | (p[3] << 1) | (p[4] >> 7)
                            value = Fraction(self._pcr_unwrap.unwrap(base) * 300 + extension, 27_000_000)
                            if self._first_pcr is None:
                                self._first_pcr = value
                            self._last_pcr = value
                    else:
                        self._forensic_valid = False
                elif packet[offset] & 0x10:
                    self._forensic_valid = False
            offset += adaptation_length
        has_payload = bool(adaptation_control & 0x01) and offset < len(packet)
        if discontinuity:
            self._continuity.pop(pid, None)
            if pid in self._stream_kinds:
                self.invalidate("declared TS discontinuity")
        tracked_pid = pid == 0 or pid in self._pmt_pids or pid in self._stream_kinds
        if has_payload and tracked_pid:
            previous = self._continuity.get(pid)
            if previous is not None and continuity_counter != ((previous + 1) & 0x0F):
                self.invalidate("TS continuity-counter gap")
                self._pes_headers.pop(pid, None)
                self._finalize_active(
                    pid,
                    logical_end=logical_start,
                    complete=False,
                    reason="TS continuity-counter gap",
                )
            self._continuity[pid] = continuity_counter
        if not has_payload or pid == 0x1FFF:
            return
        payload = packet[offset:]
        if pid == 0 or pid in self._pmt_pids:
            assembler = self._assemblers.setdefault(pid, _PSIAssembler())
            for section in assembler.feed(payload, payload_unit_start):
                if pid == 0:
                    self._parse_pat(section)
                else:
                    self._parse_pmt(pid, section)
            return
        if pid in self._stream_kinds:
            self._observe_pes(
                pid,
                payload,
                payload_unit_start,
                logical_start=logical_start,
                logical_end=logical_start + TS_PACKET_BYTES,
            )

    def _parse_pat(self, section: bytes) -> None:
        if (
            section[0] != 0x00
            or len(section) < 12
            or not (section[5] & 0x01)
            or _mpeg_crc32(section) != 0
        ):
            return
        section_end = len(section) - 4
        found: set[int] = set()
        for offset in range(8, section_end - 3, 4):
            program = (section[offset] << 8) | section[offset + 1]
            pid = ((section[offset + 2] & 0x1F) << 8) | section[offset + 3]
            if program:
                found.add(pid)
        if found:
            selected = set(sorted(found)[:MAX_PROGRAMS])
            if selected != self._pmt_pids:
                self._pmt_pids = selected
                self._streams_by_pmt = {
                    pid: streams
                    for pid, streams in self._streams_by_pmt.items()
                    if pid in selected
                }
                self._assemblers = {
                    pid: assembler
                    for pid, assembler in self._assemblers.items()
                    if pid == 0 or pid in selected
                }
                self._rebuild_stream_kinds()
            for pid in self._pmt_pids:
                self._assemblers.setdefault(pid, _PSIAssembler())

    @staticmethod
    def _private_audio(descriptors: bytes) -> bool:
        offset = 0
        while offset + 2 <= len(descriptors):
            tag = descriptors[offset]
            size = descriptors[offset + 1]
            end = offset + 2 + size
            if end > len(descriptors):
                return False
            value = descriptors[offset + 2:end]
            if tag in _PRIVATE_AUDIO_DESCRIPTORS:
                return True
            if tag == 0x05 and value[:4] in _PRIVATE_AUDIO_REGISTRATIONS:
                return True
            offset = end
        return False

    def _parse_pmt(self, pmt_pid: int, section: bytes) -> None:
        if (
            section[0] != 0x02
            or len(section) < 16
            or not (section[5] & 0x01)
            or _mpeg_crc32(section) != 0
        ):
            return
        program_info_length = ((section[10] & 0x0F) << 8) | section[11]
        offset = 12 + program_info_length
        section_end = len(section) - 4
        found: dict[int, str] = {}
        while offset + 5 <= section_end:
            stream_type = section[offset]
            pid = ((section[offset + 1] & 0x1F) << 8) | section[offset + 2]
            info_length = ((section[offset + 3] & 0x0F) << 8) | section[offset + 4]
            descriptor_end = offset + 5 + info_length
            if descriptor_end > section_end:
                return
            descriptors = section[offset + 5:descriptor_end]
            if stream_type in _VIDEO_STREAM_TYPES:
                found[pid] = "video"
            elif stream_type in _AUDIO_STREAM_TYPES:
                found[pid] = "audio"
            elif stream_type == 0x06 and self._private_audio(descriptors):
                found[pid] = "audio"
            offset = descriptor_end
        if found:
            # Other audio tracks have clocks of their own, and would be mixed into one.
            audio = min((pid for pid, kind in found.items() if kind == "audio"), default=None)
            self._streams_by_pmt[pmt_pid] = {
                pid: found[pid]
                for pid in sorted(found)[:MAX_TRACK_PIDS]
                if found[pid] == "video" or pid == audio
            }
            self._rebuild_stream_kinds()

    def _rebuild_stream_kinds(self) -> None:
        combined: dict[int, str] = {}
        for pmt_pid in sorted(self._streams_by_pmt):
            for pid, kind in sorted(self._streams_by_pmt[pmt_pid].items()):
                if len(combined) >= MAX_TRACK_PIDS:
                    break
                combined[pid] = kind
            if len(combined) >= MAX_TRACK_PIDS:
                break
        self._stream_kinds = combined
        retained_pids = {0, *self._pmt_pids, *combined}
        self._continuity = {
            pid: counter
            for pid, counter in self._continuity.items()
            if pid in retained_pids
        }
        self._pes_headers = {
            pid: header
            for pid, header in self._pes_headers.items()
            if pid in combined
        }

    def _marker_from_active(
        self,
        active: _ActivePES,
        *,
        logical_end: Optional[int],
        complete: bool,
        reason: str,
    ) -> Optional[CommittedPacketMarker]:
        if active.pts is None:
            return None
        return CommittedPacketMarker(
            generation=self._generation,
            kind=active.kind,
            pid=active.pid,
            pts=active.pts,
            dts=active.dts,
            logical_start=active.logical_start,
            logical_end=logical_end,
            complete=bool(complete),
            completion_reason=str(reason),
            commit_identity=self._commit_identity,
            declared_payload_size=active.elementary_payload_size,
            committed_payload_progress=max(0, int(active.observed_payload)),
        )

    def _finalize_active(
        self,
        pid: int,
        *,
        logical_end: Optional[int],
        complete: bool,
        reason: str,
    ) -> None:
        active = self._active_pes.pop(pid, None)
        if active is None:
            return
        marker = self._marker_from_active(
            active,
            logical_end=logical_end,
            complete=complete,
            reason=reason,
        )
        if marker is not None:
            self._packet_markers.append(marker)

    def _observe_pes(
        self,
        pid: int,
        payload: bytes,
        start: bool,
        *,
        logical_start: int,
        logical_end: int,
    ) -> None:
        if start:
            previous = self._active_pes.get(pid)
            if previous is not None:
                previous_complete = previous.declared_total is None
                self._finalize_active(
                    pid,
                    logical_end=logical_start,
                    complete=previous_complete,
                    reason=(
                        "next committed PES start"
                        if previous_complete else
                        "declared PES ended before required payload"
                    ),
                )
                if not previous_complete:
                    self.invalidate("declared PES payload incomplete")
            declared_total: Optional[int] = None
            if len(payload) >= 6 and payload[:3] == b"\x00\x00\x01":
                declared = (payload[4] << 8) | payload[5]
                declared_total = 6 + declared if declared else None
            self._active_pes[pid] = _ActivePES(
                pid=pid,
                kind=self._stream_kinds[pid],
                logical_start=logical_start,
                declared_total=declared_total,
                observed_payload=len(payload),
            )
            self._pes_headers[pid] = bytearray(payload[:MAX_PES_HEADER_BYTES])
        else:
            active = self._active_pes.get(pid)
            if active is not None:
                active.observed_payload += len(payload)
            if pid in self._pes_headers and len(self._pes_headers[pid]) < MAX_PES_HEADER_BYTES:
                remaining = MAX_PES_HEADER_BYTES - len(self._pes_headers[pid])
                self._pes_headers[pid].extend(payload[:remaining])
            elif active is None:
                return
        if pid not in self._pes_headers:
            active = self._active_pes.get(pid)
            if (
                active is not None
                and active.declared_total is not None
                and active.observed_payload >= active.declared_total
            ):
                self._finalize_active(
                    pid,
                    logical_end=logical_end,
                    complete=True,
                    reason="declared PES payload committed",
                )
            return
        header = self._pes_headers[pid]
        if len(header) < 9:
            return
        if header[:3] != b"\x00\x00\x01":
            self._pes_headers.pop(pid, None)
            self._finalize_active(
                pid,
                logical_end=logical_end,
                complete=False,
                reason="invalid PES start code",
            )
            return
        active = self._active_pes.get(pid)
        if active is not None and active.declared_total is None and len(header) >= 6:
            declared = (header[4] << 8) | header[5]
            active.declared_total = 6 + declared if declared else None
        header_size = 9 + header[8]
        if header_size > MAX_PES_HEADER_BYTES:
            self.invalidate("PES header exceeds observer bound")
            self._pes_headers.pop(pid, None)
            return
        if len(header) < header_size:
            return
        active = self._active_pes.get(pid)
        if active is not None and active.declared_total is not None:
            elementary_size = active.declared_total - header_size
            if elementary_size < 0:
                self._finalize_active(
                    pid,
                    logical_end=logical_end,
                    complete=False,
                    reason="declared PES length is shorter than its header",
                )
                self.invalidate("invalid declared PES payload length")
                self._pes_headers.pop(pid, None)
                return
            active.elementary_payload_size = elementary_size
        pts_dts_flags = (header[7] >> 6) & 0x03
        pts: Optional[int] = None
        if pts_dts_flags in (0x02, 0x03) and header[8] >= 5:
            expected_prefix = 0x03 if pts_dts_flags == 0x03 else 0x02
            pts = self._decode_timestamp(bytes(header[9:14]), expected_prefix)
            if pts is None:
                self._forensic_valid = False
                timing = self._video if self._stream_kinds[pid] == "video" else self._audio
                timing.reset("invalid PES PTS marker bits")
                self._reason = "invalid PES PTS marker bits"
                self._pes_headers.pop(pid, None)
                return
        elif pts_dts_flags == 0x01:
            self._forensic_valid = False
            timing = self._video if self._stream_kinds[pid] == "video" else self._audio
            timing.reset("reserved PES timestamp flags")
            self._reason = "reserved PES timestamp flags"
            self._pes_headers.pop(pid, None)
            return
        if pts is not None:
            timing = self._video if self._stream_kinds[pid] == "video" else self._audio
            observed = timing.observe(pts)
            observed_dts: Optional[Fraction] = None
            if pts_dts_flags == 0x03:
                dts = (
                    self._decode_timestamp(bytes(header[14:19]), 0x01)
                    if header[8] >= 10 else
                    None
                )
                if dts is None:
                    self._forensic_valid = False
                    timing.reset("invalid PES DTS marker bits")
                    self._reason = "invalid PES DTS marker bits"
                    self._pes_headers.pop(pid, None)
                    return
                observed_dts = timing.observe_dts(dts)
            active = self._active_pes.get(pid)
            if active is not None:
                active.pts = observed
                active.dts = observed_dts
            if self._first_pts is None or observed < self._first_pts:
                self._first_pts = observed
            index = 0 if self._stream_kinds[pid] == "video" else 1
            if self._forensic_pids[index] not in (None, pid):
                self._forensic_valid = False
            self._forensic_pids[index] = pid
            tracks = self._forensic_tracks
            updated = tracks[index].observe(observed, observed_dts)
            self._forensic_tracks = ((updated, tracks[1]) if index == 0 else (tracks[0], updated))
            self._reason = "committed PES timestamps observed"
        self._pes_headers.pop(pid, None)
        active = self._active_pes.get(pid)
        if (
            active is not None
            and active.declared_total is not None
            and active.observed_payload >= active.declared_total
        ):
            self._finalize_active(
                pid,
                logical_end=logical_end,
                complete=True,
                reason="declared PES payload committed",
            )

    def timing_boundaries(self):
        return (*self._forensic_tracks, self._pcr_pid, self._first_pcr,
                self._last_pcr, "committed TS PES/PCR", self._forensic_valid)


    @staticmethod
    def _decode_timestamp(field: bytes, prefix: int) -> Optional[int]:
        if len(field) != 5:
            return None
        if (field[0] >> 4) != prefix:
            return None
        if not (field[0] & 1 and field[2] & 1 and field[4] & 1):
            return None
        return (
            ((field[0] >> 1) & 0x07) << 30
            | field[1] << 22
            | ((field[2] >> 1) & 0x7F) << 15
            | field[3] << 7
            | ((field[4] >> 1) & 0x7F)
        )

    def snapshot(self) -> TSCoverageSnapshot:
        packets = list(self._packet_markers)
        for active in self._active_pes.values():
            marker = self._marker_from_active(
                active,
                logical_end=None,
                complete=False,
                reason="terminal PES completion unproven",
            )
            if marker is not None:
                packets.append(marker)
        packets.sort(key=lambda item: (item.logical_start, item.pid))
        return TSCoverageSnapshot(
            video=self._video.estimate(),
            audio=self._audio.estimate(),
            first_pts=self._first_pts,
            last_video_dts=self._video.last_dts,
            last_audio_dts=self._audio.last_dts,
            parsed_packets=self._parsed_packets,
            malformed_packets=self._malformed_packets,
            reason=self._reason,
            committed_packets=tuple(packets),
        )


@dataclass(frozen=True)
class _BytesJob:
    generation: int
    epoch: int
    logical_start: int
    payload: bytes




class TSCoverageWorker:
    """One bounded worker; submit methods never wait for observer work."""

    def __init__(
        self,
        generation: int,
        publish: Callable[[int, FrontierEstimate, FrontierEstimate], None],
        *,
        timeline_origin: Fraction = Fraction(0, 1),
        frame_rate: Optional[Fraction] = None,
        publish_packets: Optional[
            Callable[[int, tuple[CommittedPacketMarker, ...]], None]
        ] = None,
    ) -> None:
        self.generation = int(generation)
        self._publish = publish
        self._timeline_origin = Fraction(timeline_origin)
        self._publish_packets = publish_packets
        self._observer = MpegTsTimestampObserver(
            frame_rate,
            generation=self.generation,
        )
        self._observer_lock = threading.Lock()
        self._queue = deque(maxlen=MAX_QUEUE_JOBS)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._starting_thread: Optional[threading.Thread] = None
        self._overrun = False
        self._epoch = 0
        self._confidence_fenced = False
        self._expected_logical_byte: Optional[int] = None
        self._live_offset: Optional[Fraction] = None
        self._rebased_markers: dict[int, tuple[CommittedPacketMarker, Fraction, CommittedPacketMarker]] = {}
        self._submitted_jobs = 0
        self._submitted_bytes = 0
        self._processed_jobs = 0
        self._processed_bytes = 0
        self._dropped_jobs = 0
        self._stale_jobs = 0
        self._max_queue_depth = 0
        self._processing_ns = 0
        self._timing_boundaries = None


    def start(self) -> None:
        with self._lock:
            if self._thread is not None or self._stop.is_set():
                return
            def run_worker() -> None:
                with self._lock:
                    self._starting_thread = None
                self._run()

            self._thread = threading.Thread(
                target=run_worker,
                daemon=True,
                name=f"ts-coverage-{self.generation}",
            )
            self._starting_thread = self._thread
            try:
                self._thread.start()
            except Exception:
                if not bool(getattr(self._thread, "is_alive", lambda: False)()):
                    self._starting_thread = None
                    self._thread = None
                raise
            except BaseException:
                # A signal can interrupt Thread.start() after native creation
                # but before Python publishes _started.  run_worker owns the
                # eventual clearance; teardown must fail closed until then.
                raise
            else:
                self._starting_thread = None

    def stop(self, timeout: float = 0.0) -> bool:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread() and timeout > 0:
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    thread.join(timeout=remaining)
                    break
                except RuntimeError:
                    time.sleep(min(0.01, remaining))
        with self._lock:
            starting = self._starting_thread
        return (
            starting is None
            and (
                thread is None
                or thread is threading.current_thread()
                or not bool(getattr(thread, "is_alive", lambda: True)())
            )
        )

    def set_video_frame_rate(self, frame_rate: Optional[Fraction]) -> None:
        # Profile discovery is rare and outside the media writer.  It may wait
        # for a bounded observer parse, but producer submission never does.
        with self._observer_lock:
            self._observer.set_video_frame_rate(frame_rate)

    def snapshot(self) -> TSCoverageSnapshot:
        """Return bounded observer state without exposing its parser internals."""
        with self._observer_lock:
            return self._observer.snapshot()

    def timing_boundaries(self):
        """Last published immutable forensic sample; never waits for parsing."""
        sample = self._timing_boundaries
        if sample is not None and self._dropped_jobs:
            return (*sample[:-1], False)
        return sample

    def submit_bytes(self, generation: int, logical_start: int, payload: bytes) -> bool:
        if self._stop.is_set() or int(generation) != self.generation:
            return False
        if not self._lock.acquire(blocking=False):
            self._overrun = True
            self._epoch += 1
            self._confidence_fenced = True
            self._dropped_jobs += 1
            return False
        try:
            if len(payload) > MAX_INPUT_CHUNK_BYTES or len(self._queue) >= MAX_QUEUE_JOBS:
                self._overrun = True
                self._epoch += 1
                self._confidence_fenced = True
                self._dropped_jobs += 1
                return False
            bounded = bytes(payload)
            self._queue.append(
                _BytesJob(
                    self.generation,
                    self._epoch,
                    int(logical_start),
                    bounded,
                )
            )
            self._submitted_jobs += 1
            self._submitted_bytes += len(bounded)
            self._max_queue_depth = max(self._max_queue_depth, len(self._queue))
        finally:
            self._lock.release()
        self._wake.set()
        return True


    def metrics(self) -> TSCoverageMetrics:
        with self._lock:
            return TSCoverageMetrics(
                self._submitted_jobs,
                self._submitted_bytes,
                self._processed_jobs,
                self._processed_bytes,
                self._dropped_jobs,
                self._stale_jobs,
                self._max_queue_depth,
                self._processing_ns,
            )

    def _unknown(self, reason: str) -> None:
        if self._timing_boundaries is not None:
            self._timing_boundaries = (*self._timing_boundaries[:-1], False)
        unknown = FrontierEstimate.unknown(reason)
        try:
            self._publish(self.generation, unknown, unknown)
        except Exception:
            pass

    def _publish_snapshot(
        self,
        offset: Fraction,
        *,
        packet_offset: Optional[Fraction] = None,
    ) -> None:
        with self._observer_lock:
            snapshot = self._observer.snapshot()
            self._timing_boundaries = self._observer.timing_boundaries()
        video = snapshot.video.rebased(offset)
        audio = snapshot.audio.rebased(offset)
        try:
            self._publish(self.generation, video, audio)
        except Exception:
            pass
        if self._publish_packets is not None:
            committed_offset = (
                Fraction(packet_offset)
                if packet_offset is not None else
                Fraction(offset)
            )
            packets = self._rebased_window(snapshot.committed_packets, committed_offset)
            try:
                self._publish_packets(self.generation, packets)
            except Exception:
                pass

    def _rebased_window(
        self, markers: tuple[CommittedPacketMarker, ...], offset: Fraction,
    ) -> tuple[CommittedPacketMarker, ...]:
        # Keep the full published window. Retaining each immutable source
        # prevents id reuse; offset checks also cover explicit rebase changes.
        previous = self._rebased_markers
        current = {}
        result = []
        for marker in markers:
            cached = previous.get(id(marker))
            if cached is None or cached[0] is not marker or cached[1] != offset:
                cached = (marker, offset, marker.rebased(offset))
            current[id(marker)] = cached
            result.append(cached[2])
        # No history beyond the observer's bounded current window is retained.
        self._rebased_markers = current
        return tuple(result)

    def _process_bytes(self, job: _BytesJob) -> None:
        resynchronized = False
        with self._observer_lock:
            if (
                self._expected_logical_byte is not None
                and job.logical_start != self._expected_logical_byte
            ):
                self._observer.invalidate("committed-byte observation gap")
                resynchronized = job.epoch == self._epoch
            self._expected_logical_byte = job.logical_start + len(job.payload)
            self._observer.feed(job.payload, logical_start=job.logical_start)
            # Origin/reason do not require constructing the full marker window.
            # Keep the publication snapshot at its original lock boundary so a
            # concurrent profile update is reflected in this job, as before.
            first_pts = self._observer._first_pts
            reason = self._observer._reason
        if resynchronized:
            self._confidence_fenced = False
        if self._live_offset is None and first_pts is not None:
            self._live_offset = self._timeline_origin - first_pts
        if self._confidence_fenced:
            self._unknown("observer queue overrun awaiting byte resynchronization")
        elif self._live_offset is None:
            self._unknown(reason)
        else:
            self._publish_snapshot(self._live_offset)


    def _run(self) -> None:
        while True:
            self._wake.wait(0.25)
            self._wake.clear()
            while True:
                with self._lock:
                    job = self._queue.popleft() if self._queue else None
                    overrun = self._overrun
                    self._overrun = False
                if overrun:
                    with self._observer_lock:
                        self._observer.invalidate("observer queue overrun")
                    self._confidence_fenced = True
                    self._unknown("observer queue overrun")
                if job is None:
                    break
                if job.generation != self.generation:
                    with self._lock:
                        self._stale_jobs += 1
                    continue
                started = time.perf_counter_ns()
                self._process_bytes(job)
                processed = len(job.payload)
                elapsed = time.perf_counter_ns() - started
                with self._lock:
                    self._processed_jobs += 1
                    self._processed_bytes += processed
                    self._processing_ns += elapsed
            if self._stop.is_set():
                with self._lock:
                    if not self._queue:
                        break
