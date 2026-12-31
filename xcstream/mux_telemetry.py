"""Bounded, shadow-only FFmpeg pre-mux packet telemetry.

``-stats_mux_pre`` records are deliberately treated as pending producer
evidence.  They become useful only after the committed TS observer supplies a
matching PES marker.  This module has no process, publication, reader,
recovery, slate, tuner, or timeline authority.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, replace
from enum import Enum
from fractions import Fraction
from typing import Callable, Iterable, Optional

from xcstream.continuity import ExactFrontierEvidence
from xcstream.media_timestamps import TrackBoundary


TELEMETRY_PREFIX = "XCMP|"
TELEMETRY_FORMAT = (
    "XCMP|{fidx}|{sidx}|{n}|{pts}|{dts}|{tb}|{size}|{key}"
)
MAX_TELEMETRY_LINE = 256
MAX_PACKET_RECORDS = 512
MIN_SHIFT_MATCHES = 3
MIN_CADENCE_INTERVALS = 8
MAX_CADENCE_PERIOD = 64
AV_NOPTS_VALUE = -(1 << 63)


class MuxTelemetryParseError(ValueError):
    """A line claimed to be XCMP telemetry but violated its fixed contract."""


class PacketEndState(str, Enum):
    UNKNOWN = "UNKNOWN"
    CANDIDATE = "CANDIDATE"
    EXACT = "EXACT"


@dataclass(frozen=True)
class MuxPacketRecord:
    generation: int
    file_index: int
    stream_index: int
    packet_number: int
    pts: int
    dts: int
    time_base: Fraction
    packet_size: int
    keyframe: bool

    @property
    def pts_time(self) -> Fraction:
        return self.pts * self.time_base

    @property
    def dts_time(self) -> Fraction:
        return self.dts * self.time_base


@dataclass(frozen=True)
class CommittedPacketMarker:
    """Container-only proof for one PES observed after publication truth."""

    generation: int
    kind: str
    pid: int
    pts: Fraction
    dts: Optional[Fraction]
    logical_start: int
    logical_end: Optional[int]
    complete: bool
    completion_reason: str
    commit_identity: str = ""
    timeline_pts: Optional[Fraction] = None
    declared_payload_size: Optional[int] = None
    committed_payload_progress: int = 0

    def rebased(self, offset: Fraction) -> "CommittedPacketMarker":
        return replace(self, timeline_pts=self.pts + Fraction(offset))

    @property
    def identity(self) -> tuple:
        return (
            self.generation,
            self.kind,
            self.pid,
            self.pts,
            self.dts,
            self.logical_start,
            self.commit_identity,
        )


@dataclass(frozen=True)
class PacketEndProof:
    state: PacketEndState
    kind: str
    end: Optional[Fraction]
    lower: Optional[Fraction]
    upper: Optional[Fraction]
    packet_number: Optional[int]
    sample_count: int
    reason: str

    @classmethod
    def unknown(cls, kind: str, reason: str) -> "PacketEndProof":
        return cls(
            PacketEndState.UNKNOWN,
            kind,
            None,
            None,
            None,
            None,
            0,
            str(reason),
        )


@dataclass(frozen=True)
class MuxTelemetrySnapshot:
    generation: int
    video: PacketEndProof
    audio: PacketEndProof
    fenced: bool
    reason: str
    parsed_records: int
    committed_markers: int
    dropped_records: int
    video_access_point: Optional["CommittedAccessPoint"] = None


@dataclass(frozen=True)
class CommittedAccessPoint:
    """Commit-fenced decoder access point from an FFmpeg encoded packet.

    The key flag is authoritative only for an XCstream-transcoded closed-GOP
    generation.  Callers must enforce that profile contract; this ledger only
    proves that the flagged packet and its containing PES were committed.
    """

    generation: int
    packet_number: int
    pts: Fraction
    dts: Fraction
    logical_start: int
    source: str


def parse_mux_telemetry_line(
    line: str,
    generation: int,
) -> MuxPacketRecord:
    """Parse the one prescribed XCMP format; accept no extensions."""
    value = str(line).rstrip("\r\n")
    if len(value) > MAX_TELEMETRY_LINE:
        raise MuxTelemetryParseError("telemetry line exceeds bound")
    fields = value.split("|")
    if len(fields) != 9 or fields[0] != TELEMETRY_PREFIX[:-1]:
        raise MuxTelemetryParseError("telemetry field contract mismatch")
    try:
        file_index = int(fields[1], 10)
        stream_index = int(fields[2], 10)
        packet_number = int(fields[3], 10)
        pts = int(fields[4], 10)
        dts = int(fields[5], 10)
        tb_num_text, tb_den_text = fields[6].split("/", 1)
        tb_num = int(tb_num_text, 10)
        tb_den = int(tb_den_text, 10)
        packet_size = int(fields[7], 10)
    except (TypeError, ValueError, ZeroDivisionError) as exc:
        raise MuxTelemetryParseError("invalid numeric telemetry field") from exc
    key = fields[8]
    if key not in ("K", "N"):
        raise MuxTelemetryParseError("invalid telemetry key flag")
    if not (0 <= file_index <= 64 and 0 <= stream_index <= 64):
        raise MuxTelemetryParseError("telemetry index outside bound")
    if packet_number < 0 or packet_number > (1 << 63) - 1:
        raise MuxTelemetryParseError("telemetry packet number outside bound")
    if pts == AV_NOPTS_VALUE or dts == AV_NOPTS_VALUE:
        raise MuxTelemetryParseError("telemetry timestamp unavailable")
    if tb_num <= 0 or tb_den <= 0 or tb_num > (1 << 31) or tb_den > (1 << 31):
        raise MuxTelemetryParseError("invalid telemetry timebase")
    if packet_size < 0 or packet_size > (1 << 31) - 1:
        raise MuxTelemetryParseError("telemetry packet size outside bound")
    return MuxPacketRecord(
        generation=int(generation),
        file_index=file_index,
        stream_index=stream_index,
        packet_number=packet_number,
        pts=pts,
        dts=dts,
        time_base=Fraction(tb_num, tb_den),
        packet_size=packet_size,
        keyframe=key == "K",
    )


class MuxTelemetryLedger:
    """Generation-owned bounded join of pre-mux and committed PES evidence."""

    _STREAM_BY_KIND = {"video": 0, "audio": 1}

    def __init__(
        self,
        generation: int,
        publish: Optional[
            Callable[[Optional[ExactFrontierEvidence], Optional[ExactFrontierEvidence]], None]
        ] = None,
        *,
        max_records: int = MAX_PACKET_RECORDS,
    ) -> None:
        self.generation = int(generation)
        self._publish = publish
        # Separate O(1) forensic endpoints. Never use these as commit proof.
        self._boundary_tracks = (TrackBoundary(), TrackBoundary())
        self._boundary_next = [0, 0]
        self._boundary_valid = True
        self._max_records = max(16, min(MAX_PACKET_RECORDS, int(max_records)))
        self._records: dict[int, deque[MuxPacketRecord]] = {
            0: deque(),
            1: deque(),
        }
        self._markers: dict[str, deque[CommittedPacketMarker]] = {
            "video": deque(),
            "audio": deque(),
        }
        self._marker_ids: set[tuple] = set()
        self._marker_complete: dict[tuple, bool] = {}
        self._shifts: dict[str, Fraction] = {}
        self._next_packet_number: dict[int, int] = {0: 0, 1: 0}
        self._ingress: deque[tuple[int, MuxPacketRecord]] = deque(
            maxlen=self._max_records,
        )
        self._ingress_sequence = 0
        self._next_ingress_sequence = 0
        self._lock = threading.Lock()
        self._pending_invalid = threading.Event()
        self._stopped = threading.Event()
        self._fenced = False
        self._reason = "mux telemetry has no committed match"
        self._parsed_records = 0
        self._committed_markers = 0
        self._dropped_records = 0
        self._video = PacketEndProof.unknown("video", self._reason)
        self._audio = PacketEndProof.unknown("audio", self._reason)
        self._video_access_point: Optional[CommittedAccessPoint] = None

    def stop(self) -> None:
        self._stopped.set()

    def fence(self, generation: int, reason: str) -> bool:
        """Permanently fail closed for this observer generation."""
        if int(generation) != self.generation:
            return False
        with self._lock:
            self._invalidate_locked(reason)
        self._publish_evidence(None, None)
        return True

    def _invalidate_locked(self, reason: str) -> None:
        self._fenced = True
        self._reason = str(reason)
        self._shifts.clear()
        self._video = PacketEndProof.unknown("video", self._reason)
        self._audio = PacketEndProof.unknown("audio", self._reason)
        self._video_access_point = None

    def _committed_video_access_point(
        self,
        records: list[MuxPacketRecord],
        markers: list[CommittedPacketMarker],
        starts: list[int],
        shift: Fraction,
        timeline_offset: Fraction,
    ) -> Optional[CommittedAccessPoint]:
        # A continuous-TS terminal video PES commonly has zero declared
        # length and therefore remains incomplete until the next PES starts.
        # That must keep the terminal *end* UNKNOWN, but it does not erase an
        # earlier key packet whose complete PES is bounded by a later start.
        for marker_index in range(len(markers) - 1, -1, -1):
            marker = markers[marker_index]
            if not marker.complete:
                continue
            start = starts[marker_index]
            if marker_index + 1 >= len(starts):
                continue
            end = starts[marker_index + 1] - 1
            key_index = next(
                (
                    index for index in range(end, start - 1, -1)
                    if records[index].keyframe
                ),
                None,
            )
            if key_index is None:
                continue
            record = records[key_index]
            return CommittedAccessPoint(
                generation=self.generation,
                packet_number=record.packet_number,
                pts=record.pts_time + shift + timeline_offset,
                dts=record.dts_time + shift + timeline_offset,
                logical_start=marker.logical_start,
                source="committed PES + FFmpeg closed-GOP key packet",
            )
        return None

    def _expire_record_marker_locked(
        self,
        kind: str,
        record: MuxPacketRecord,
    ) -> None:
        shift = self._shifts.get(kind)
        if shift is None:
            return
        markers = self._markers[kind]
        if not markers:
            return
        marker = markers[0]
        if (
            marker.pts == record.pts_time + shift
            and (
                marker.dts is None
                or marker.dts == record.dts_time + shift
            )
        ):
            expired = markers.popleft()
            self._marker_ids.discard(expired.identity)
            self._marker_complete.pop(expired.identity, None)

    def observe_line_nonblocking(self, line: str) -> bool:
        """Consume XCMP without ever waiting in the release-critical drain."""
        if not str(line).startswith(TELEMETRY_PREFIX):
            return False
        if self._stopped.is_set():
            return True
        try:
            record = parse_mux_telemetry_line(line, self.generation)
        except MuxTelemetryParseError:
            self._boundary_valid = False
            self._pending_invalid.set()
            return True
        if record.file_index == 0 and record.stream_index in (0, 1):
            index = record.stream_index
            if record.packet_number != self._boundary_next[index]:
                self._boundary_valid = False
            self._boundary_next[index] = record.packet_number + 1
            tracks = self._boundary_tracks
            updated = tracks[index].observe(record.pts_time, record.dts_time)
            self._boundary_tracks = ((updated, tracks[1]) if index == 0
                                     else (tracks[0], updated))
        else:
            self._boundary_valid = False
        # One generation has one stderr drain. deque.append is a bounded,
        # constant-time handoff under the interpreter lock and never waits on
        # the ledger's slower commit-correlation lock.
        sequence = self._ingress_sequence
        self._ingress_sequence += 1
        self._ingress.append((sequence, record))
        return True

    def timing_boundaries(self):
        """Non-waiting immutable endpoints; independent of correlation work."""
        return (*self._boundary_tracks, self._boundary_valid)

    def _drain_ingress_locked(self) -> None:
        while self._ingress:
            sequence, record = self._ingress.popleft()
            if sequence != self._next_ingress_sequence:
                self._dropped_records += max(
                    1,
                    sequence - self._next_ingress_sequence,
                )
                self._invalidate_locked("mux telemetry ingress capacity exceeded")
                self._next_ingress_sequence = sequence + 1
                self._ingress.clear()
                return
            self._next_ingress_sequence += 1
            if self._fenced:
                continue
            records = self._records.get(record.stream_index)
            if records is None or record.file_index != 0:
                self._invalidate_locked("unexpected FFmpeg output stream mapping")
                return
            expected = self._next_packet_number[record.stream_index]
            if record.packet_number != expected:
                self._invalidate_locked("mux telemetry packet sequence gap")
                return
            self._next_packet_number[record.stream_index] = expected + 1
            if len(records) >= self._max_records:
                kind = "video" if record.stream_index == 0 else "audio"
                if kind not in self._shifts:
                    self._dropped_records += 1
                    self._invalidate_locked("mux telemetry ledger capacity exceeded before anchoring")
                    return
                expired_record = records.popleft()
                self._expire_record_marker_locked(kind, expired_record)
            records.append(record)
            self._parsed_records += 1

    def refresh(self) -> None:
        """Recompute on an observer thread, never on FFmpeg's stderr drain."""
        if self._stopped.is_set():
            return
        with self._lock:
            if self._pending_invalid.is_set():
                self._pending_invalid.clear()
                self._invalidate_locked("malformed or interleaved mux telemetry")
            self._drain_ingress_locked()
            publish = self._recompute_locked()
        self._publish_evidence(*publish)

    def observe_committed_packets(
        self,
        generation: int,
        packets: Iterable[CommittedPacketMarker],
    ) -> bool:
        if self._stopped.is_set() or int(generation) != self.generation:
            return False
        with self._lock:
            if self._pending_invalid.is_set():
                self._pending_invalid.clear()
                self._invalidate_locked("malformed or interleaved mux telemetry")
            if self._fenced:
                return False
            for marker in packets:
                if marker.generation != self.generation or marker.kind not in self._markers:
                    self._invalidate_locked("committed packet generation or kind mismatch")
                    return False
                identity = marker.identity
                if identity in self._marker_ids:
                    # A later snapshot may upgrade the same active PES from
                    # incomplete to complete. Replace it without duplicating.
                    if marker.complete and not self._marker_complete.get(identity, False):
                        current = self._markers[marker.kind]
                        for index, existing in enumerate(current):
                            if existing.identity == identity:
                                current[index] = marker
                                self._marker_complete[identity] = True
                                break
                    continue
                if len(self._markers[marker.kind]) >= self._max_records:
                    if marker.kind not in self._shifts:
                        self._invalidate_locked("committed packet ledger exceeded before anchoring")
                        return False
                    expired = self._markers[marker.kind].popleft()
                    self._marker_ids.discard(expired.identity)
                    self._marker_complete.pop(expired.identity, None)
                self._marker_ids.add(identity)
                self._marker_complete[identity] = bool(marker.complete)
                self._markers[marker.kind].append(marker)
                self._committed_markers += 1
        # The existing validator monitor calls refresh(). Commit publication
        # therefore never performs correlation or waits on OutputClock.
        return not self._fenced

    @staticmethod
    def _periodic_next_delta(deltas: list[Fraction]) -> Optional[Fraction]:
        if len(deltas) < MIN_CADENCE_INTERVALS:
            return None
        if len(set(deltas[-MIN_CADENCE_INTERVALS:])) == 1:
            return deltas[-1]
        # A repeating PTS-delta pattern does not prove the terminal packet's
        # encoded duration.  At 44.1 kHz, for example, FFmpeg packet duration
        # can be the lower tick while the next hypothetical PTS delta is the
        # upper tick.  Keep that one-tick interval CANDIDATE.
        return None

    @staticmethod
    def _is_anchor(marker: CommittedPacketMarker) -> bool:
        return (
            marker.commit_identity == "live:0"
        )

    @staticmethod
    def _matching_record_indices(
        records: list[MuxPacketRecord],
        markers: list[CommittedPacketMarker],
        shift: Fraction,
    ) -> Optional[list[int]]:
        by_pts: dict[Fraction, list[int]] = {}
        for index, record in enumerate(records):
            by_pts.setdefault(record.pts_time + shift, []).append(index)
        indices: list[int] = []
        after = -1
        for marker in markers:
            candidates = [
                index
                for index in by_pts.get(marker.pts, ())
                if index > after and (
                    marker.dts is None
                    or records[index].dts_time + shift == marker.dts
                )
            ]
            if len(candidates) != 1:
                return None
            after = candidates[0]
            indices.append(after)
        return indices

    @staticmethod
    def _learn_payload_overhead(
        records: list[MuxPacketRecord],
        markers: list[CommittedPacketMarker],
        starts: list[int],
    ) -> Optional[Fraction]:
        samples: list[Fraction] = []
        for index in range(len(starts) - 1):
            declared = markers[index].declared_payload_size
            if declared is None or not markers[index].complete:
                continue
            packet_group = records[starts[index]:starts[index + 1]]
            if not packet_group:
                continue
            overhead = declared - sum(packet.packet_size for packet in packet_group)
            if overhead < 0:
                return None
            samples.append(Fraction(overhead, len(packet_group)))
        if len(samples) < 2 or len(set(samples[-2:])) != 1:
            return None
        learned = samples[-1]
        if any(value != learned for value in samples):
            return None
        return learned

    def _match_kind_locked(self, kind: str) -> PacketEndProof:
        stream_index = self._STREAM_BY_KIND[kind]
        records = list(self._records[stream_index])
        markers = list(self._markers[kind])
        if not records or not markers:
            return PacketEndProof.unknown(kind, "telemetry or commit evidence missing")
        learned = self._shifts.get(kind)
        if learned is None:
            if records[0].packet_number != 0 or not self._is_anchor(markers[0]):
                return PacketEndProof.unknown(kind, "initial committed packet anchor was not observed")
            learned = markers[0].pts - records[0].pts_time
            starts = self._matching_record_indices(records, markers, learned)
            if starts is None or len(starts) < MIN_SHIFT_MATCHES:
                return PacketEndProof.unknown(kind, "timestamp shift not yet corroborated")
            self._shifts[kind] = learned
        starts = self._matching_record_indices(records, markers, learned)
        if starts is None:
            self._invalidate_locked(f"{kind} timestamp shift or PES membership changed")
            return PacketEndProof.unknown(kind, self._reason)
        if any(marker.timeline_pts is None for marker in markers):
            return PacketEndProof.unknown(kind, "committed packet has no XCstream timeline mapping")
        timeline_offsets = {
            marker.timeline_pts - marker.pts
            for marker in markers
            if marker.timeline_pts is not None
        }
        if len(timeline_offsets) != 1:
            self._invalidate_locked(f"{kind} XCstream timeline mapping changed")
            return PacketEndProof.unknown(kind, self._reason)
        timeline_offset = next(iter(timeline_offsets))
        if kind == "video":
            self._video_access_point = self._committed_video_access_point(
                records,
                markers,
                starts,
                learned,
                timeline_offset,
            )
        terminal = markers[-1]
        if not terminal.complete:
            return PacketEndProof.unknown(kind, "terminal PES completion is unproven")

        declared = terminal.declared_payload_size
        overhead = self._learn_payload_overhead(records, markers, starts)
        if declared is None or overhead is None:
            return PacketEndProof.unknown(
                kind,
                "terminal PES packet membership cannot be bounded",
            )
        terminal_start = starts[-1]
        matches: list[int] = []
        payload = 0
        for index in range(terminal_start, len(records)):
            payload += records[index].packet_size
            count = index - terminal_start + 1
            framed = Fraction(payload, 1) + overhead * count
            if framed == declared:
                matches.append(index)
            if framed > declared:
                break
        if len(matches) != 1:
            return PacketEndProof.unknown(
                kind,
                "terminal PES size has no unique committed packet match",
            )
        terminal_index = matches[0]
        committed_records = records[:terminal_index + 1]
        ordered = sorted({
            record.pts_time + learned + timeline_offset
            for record in committed_records
        })
        if len(ordered) < MIN_CADENCE_INTERVALS + 1:
            return PacketEndProof.unknown(kind, "committed cadence has insufficient samples")
        deltas = [right - left for left, right in zip(ordered, ordered[1:])]
        if any(delta <= 0 for delta in deltas):
            return PacketEndProof.unknown(kind, "committed cadence is not positive")
        next_delta = self._periodic_next_delta(deltas)
        latest = ordered[-1]
        record = records[terminal_index]
        if next_delta is not None:
            end = latest + next_delta
            return PacketEndProof(
                PacketEndState.EXACT,
                kind,
                end,
                end,
                end,
                record.packet_number,
                len(ordered),
                "complete committed terminal PES with stable rational cadence",
            )
        # A terminal packet duration can fall below the smallest observed PTS
        # delta by the same quantization spread plus one 90 kHz tick (observed
        # with 44.1 kHz AC-3/E-AC-3). The payload is deliberately opaque, so
        # retain that bounded interval instead of inferring codec framing.
        minimum = min(deltas)
        maximum = max(deltas)
        lower = latest + minimum - (maximum - minimum) - Fraction(1, 90_000)
        upper = latest + maximum
        return PacketEndProof(
            PacketEndState.CANDIDATE,
            kind,
            None,
            lower,
            upper,
            record.packet_number,
            len(ordered),
            "terminal packet duration has multiple safe candidates",
        )

    def _recompute_locked(self) -> tuple[
        Optional[ExactFrontierEvidence],
        Optional[ExactFrontierEvidence],
    ]:
        if self._fenced:
            return None, None
        self._video_access_point = None
        self._video = self._match_kind_locked("video")
        if self._fenced:
            self._audio = PacketEndProof.unknown("audio", self._reason)
            return None, None
        self._audio = self._match_kind_locked("audio")
        if self._fenced:
            self._video = PacketEndProof.unknown("video", self._reason)
            return None, None
        video = self._evidence(self._video)
        audio = self._evidence(self._audio)
        return video, audio

    def _evidence(self, proof: PacketEndProof) -> Optional[ExactFrontierEvidence]:
        if proof.state != PacketEndState.EXACT or proof.end is None:
            return None
        return ExactFrontierEvidence(
            generation=self.generation,
            end=proof.end,
            packet_number=proof.packet_number if proof.packet_number is not None else -1,
            sample_count=proof.sample_count,
            source="committed PES + FFmpeg mux telemetry",
        )

    def _publish_evidence(
        self,
        video: Optional[ExactFrontierEvidence],
        audio: Optional[ExactFrontierEvidence],
    ) -> None:
        if self._publish is None:
            return
        try:
            self._publish(video, audio)
        except Exception:
            # Publication is observational. A consumer failure cannot escape
            # into FFmpeg stderr draining or the media writer.
            pass

    def snapshot(self) -> MuxTelemetrySnapshot:
        with self._lock:
            return MuxTelemetrySnapshot(
                self.generation,
                self._video,
                self._audio,
                self._fenced,
                self._reason,
                self._parsed_records,
                self._committed_markers,
                self._dropped_records,
                self._video_access_point,
            )
