"""Decoder-relevant output fingerprints without codec-payload parsing."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable


VIDEO_KEYS = (
    "codec_name",
    "codec_tag_string",
    "profile",
    "level",
    "width",
    "height",
    "sample_aspect_ratio",
    "pix_fmt",
    "bits_per_raw_sample",
    "color_range",
    "color_space",
    "color_transfer",
    "color_primaries",
    "time_base",
    "avg_frame_rate",
)
AUDIO_KEYS = (
    "codec_name",
    "codec_tag_string",
    "profile",
    "sample_fmt",
    "sample_rate",
    "channels",
    "channel_layout",
    "time_base",
)


def _field_fingerprint(mapping: dict[str, Any], keys: Iterable[str]) -> str:
    canonical = {key: mapping.get(key) for key in keys}
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def video_fingerprint(video: dict[str, Any]) -> str:
    return _field_fingerprint(video, VIDEO_KEYS)


def audio_fingerprint(audio: dict[str, Any]) -> str:
    return _field_fingerprint(audio, AUDIO_KEYS)


def mux_fingerprint(
    *,
    container: str,
    video_hash: str,
    audio_hash: str,
    init_hash: str = "",
) -> str:
    payload = {
        "container": str(container),
        "video": str(video_hash),
        "audio": str(audio_hash),
        "init": str(init_hash),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
