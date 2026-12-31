"""Read-only session timeline and committed-coverage observations.

The timeline describes output; it does
not select recovery actions, alter timestamps, publish media, or interact
with readers.  The existing engine remains authoritative while these values
are characterized against real output.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Optional


MediaTime = Fraction


def media_time(value: Any, timescale: int = 1) -> MediaTime:
    """Return an exact media-time value without a floating-point accumulator."""
    scale = int(timescale)
    if scale <= 0:
        raise ValueError("timescale must be positive")
    if isinstance(value, Fraction):
        return value / scale
    if isinstance(value, int):
        return Fraction(value, scale)
    return Fraction(str(value)) / scale


def _ceil_fraction(value: Fraction) -> int:
    return -(-value.numerator // value.denominator)


@dataclass(frozen=True)
class RationalGOPGrid:
    """Frame-representable seek points near an exact rational target grid."""

    frame_rate: Fraction
    target_duration: Fraction = Fraction(2, 1)
    origin: Fraction = Fraction(0, 1)

    def __post_init__(self) -> None:
        if self.frame_rate <= 0:
            raise ValueError("frame rate must be positive")
        if self.target_duration <= 0:
            raise ValueError("target duration must be positive")

    @classmethod
    def from_rate(
        cls,
        numerator: int,
        denominator: int = 1,
        *,
        target_duration: Fraction = Fraction(2, 1),
        origin: Fraction = Fraction(0, 1),
    ) -> "RationalGOPGrid":
        return cls(
            Fraction(int(numerator), int(denominator)),
            target_duration,
            origin,
        )

    def frame_index(self, boundary_number: int) -> int:
        boundary = int(boundary_number)
        if boundary < 0:
            raise ValueError("boundary number must be non-negative")
        return _ceil_fraction(
            boundary * self.target_duration * self.frame_rate
        )

    def boundary(self, boundary_number: int) -> Fraction:
        return self.origin + Fraction(
            self.frame_index(boundary_number),
            1,
        ) / self.frame_rate

    def frames_in_gop(self, boundary_number: int) -> int:
        boundary = int(boundary_number)
        return self.frame_index(boundary + 1) - self.frame_index(boundary)


@dataclass(frozen=True)
class TrackFrontiers:
    """Exclusive committed ends for independently observed media tracks."""

    video: Optional[Fraction] = None
    audio: Optional[Fraction] = None


@dataclass(frozen=True)
class FrontierEstimate:
    """Bounded committed-track estimate; UNKNOWN is an explicit safe result."""

    last_pts: Optional[Fraction] = None
    estimated_end: Optional[Fraction] = None
    cadence: Optional[Fraction] = None
    uncertainty: Optional[Fraction] = None
    sample_count: int = 0
    confidence: str = "UNKNOWN"
    reason: str = "insufficient committed timestamps"

    @property
    def known(self) -> bool:
        return (
            self.confidence == "STABLE"
            and self.last_pts is not None
            and self.estimated_end is not None
            and self.cadence is not None
            and self.uncertainty is not None
        )

    @classmethod
    def unknown(cls, reason: str) -> "FrontierEstimate":
        return cls(reason=str(reason))

    def rebased(self, offset: Fraction) -> "FrontierEstimate":
        if not self.known:
            return self
        exact_offset = media_time(offset)
        return FrontierEstimate(
            last_pts=self.last_pts + exact_offset,
            estimated_end=self.estimated_end + exact_offset,
            cadence=self.cadence,
            uncertainty=self.uncertainty,
            sample_count=self.sample_count,
            confidence=self.confidence,
            reason=self.reason,
        )


@dataclass(frozen=True)
class ContinuityProfile:
    """Observed output characteristics; never used to configure media."""

    video_codec: str = ""
    video_profile: str = ""
    video_level: str = ""
    width: int = 0
    height: int = 0
    frame_rate: Optional[Fraction] = None
    pixel_format: str = ""
    color_primaries: str = ""
    color_transfer: str = ""
    color_space: str = ""
    color_range: str = ""
    sample_aspect_ratio: str = ""
    video_timebase: Optional[Fraction] = None
    bit_depth: int = 0
    has_b_frames: int = 0
    decoder_config_fingerprint: str = ""
    encoder_mode: str = ""
    quality_mode: str = ""
    audio_codec: str = ""
    audio_timebase: Optional[Fraction] = None
    sample_rate: int = 0
    channels: int = 0
    channel_layout: str = ""
    audio_encoder_delay_samples: int = 0
    audio_config_fingerprint: str = ""
    container: str = ""
    mux_fingerprint: str = ""

    @property
    def gop_grid(self) -> Optional[RationalGOPGrid]:
        if self.frame_rate is None:
            return None
        return RationalGOPGrid(self.frame_rate)

    @classmethod
    def from_probe(cls, details: dict[str, Any]) -> "ContinuityProfile":
        video = details.get("video", {}) or {}
        audio = details.get("audio", {}) or {}
        rate: Optional[Fraction] = None
        for key in ("avg_frame_rate", "r_frame_rate"):
            raw = str(video.get(key, "")).strip()
            if raw and raw not in ("0/0", "N/A"):
                try:
                    candidate = Fraction(raw)
                except (ValueError, ZeroDivisionError):
                    continue
                if candidate > 0:
                    rate = candidate
                    break

        def _integer(mapping: dict[str, Any], key: str) -> int:
            try:
                return max(0, int(mapping.get(key, 0)))
            except (TypeError, ValueError):
                return 0

        def _fraction(mapping: dict[str, Any], key: str) -> Optional[Fraction]:
            raw = str(mapping.get(key, "")).strip()
            if not raw or raw in ("0/0", "N/A"):
                return None
            try:
                value = Fraction(raw)
            except (ValueError, ZeroDivisionError):
                return None
            return value if value > 0 else None

        pixel_format = str(video.get("pix_fmt", ""))
        bit_depth = _integer(video, "bits_per_raw_sample")
        if bit_depth <= 0:
            bit_depth = 10 if ("10" in pixel_format or pixel_format.startswith("p010")) else 8

        return cls(
            video_codec=str(video.get("codec_name", "")),
            video_profile=str(video.get("profile", "")),
            video_level=str(video.get("level", "")),
            width=_integer(video, "width"),
            height=_integer(video, "height"),
            frame_rate=rate,
            pixel_format=pixel_format,
            color_primaries=str(video.get("color_primaries", "")),
            color_transfer=str(video.get("color_transfer", "")),
            color_space=str(video.get("color_space", "")),
            color_range=str(video.get("color_range", "")),
            sample_aspect_ratio=str(video.get("sample_aspect_ratio", "")),
            video_timebase=_fraction(video, "time_base"),
            bit_depth=bit_depth,
            has_b_frames=_integer(video, "has_b_frames"),
            decoder_config_fingerprint=str(video.get("decoder_config_fingerprint", "")),
            encoder_mode=str(details.get("encoder_mode", "")),
            quality_mode=str(details.get("quality_mode", "")),
            audio_codec=str(audio.get("codec_name", "")),
            audio_timebase=_fraction(audio, "time_base"),
            sample_rate=_integer(audio, "sample_rate"),
            channels=_integer(audio, "channels"),
            channel_layout=str(audio.get("channel_layout", "")),
            audio_encoder_delay_samples=_integer(audio, "initial_padding"),
            audio_config_fingerprint=str(audio.get("decoder_config_fingerprint", "")),
            container=str((details.get("format", {}) or {}).get("format_name", "")),
            mux_fingerprint=str(details.get("mux_fingerprint", "")),
        )

    @property
    def activation_ready(self) -> bool:
        return (
            bool(self.video_codec)
            and self.width > 0
            and self.height > 0
            and self.frame_rate is not None
            and bool(self.pixel_format)
            and self.bit_depth in (8, 10)
            and bool(self.audio_codec)
            and self.sample_rate > 0
            and self.channels > 0
            and bool(self.decoder_config_fingerprint)
            and bool(self.audio_config_fingerprint)
            and bool(self.mux_fingerprint)
        )




@dataclass(frozen=True)
class ExactFrontierEvidence:
    """Optional shadow proof for one exactly commit-fenced track endpoint.

    Exact evidence is intentionally separate from the conservative frontier
    estimates used for timing analysis.  Merely observing it cannot publish media,
    alter the presentation clock, or authorize recovery.
    """

    generation: int
    end: Fraction
    packet_number: int
    sample_count: int
    source: str


@dataclass(frozen=True)
class TSCheckpoint:
    """FFmpeg media time whose reported output bytes are now writer-committed."""

    writer_generation: int
    written_bytes: int
    media_time: Fraction


@dataclass(frozen=True)
class CoverageSnapshot:
    session_generation: int
    writer_generation: int
    anchor: Optional[Fraction]
    ffmpeg_progress: Optional[Fraction]
    committed: TrackFrontiers
    published: Optional[Fraction]
    retained_start: Optional[Fraction]
    retained_end: Optional[Fraction]
    written_bytes: int
    ts_checkpoints: tuple[TSCheckpoint, ...]
    profile: Optional[ContinuityProfile]
    video_estimate: FrontierEstimate
    audio_estimate: FrontierEstimate
    video_estimate_at: Optional[float]
    audio_estimate_at: Optional[float]
    presentation_anchor: Optional[Fraction]
    presentation_anchor_at: Optional[float]
    exact_video: Optional[ExactFrontierEvidence]
    exact_audio: Optional[ExactFrontierEvidence]


class OutputClock:
    """Session-owned observational clock and coverage ledger.

    FFmpeg progress, committed publication coverage, active retention, and
    reader state are intentionally different concepts.  This class has no
    reader API, so an HTTP client cannot advance or control publication time.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._session_generation = 0
        self._writer_generation = 0
        self._generation_origin = Fraction(0, 1)
        self._anchor: Optional[Fraction] = None
        self._ffmpeg_progress: Optional[Fraction] = None
        self._video_commit: Optional[Fraction] = None
        self._audio_commit: Optional[Fraction] = None
        self._published: Optional[Fraction] = None
        self._retained_start: Optional[Fraction] = None
        self._retained_end: Optional[Fraction] = None
        self._written_bytes = 0
        self._pending_ts: list[tuple[int, Fraction]] = []
        self._ts_checkpoints: list[TSCheckpoint] = []
        self._retention_reanchor_after_bytes: Optional[int] = None
        self._profile: Optional[ContinuityProfile] = None
        self._video_estimate = FrontierEstimate.unknown("session not observed")
        self._audio_estimate = FrontierEstimate.unknown("session not observed")
        self._video_estimate_at: Optional[float] = None
        self._audio_estimate_at: Optional[float] = None
        self._presentation_anchor: Optional[Fraction] = None
        self._presentation_anchor_at: Optional[float] = None
        self._exact_video: Optional[ExactFrontierEvidence] = None
        self._exact_audio: Optional[ExactFrontierEvidence] = None

    @staticmethod
    def _later(
        current: Optional[Fraction],
        candidate: Optional[Fraction],
    ) -> Optional[Fraction]:
        if candidate is None:
            return current
        if current is None or candidate > current:
            return candidate
        return current

    def reset(self, session_generation: int) -> None:
        with self._lock:
            self._session_generation = int(session_generation)
            self._writer_generation = 0
            self._generation_origin = Fraction(0, 1)
            self._anchor = None
            self._ffmpeg_progress = None
            self._video_commit = None
            self._audio_commit = None
            self._published = None
            self._retained_start = None
            self._retained_end = None
            self._written_bytes = 0
            self._pending_ts.clear()
            self._ts_checkpoints.clear()
            self._retention_reanchor_after_bytes = None
            self._profile = None
            self._video_estimate = FrontierEstimate.unknown("session reset")
            self._audio_estimate = FrontierEstimate.unknown("session reset")
            self._video_estimate_at = None
            self._audio_estimate_at = None
            self._presentation_anchor = None
            self._presentation_anchor_at = None
            self._exact_video = None
            self._exact_audio = None

    def begin_generation(
        self,
        session_generation: int,
        writer_generation: int,
        *,
        origin: Fraction = Fraction(0, 1),
    ) -> bool:
        with self._lock:
            if int(session_generation) != self._session_generation:
                return False
            writer = int(writer_generation)
            if writer < self._writer_generation:
                return False
            self._writer_generation = writer
            self._generation_origin = media_time(origin)
            self._ffmpeg_progress = None
            self._written_bytes = 0
            self._pending_ts.clear()
            self._retention_reanchor_after_bytes = None
            # Active-generation retention is separate from session publication.
            self._retained_start = None
            self._retained_end = None
            self._video_estimate = FrontierEstimate.unknown(
                "writer generation has no committed TS timing"
            )
            self._audio_estimate = FrontierEstimate.unknown(
                "writer generation has no committed TS timing"
            )
            self._video_estimate_at = None
            self._audio_estimate_at = None
            self._presentation_anchor = None
            self._presentation_anchor_at = None
            self._exact_video = None
            self._exact_audio = None
            return True

    def _advance_presentation_anchor_locked(self, observed_at: float) -> None:
        if not self._video_estimate.known or not self._audio_estimate.known:
            return
        common = min(
            self._video_estimate.estimated_end,
            self._audio_estimate.estimated_end,
        )
        if (
            self._presentation_anchor is not None
            and common <= self._presentation_anchor
        ):
            return
        self._presentation_anchor = common
        self._presentation_anchor_at = float(observed_at)

    def observe_progress(
        self,
        writer_generation: int,
        absolute_media_time: Fraction,
        *,
        total_size: Optional[int] = None,
    ) -> bool:
        """Observe processing only; never advance a committed frontier."""
        observed = media_time(absolute_media_time)
        with self._lock:
            if int(writer_generation) != self._writer_generation:
                return False
            self._ffmpeg_progress = self._later(
                self._ffmpeg_progress,
                observed,
            )
            if total_size is not None and int(total_size) >= 0:
                size = int(total_size)
                if not self._pending_ts or (
                    size > self._pending_ts[-1][0]
                    and observed >= self._pending_ts[-1][1]
                ):
                    self._pending_ts.append((size, observed))
            return True

    def observe_ts_write(
        self,
        writer_generation: int,
        written_bytes: int,
    ) -> Optional[TSCheckpoint]:
        """Promote only progress samples whose output bytes are committed."""
        with self._lock:
            if int(writer_generation) != self._writer_generation:
                return None
            committed_bytes = int(written_bytes)
            if committed_bytes < self._written_bytes:
                return None
            self._written_bytes = committed_bytes
            eligible = [
                sample for sample in self._pending_ts
                if sample[0] <= committed_bytes
            ]
            if not eligible:
                return None
            size, observed = eligible[-1]
            self._pending_ts = [
                sample for sample in self._pending_ts
                if sample[0] > size
            ]
            previous = self._ts_checkpoints[-1] if self._ts_checkpoints else None
            if previous is not None and observed <= previous.media_time:
                return None
            checkpoint = TSCheckpoint(
                self._writer_generation,
                size,
                observed,
            )
            self._ts_checkpoints.append(checkpoint)
            self._published = self._later(self._published, observed)
            self._retained_end = self._later(self._retained_end, observed)
            if self._anchor is None:
                self._anchor = self._generation_origin
            if self._retained_start is None:
                threshold = self._retention_reanchor_after_bytes
                if threshold is None or size > threshold:
                    self._retained_start = self._generation_origin if threshold is None else observed
                    self._retention_reanchor_after_bytes = None
            return checkpoint

    def observe_ts_wrap(
        self,
        writer_generation: int,
        written_bytes: int,
    ) -> bool:
        with self._lock:
            if int(writer_generation) != self._writer_generation:
                return False
            threshold = max(self._written_bytes, int(written_bytes))
            self._retained_start = None
            self._retained_end = None
            self._retention_reanchor_after_bytes = threshold
            self._pending_ts = [
                sample for sample in self._pending_ts
                if sample[0] > threshold
            ]
            return True


    def observe_profile(
        self,
        writer_generation: int,
        profile: ContinuityProfile,
    ) -> bool:
        with self._lock:
            if int(writer_generation) != self._writer_generation:
                return False
            self._profile = profile
            return True

    def observe_exact_frontiers(
        self,
        writer_generation: int,
        video: Optional[ExactFrontierEvidence],
        audio: Optional[ExactFrontierEvidence],
    ) -> bool:
        """Store commit-fenced shadow evidence without changing estimates."""
        with self._lock:
            generation = int(writer_generation)
            if generation != self._writer_generation:
                return False
            accepted = False
            for kind, evidence in (("video", video), ("audio", audio)):
                if evidence is None:
                    if kind == "video":
                        accepted = accepted or self._exact_video is not None
                        self._exact_video = None
                    else:
                        accepted = accepted or self._exact_audio is not None
                        self._exact_audio = None
                    continue
                if evidence.generation != generation:
                    return False
                normalized = ExactFrontierEvidence(
                    generation=evidence.generation,
                    end=media_time(evidence.end),
                    packet_number=int(evidence.packet_number),
                    sample_count=max(0, int(evidence.sample_count)),
                    source=str(evidence.source),
                )
                current = self._exact_video if kind == "video" else self._exact_audio
                if current is not None and normalized.end < current.end:
                    continue
                if kind == "video":
                    self._exact_video = normalized
                else:
                    self._exact_audio = normalized
                accepted = True
            return accepted

    def observe_frontier_estimates(
        self,
        writer_generation: int,
        video: FrontierEstimate,
        audio: FrontierEstimate,
        *,
        observed_at: Optional[float] = None,
    ) -> bool:
        """Publish observer confidence without granting recovery authority."""
        committed_at = time.monotonic() if observed_at is None else float(observed_at)
        with self._lock:
            if int(writer_generation) != self._writer_generation:
                return False
            self._video_estimate = video
            self._audio_estimate = audio
            self._video_estimate_at = committed_at
            self._audio_estimate_at = committed_at
            if video.known:
                self._video_commit = self._later(
                    self._video_commit,
                    video.estimated_end,
                )
            if audio.known:
                self._audio_commit = self._later(
                    self._audio_commit,
                    audio.estimated_end,
                )
            self._advance_presentation_anchor_locked(committed_at)
            return True

    def snapshot(self) -> CoverageSnapshot:
        with self._lock:
            return CoverageSnapshot(
                session_generation=self._session_generation,
                writer_generation=self._writer_generation,
                anchor=self._anchor,
                ffmpeg_progress=self._ffmpeg_progress,
                committed=TrackFrontiers(
                    video=self._video_commit,
                    audio=self._audio_commit,
                ),
                published=self._published,
                retained_start=self._retained_start,
                retained_end=self._retained_end,
                written_bytes=self._written_bytes,
                ts_checkpoints=tuple(self._ts_checkpoints),
                profile=self._profile,
                video_estimate=self._video_estimate,
                audio_estimate=self._audio_estimate,
                video_estimate_at=self._video_estimate_at,
                audio_estimate_at=self._audio_estimate_at,
                presentation_anchor=self._presentation_anchor,
                presentation_anchor_at=self._presentation_anchor_at,
                exact_video=self._exact_video,
                exact_audio=self._exact_audio,
            )
