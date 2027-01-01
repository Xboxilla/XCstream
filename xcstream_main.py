#!/usr/bin/env python3
"""
XCstream — Pass-through MPEG-TS continuity
════════════════════════════════════════════════════════════════════════════════
Author:       PowerCC
Architecture: Stream Reliability, Validation & Delivery Engine
Hardware:     Configurable Concurrent Stream Slots (default: T1–T5)
════════════════════════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import argparse
import atexit
from copy import deepcopy
import errno as _errno_mod
import getpass
import hashlib
import html
import ipaddress
import json
import math
import os
import platform as _platform_mod
import queue
import re
import secrets
import hmac
import _thread
import select
import shutil
import signal
import socket
import socketserver
import ssl
import stat as _stat_mod
import subprocess
import sys
import tempfile
import threading
import time

import unicodedata
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from enum import Enum
from fractions import Fraction
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterator, Optional, TypeVar, cast
import urllib.parse
import urllib.request
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

from xcstream.direct import StreamSource, source_from_headers
from xcstream import failover
from xcstream.dispatcharr import DispatchAPI, DispatchRegistry, DispatchLink

from xcstream import __version__
from xcstream.continuity import (
    ContinuityProfile,
    FrontierEstimate,
    OutputClock,
    media_time,
)
from xcstream.hdhomerun import (
    HDHomeRunIdentityError,
    HDHomeRunProjection,
)
from xcstream.mux_telemetry import (
    MuxTelemetryLedger,
    TELEMETRY_FORMAT,
    TELEMETRY_PREFIX,
)
from xcstream.setup import config_display_name, setup_text, setup_validation_message, terminal_setup, setup_path, GuideVerificationError
from xcstream.storage import application_data_dir, prepare_application_data
from xcstream.terminal import TerminalProtection
from wcwidth import wcswidth
from xcstream.media_tools import discover_compatible_pair, verify_pair, MediaCompatibilityError
from xcstream.custom_slate import CustomSlateCache, CustomVideoBuilder
from xcstream.input_sources import has_lineup, has_guide, is_url, checked_url, validate_sources, resolve_input, InputDownloadError, InputValidationError
from xcstream.input_sources import check_input_cancelled, InputCheckCancelled, CheckedInputReader
from xcstream.input_sources import CatalogCheck, ValidatedInput, catalog_advisory

from xcstream.privacy import (
    redact_sensitive_text,
    safe_exception_summary,
)
from xcstream.processes import ManagedProcess
from xcstream.profile_fingerprint import (
    audio_fingerprint,
    mux_fingerprint,
    video_fingerprint,
)
from xcstream.runtime import SessionSettings, XCstreamApp
from xcstream.matched_slate import MatchedSlateCache, SlateProfile, SyntheticSlateBuilder, SLATE_KINDS
from xcstream.stall_continuity import (
    PrivateTSReentryObserver,
    ReentryState,
)
from xcstream.ts_coverage import TSCoverageWorker
from xcstream.ts_handoff import TSContinuityStreamAdapter
from xcstream.publication_timeline import PublicationTimeline
from xcstream import coaxial, frontdoor, login, providers
from xcstream.players import Players, private as _private_request

try:
    import psutil
    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False

try:
    import fcntl as _instance_fcntl
except ImportError:
    _instance_fcntl = None
try:
    import msvcrt as _instance_msvcrt
except ImportError:
    _instance_msvcrt = None

# ══════════════════════════════════════════════════════════════════════════════
#  PLATFORM DETECTION
# ══════════════════════════════════════════════════════════════════════════════

class Platform:
    IS_MACOS = sys.platform == "darwin"
    IS_LINUX = sys.platform.startswith("linux")
    IS_WIN   = sys.platform == "win32"
    ARCH     = _platform_mod.machine().lower()
    IS_ARM   = ARCH in ("arm64", "aarch64")
    IS_APPLE_SILICON = IS_MACOS and IS_ARM

    @classmethod
    def description(cls) -> str:
        os_name = "macOS" if cls.IS_MACOS else ("Linux" if cls.IS_LINUX else sys.platform)
        arch    = f"Apple Silicon ({cls.ARCH})" if cls.IS_APPLE_SILICON else cls.ARCH
        return f"{os_name}/{arch}"

    @classmethod
    def operator_label(
        cls,
        system: Optional[str] = None,
        architecture: Optional[str] = None,
    ) -> str:
        """Return one bounded operator-facing platform label or nothing."""
        raw_system = _platform_mod.system() if system is None else system
        raw_arch = _platform_mod.machine() if architecture is None else architecture
        os_label = {
            "darwin": "macOS",
            "linux": "Linux",
            "windows": "Windows",
        }.get(str(raw_system).strip().lower(), "")
        arch_label = {
            "arm64": "arm64",
            "aarch64": "arm64",
            "x86_64": "x64",
            "amd64": "x64",
        }.get(str(raw_arch).strip().lower(), "")
        return f"{os_label}/{arch_label}" if os_label and arch_label else ""

if Platform.IS_MACOS:
    try:
        import fcntl as _fcntl
        _F_NOCACHE = 48
        def _apply_nocache(fd: int) -> None:
            try: _fcntl.fcntl(fd, _F_NOCACHE, 1)
            except Exception: pass
    except ImportError:
        def _apply_nocache(fd: int) -> None: pass
elif Platform.IS_LINUX:
    try:
        import ctypes as _ctypes
        _libc = _ctypes.CDLL("libc.so.6", use_errno=True)
        _POSIX_FADV_DONTNEED = 4
        def _apply_nocache(fd: int) -> None:
            try: _libc.posix_fadvise(fd, 0, 0, _POSIX_FADV_DONTNEED)
            except Exception: pass
    except Exception:
        def _apply_nocache(fd: int) -> None: pass
else:
    def _apply_nocache(fd: int) -> None: pass

try:
    import ssl as _ssl
    _SSL_ERROR = _ssl.SSLError
except ImportError:
    _ssl = None         
    _SSL_ERROR = None   

# ══════════════════════════════════════════════════════════════════════════════
#  HARDWARE ACCELERATION
# ══════════════════════════════════════════════════════════════════════════════

def _spawn_ffmpeg_process(
    command: list[str],
    *,
    stdout,
    stderr,
    bufsize: int = 0,
    **process_kwargs,
) -> subprocess.Popen:
    """Spawn an owned FFmpeg process with a fail-closed terminal boundary."""
    if "-nostdin" not in command[1:]:
        raise RuntimeError("refusing to spawn interactive FFmpeg without -nostdin")
    if "stdin" in process_kwargs:
        raise RuntimeError("FFmpeg stdin ownership is fixed by XCstream")
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        bufsize=bufsize,
        **process_kwargs,
    )


_MUX_TELEMETRY_CAPABILITY_LOCK = threading.Lock()
_MUX_TELEMETRY_CAPABILITY: dict[tuple[str, int], bool] = {}


def _canonical_video_codec(value: str) -> str:
    """Map only the two beta-qualified video families; unknown stays unknown."""
    codec = str(value or "").strip().lower()
    return {
        "avc": "h264", "avc1": "h264", "h.264": "h264", "h264": "h264",
        "h.265": "hevc", "h265": "hevc", "hevc": "hevc", "hev1": "hevc",
    }.get(codec, codec)


def _encoder_matches_codec(encoder: str, codec: str) -> bool:
    """Explicit software-Slate codec-family match; unsupported names fail closed."""
    selected = str(encoder or "").strip().lower()
    expected = _canonical_video_codec(codec)
    return (
        (selected == "libx264" and expected == "h264")
        or (selected == "libx265" and expected == "hevc")
    )


def _ffmpeg_supports_mux_telemetry(ffmpeg_path: str) -> bool:
    """Verify the fixed pre-mux surface once per executable generation."""
    resolved = os.path.realpath(str(ffmpeg_path))
    try:
        modified = int(os.stat(resolved).st_mtime_ns)
    except OSError:
        modified = 0
    key = (resolved, modified)
    with _MUX_TELEMETRY_CAPABILITY_LOCK:
        cached = _MUX_TELEMETRY_CAPABILITY.get(key)
    if cached is not None:
        return cached
    supported = False
    try:
        result = subprocess.run(
            [resolved, "-hide_banner", "-nostdin", "-h", "full"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5.0,
        )
        output = result.stdout or ""
        supported = result.returncode == 0 and all(
            option in output
            for option in ("-stats_mux_pre", "-stats_mux_pre_fmt")
        )
    except (OSError, subprocess.SubprocessError):
        supported = False
    with _MUX_TELEMETRY_CAPABILITY_LOCK:
        _MUX_TELEMETRY_CAPABILITY[key] = supported
    return supported

class HWAccel:
    AUTO         = "auto"
    VIDEOTOOLBOX = "videotoolbox"   
    NVENC        = "nvenc"          
    QSV          = "qsv"            
    AMF          = "amf"            
    NONE         = "none"           

    # Product policy, not a user option. FFmpeg maps q:v 0..100 to
    # VideoToolbox's 0.0..1.0 quality property on Apple Silicon. Keeping this
    # here makes HEVC quality mode deterministic without exposing encoder
    # internals through Config or terminal setup.
    _VIDEOTOOLBOX_HEVC_QUALITY = 65
    # Human presets are deliberately symmetric around the calibrated
    # HEVC baseline.  Only the quality target varies: the accepted real-time and
    # speed-priority policy remains identical, so a friendlier label cannot
    # silently alter scheduling behavior.
    _VIDEOTOOLBOX_QUALITY_PRESETS = {
        "good": 50,
        "better": _VIDEOTOOLBOX_HEVC_QUALITY,
        "best": 80,
    }
    # FFmpeg's generic codec default is a 12-frame GOP. VideoToolbox consumes
    # ``-g`` as a maximum frame interval, so leaving it unspecified produced
    # the observed ~0.2-second keyframes at 59.94 fps. This deliberately loose
    # ceiling replaces that default without guessing the source frame rate;
    # the time-based force expression remains the two-second cadence owner.
    _VIDEOTOOLBOX_GOP_MAX_FRAMES = 600

    _encoder_cache: dict[str, str] = {}
    _filter_cache: dict[str, str] = {}
    _slate_text_cache: dict[str, bool] = {}

    @classmethod
    def _all_encoders(cls, ffmpeg: str) -> str:
        resolved = os.path.realpath(str(ffmpeg))
        if resolved not in cls._encoder_cache:
            try:
                r = subprocess.run(
                    [resolved, "-hide_banner", "-nostdin", "-encoders"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=5
                )
                cls._encoder_cache[resolved] = r.stdout
            except Exception:
                cls._encoder_cache[resolved] = ""
        return cls._encoder_cache[resolved]

    @classmethod
    def _supports_filter(cls, ffmpeg: str, filter_name: str) -> bool:
        """Return a cached FFmpeg filter capability without affecting media."""
        resolved = os.path.realpath(str(ffmpeg))
        filters = cls._filter_cache.get(resolved)
        if filters is None:
            try:
                result = subprocess.run(
                    [resolved, "-hide_banner", "-nostdin", "-filters"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                filters = result.stdout if result.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                filters = ""
            cls._filter_cache[resolved] = filters
        return re.search(
            rf"^\s*[.A-Z]{{3}}\s+{re.escape(filter_name)}\s",
            filters,
            re.MULTILINE,
        ) is not None

    @classmethod
    def _status_slate_overlays(cls) -> list[str]:
        """Compatibility hook for the fixed product-owned presentation."""
        return _fixed_slate_overlays()

    @classmethod
    def _supports_slate_text(cls, ffmpeg: str) -> bool:
        """Prove the fixed text overlay once per FFmpeg path, fail closed."""
        resolved = os.path.realpath(str(ffmpeg))
        cached = cls._slate_text_cache.get(resolved)
        if cached is not None:
            return cached
        supported = False
        try:
            overlays = cls._status_slate_overlays()
            if cls._supports_filter(resolved, "drawtext"):
                result = subprocess.run(
                    [
                        resolved, "-hide_banner", "-nostdin", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=1",
                        "-frames:v", "1", "-vf", ",".join(overlays),
                        "-f", "null", "-",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                )
                supported = result.returncode == 0
        except Exception:
            # Optional presentation capability is fail-closed by design.
            supported = False
        cls._slate_text_cache[resolved] = supported
        return supported

    @classmethod
    def normalize(cls, requested: str) -> str:
        requested = str(requested).strip().lower()
        if requested not in (cls.AUTO, cls.NONE, cls.VIDEOTOOLBOX, cls.QSV,
                             cls.AMF, cls.NVENC):
            raise ValueError(
                "Hardware acceleration must be Auto, None (software), "
                "VideoToolbox, QSV, AMF or NVENC."
            )
        return requested

    @classmethod
    def detect(cls, ffmpeg: str = "ffmpeg", codec: str = "h264") -> str:
        enc = cls._all_encoders(ffmpeg)
        family = "hevc" if codec.lower() in ("hevc", "h265", "libx265") else "h264"
        if Platform.IS_MACOS and f"{family}_videotoolbox" in enc:
            return cls.VIDEOTOOLBOX
        if Platform.IS_LINUX:
            if f"{family}_nvenc" in enc: return cls.NVENC
            if f"{family}_qsv" in enc: return cls.QSV
        if Platform.IS_WIN:
            if f"{family}_nvenc" in enc: return cls.NVENC
            if f"{family}_amf" in enc: return cls.AMF
            if f"{family}_qsv" in enc: return cls.QSV
        return cls.NONE

    @classmethod
    def resolve(cls, requested: str, ffmpeg: str = "ffmpeg", codec: str = "h264") -> str:
        requested = cls.normalize(requested)
        if requested == cls.AUTO:
            return cls.detect(ffmpeg, codec)
        family = "hevc" if codec.lower() in ("hevc", "h265", "libx265") else "h264"
        enc_map = {
            cls.VIDEOTOOLBOX: f"{family}_videotoolbox",
            cls.NVENC:        f"{family}_nvenc",
            cls.QSV:          f"{family}_qsv",
            cls.AMF:          f"{family}_amf",
        }
        name = enc_map.get(requested)
        if name and name not in cls._all_encoders(ffmpeg):
            return cls.NONE   
        return requested

    @classmethod
    def label(cls, accel: str, codec: str = "h264") -> str:
        accel = cls.normalize(accel)
        return {
            cls.VIDEOTOOLBOX: "VideoToolbox",
            cls.NVENC:        "NVENC",
            cls.QSV:          "QSV",
            cls.AMF:          "AMF",
            cls.NONE:         "libx265 (SW)" if codec.lower() in ("hevc", "h265", "libx265") else "libx264 (SW)",
        }.get(accel, accel)

    @classmethod
    def pre_input_args(cls, accel: str) -> list:
        cls.normalize(accel)
        return []

    @classmethod
    def slate_cmd(
        cls, tp: Optional[TranscodeProfile], accel: str, ffmpeg: str = "ffmpeg",
        output_args: Optional[list] = None, progress_args: Optional[list] = None,
        audio_args: Optional[list] = None,
        *,
        continuity_profile: Optional[ContinuityProfile] = None,
        video_start: Optional[Fraction] = None,
        audio_start: Optional[Fraction] = None,
        duration: Optional[Fraction] = None,
        realtime: bool = True,
        strict_profile: bool = False,
    ) -> list:
        accel = cls.normalize(accel)
        if accel != cls.NONE:
            raise ValueError(f"Slate is software-only in v{VERSION}")
        if tp is not None:
            cls.normalize(tp.accel)
        overlays = cls._status_slate_overlays()

        profile = continuity_profile
        if profile is None:
            raise ValueError(
                "contract-safe Slate unavailable until source profile is known"
            )
        width = profile.width
        height = profile.height
        rate = (
            profile.frame_rate
            if profile is not None and profile.frame_rate is not None else
            Fraction(30, 1)
        )
        rate_text = f"{rate.numerator}/{rate.denominator}"
        audio_rate = profile.sample_rate if profile is not None and profile.sample_rate > 0 else 48000
        audio_layout = (
            profile.channel_layout
            if profile is not None and profile.channel_layout else
            ("mono" if profile is not None and profile.channels == 1 else "stereo")
        )
        pre = cls.pre_input_args(accel)
        base = [
            ffmpeg, "-y", "-nostdin", "-v", "quiet",
            *(["-re"] if realtime else []),
            *pre,
            "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:r={rate_text}",
            "-f", "lavfi", "-i", (
                f"anullsrc=channel_layout={audio_layout}:sample_rate={audio_rate}"
            ),
        ]

        if tp and tp.enabled:
            if tp.accel != cls.NONE:
                raise ValueError(f"Slate is software-only in v{VERSION}")
            enc = tp.enc_args.copy()
            for flag in ("-vf", "-c:a", "-pix_fmt"):
                if flag in enc:
                    idx = enc.index(flag)
                    del enc[idx:idx + 2]
        else:
            codec = _canonical_video_codec(
                profile.video_codec if profile is not None else ""
            )
            if codec not in ("h264", "hevc"):
                raise ValueError(
                    "contract-safe Slate unavailable until source profile is known"
                )
            encoder = "libx265" if codec == "hevc" else "libx264"
            enc = ["-c:v", encoder, "-preset", "ultrafast", "-tune", "zerolatency"]

        selected_encoder = (
            str(enc[enc.index("-c:v") + 1]).lower()
            if "-c:v" in enc and enc.index("-c:v") + 1 < len(enc) else
            ""
        )
        if selected_encoder not in ("libx264", "libx265"):
            raise ValueError(f"Slate is software-only in v{VERSION}")
        if not _encoder_matches_codec(selected_encoder, profile.video_codec):
            raise ValueError(
                "Slate codec does not match the observed continuity profile"
            )

        if strict_profile:
            expected_codec = (profile.video_codec if profile is not None else "").lower()
            selected_codec = ""
            if "-c:v" in enc:
                selected_codec = str(enc[enc.index("-c:v") + 1]).lower()
            codec_matches = _encoder_matches_codec(selected_codec, expected_codec)
            if expected_codec and not codec_matches:
                raise RuntimeError("continuity encoder does not match committed video codec")
            if "-allow_sw" in enc:
                enc[enc.index("-allow_sw") + 1] = "0"
            # The bridge seam begins with decode-order equal to presentation-
            # order. This prevents an encoder reorder delay from placing the
            # first bridge PTS after the exact seam or its first DTS before the
            # original decoder frontier. Candidate live media is separately
            # validated and may retain its normal B-frame structure.
            if "-bf" not in enc:
                enc.extend(["-bf", "0"])

        slate_pix_fmt = (
            profile.pixel_format
            if strict_profile and profile is not None and profile.pixel_format else
            ("yuv420p10le" if accel == cls.NONE else "p010le")
            if (tp and tp.enabled and tp.ten_bit) else
            "yuv420p"
        )
        video_filters = list(overlays) or ["null"]
        if duration is not None:
            video_filters.insert(0, f"trim=duration={float(Fraction(duration)):.9f}")
        if video_start is not None:
            start = Fraction(video_start)
            video_filters.insert(
                0,
                f"setpts=PTS-STARTPTS+({start.numerator}/{start.denominator})/TB",
            )
        audio_filters: list[str] = []
        if duration is not None:
            audio_filters.append(f"atrim=duration={float(Fraction(duration)):.9f}")
        if audio_start is not None:
            start = Fraction(audio_start)
            if (
                strict_profile
                and profile is not None
                and profile.audio_encoder_delay_samples > 0
                and audio_rate > 0
            ):
                start += Fraction(profile.audio_encoder_delay_samples, audio_rate)
            audio_filters.append(
                f"asetpts=PTS-STARTPTS+({start.numerator}/{start.denominator})/TB"
            )
        mux = output_args if output_args is not None else [
            "-f", "mpegts",
            "-muxpreload", "0",
            "-muxdelay", "0",
            "pipe:1",
        ]
        return base + enc + [
            "-vf", ",".join(video_filters),
            *(["-af", ",".join(audio_filters)] if audio_filters else []),
            "-pix_fmt", slate_pix_fmt,
            *(audio_args or ["-c:a", "aac", "-b:a", "128k"]),
            "-video_track_timescale", "90000",
            "-metadata", "comment=xcstream_engine",
            *(progress_args or []),
            *mux,
        ]

    @classmethod
    def build_transcode_enc_args(
        cls, accel: str, codec: str, width: int, height: int, bitrate: str,
        preset: str, ten_bit: bool = False,
        videotoolbox_encoding_control: str = "legacy",
        videotoolbox_quality: str = "better",
    ) -> list:
        accel = cls.normalize(accel)
        if accel == cls.AUTO:
            raise ValueError("Hardware acceleration must be resolved before building encoder arguments.")
        is_hevc   = codec.lower() in ("h265", "hevc")
        # H.264 10-bit has poor living-room/mobile hardware compatibility.
        # Keep this defensive gate here as well as in profile validation so a
        # future caller cannot accidentally construct an unsupported command.
        ten_bit   = bool(ten_bit and is_hevc)
        # Zero keeps that source dimension, independently of the other field.
        use_scale = width > 0 or height > 0
        scale_size = f"{width if width > 0 else 'iw'}:{height if height > 0 else 'ih'}"
        hw_pix_fmt = "p010le" if ten_bit else "yuv420p"
        sw_pix_fmt = "yuv420p10le" if ten_bit else "yuv420p"
        profile_args = ["-profile:v", "main10"] if ten_bit else []

        if accel == cls.VIDEOTOOLBOX:
            vcodec = "hevc_videotoolbox" if is_hevc else "h264_videotoolbox"
            control = str(videotoolbox_encoding_control).strip().lower()
            quality_name = str(videotoolbox_quality).strip().lower()
            if quality_name not in cls._VIDEOTOOLBOX_QUALITY_PRESETS:
                quality_name = "better"
            # ``legacy`` is the backward-compatible migration state: Apple-
            # Silicon HEVC keeps today's q=65 recipe, while every prior bitrate
            # path remains bitrate-controlled until the user explicitly picks
            # Quality Preset.
            use_quality = control == "quality" or (
                control == "legacy" and is_hevc and Platform.IS_APPLE_SILICON
            )
            if use_quality:
                enc = [
                    "-c:v", vcodec,
                    "-q:v", str(cls._VIDEOTOOLBOX_QUALITY_PRESETS[quality_name]),
                    "-allow_sw", "1",
                    "-realtime", "1",
                    "-prio_speed", "0",
                ]
            else:
                enc = [
                    "-c:v", vcodec,
                    "-b:v", bitrate,
                    "-allow_sw", "1",
                    "-realtime", "1",
                ]
            if is_hevc: enc += ["-tag:v", "hvc1"]
            scale_args = ["-vf", f"scale={scale_size}"] if use_scale else []
            return enc + profile_args + scale_args + ["-pix_fmt", hw_pix_fmt]

        elif accel == cls.QSV:
            vcodec = "hevc_qsv" if is_hevc else "h264_qsv"
            enc = ["-c:v", vcodec, "-b:v", bitrate]
            if is_hevc: enc += ["-tag:v", "hvc1"]
            scale_args = ["-vf", f"scale={scale_size}"] if use_scale else []
            return enc + profile_args + scale_args + ["-pix_fmt", hw_pix_fmt]

        elif accel == cls.NVENC:
            vcodec = "hevc_nvenc" if is_hevc else "h264_nvenc"
            enc = ["-c:v", vcodec, "-b:v", bitrate, "-rc", "cbr"]
            if is_hevc: enc += ["-tag:v", "hvc1"]
            scale_args = ["-vf", f"scale={scale_size}"] if use_scale else []
            return enc + profile_args + scale_args + ["-pix_fmt", hw_pix_fmt]

        elif accel == cls.AMF:
            vcodec = "hevc_amf" if is_hevc else "h264_amf"
            enc = ["-c:v", vcodec, "-quality", "speed", "-b:v", bitrate]
            if is_hevc: enc += ["-tag:v", "hvc1"]
            scale_args = ["-vf", f"scale={scale_size}"] if use_scale else []
            return enc + profile_args + scale_args + ["-pix_fmt", hw_pix_fmt]

        else:
            vcodec = "libx265" if is_hevc else "libx264"
            enc = ["-c:v", vcodec, "-b:v", bitrate, "-preset", preset, "-tune", "zerolatency"]
            scale_args = ["-vf", f"scale={scale_size}"] if use_scale else []
            return enc + profile_args + scale_args + ["-pix_fmt", sw_pix_fmt]

# ══════════════════════════════════════════════════════════════════════════════
#  CONFIGURATION SYSTEM
# ══════════════════════════════════════════════════════════════════════════════

VERSION     = __version__
HEALTH_LABEL_WIDTH = 8
LINEUP_COUNT_WIDTH = 4
_HOME       = Path.home()
_SCRIPT_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
)
if getattr(sys, 'frozen', False):
    from xcstream.update_bootstrap import installation_directory
    _INSTALL_DIR = installation_directory(sys.executable)
else:
    _INSTALL_DIR = _SCRIPT_DIR


def _dflt_buffer() -> str:
    if sys.platform != "darwin" and not Path("/private/tmp").is_dir():   # that is where a Mac has it
        return str(Path(tempfile.gettempdir()) / "xcstream_buffers")
    return "/private/tmp/xcstream_buffers"

def _dflt_log() -> str:
    return str(_INSTALL_DIR / "XCstream.log")

_DEFAULT_CONFIG_PATH = _INSTALL_DIR / "XCstream.json"

_CONFIG_STATE_LOCK = threading.RLock()
_ACTIVE_CONFIG_PATH = _DEFAULT_CONFIG_PATH
_PROCESS_MEDIA_TOOLS: Optional[tuple[str, str]] = None
_AUTOMATIC_MEDIA_TOOLS: Optional[tuple[str, str]] = None
_CONFIG_ENV_OVERRIDES: set[str] = set()
_PROXY_HTTPD: Optional[ThreadingHTTPServer] = None
_WEB_HTTPD: Optional[ThreadingHTTPServer] = None
_UPDATE_SERVICE = None
_PROVIDERS: Optional[providers.Providers] = None  # the others, when there are any
_PLAYERS: Optional[Players] = None  # Xtream, movies, catch-up and shared live
_INSTANCE_LOCK_HANDLE = None
_INSTANCE_LOCK_FAILURE = ""
_EXIT_LOCK = threading.Lock()
_EXITING = False
_PENDING_SIGNAL_EXIT = 0
APP = XCstreamApp()

def _instance_lock_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    base = Path(runtime_dir).expanduser() if runtime_dir else (_HOME / ".config/xcstream")
    return base / ".instance.lock"

def _acquire_instance_lock(path: Optional[Path] = None) -> bool:
    """Prevent one XCstream process from adopting another one's shared media."""
    global _INSTANCE_LOCK_HANDLE, _INSTANCE_LOCK_FAILURE
    _INSTANCE_LOCK_FAILURE = ""
    lock_path = path or _instance_lock_path()
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        _INSTANCE_LOCK_FAILURE = (
            f"lock directory unavailable ({type(exc).__name__}, errno={exc.errno})"
        )
        return False
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = -1
    try:
        fd = os.open(lock_path, flags, 0o600)
        file_stat = os.fstat(fd)
        if not _stat_mod.S_ISREG(file_stat.st_mode):
            raise OSError("instance lock is not a regular file")
        if hasattr(os, "getuid") and file_stat.st_uid != os.getuid():
            raise OSError("instance lock is not owned by the current user")
        handle = os.fdopen(fd, "r+", encoding="utf-8")
        fd = -1  # ownership transferred to the file object
    except (OSError, ValueError) as exc:
        if fd >= 0:
            try: os.close(fd)
            except OSError: pass
        _INSTANCE_LOCK_FAILURE = (
            f"lock file unavailable ({type(exc).__name__}, "
            f"errno={getattr(exc, 'errno', None)})"
        )
        return False
    try:
        if _instance_fcntl is not None:
            _instance_fcntl.flock(
                handle.fileno(),
                _instance_fcntl.LOCK_EX | _instance_fcntl.LOCK_NB,
            )
        elif _instance_msvcrt is not None:
            handle.seek(0)
            if handle.read(1) == "":
                handle.write("\0")
                handle.flush()
            handle.seek(0)
            _instance_msvcrt.locking(
                handle.fileno(),
                _instance_msvcrt.LK_NBLCK,
                1,
            )
        else:
            _INSTANCE_LOCK_FAILURE = "platform file locking is unavailable"
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        _INSTANCE_LOCK_HANDLE = handle
        return True
    except (OSError, IOError) as exc:
        handle.close()
        contention_errnos = {
            getattr(_errno_mod, "EACCES", 13),
            getattr(_errno_mod, "EAGAIN", 11),
            getattr(_errno_mod, "EWOULDBLOCK", 11),
        }
        _INSTANCE_LOCK_FAILURE = (
            "already locked by another XCstream process"
            if getattr(exc, "errno", None) in contention_errnos else
            f"lock acquisition failed ({type(exc).__name__}, errno={getattr(exc, 'errno', None)})"
        )
        return False

def _release_instance_lock() -> None:
    global _INSTANCE_LOCK_HANDLE
    handle = _INSTANCE_LOCK_HANDLE
    _INSTANCE_LOCK_HANDLE = None
    if handle is None:
        return
    try:
        if _instance_fcntl is not None:
            _instance_fcntl.flock(handle.fileno(), _instance_fcntl.LOCK_UN)
        elif _instance_msvcrt is not None:
            handle.seek(0)
            _instance_msvcrt.locking(
                handle.fileno(),
                _instance_msvcrt.LK_UNLCK,
                1,
            )
    except (OSError, IOError):
        pass
    try: handle.close()
    except (OSError, ValueError): pass

def _select_config_path(config_path: Optional[str] = None) -> Path:
    """Choose the explicit target or XCstream's one local default config."""
    if config_path:
        return Path(config_path).expanduser().resolve()
    return _DEFAULT_CONFIG_PATH

def _config_file_signature(path: Path) -> str:
    try:
        stat = path.stat()
        return f"{getattr(stat, 'st_ino', 0)}:{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        return ""

_ConfigValueT = TypeVar("_ConfigValueT")


def _coerce_config_value(
    key: str,
    raw_value: object,
    default_value: _ConfigValueT,
) -> tuple[_ConfigValueT, Optional[str]]:
    """Coerce a JSON config value to match the type of its dataclass default.

    Returns (value_to_use, warning_or_None). Unlike the env-var override path
    (which has explicit per-field converters), raw JSON values were being
    setattr'd directly with zero validation. The dangerous case is bool:
    Python's bool("false") is True, so a JSON config with the string
    "transcode_enabled": "false" would silently enable transcoding -- the
    exact opposite of what was written, with no error at all. Every mismatch
    that can't be safely coerced falls back to the existing default rather
    than propagating a wrong-typed value deep into the system.
    """
    expected_type = type(default_value)
    key = config_display_name(key)

    # bool is a subclass of int in Python, so True/False must never take the
    # int fast-path below -- route it through the explicit bool handling.
    type_matches = isinstance(raw_value, expected_type) and not (
        expected_type is int and isinstance(raw_value, bool)
    ) and not (
        expected_type is float
        and isinstance(raw_value, float)
        and not math.isfinite(raw_value)
    )
    if type_matches:
        return cast(_ConfigValueT, raw_value), None

    if expected_type is bool:
        if isinstance(raw_value, str):
            low = raw_value.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return cast(_ConfigValueT, True), None
            if low in ("false", "0", "no", "off"):
                return cast(_ConfigValueT, False), None
        elif (
            isinstance(raw_value, (int, float))
            and not isinstance(raw_value, bool)
            and math.isfinite(float(raw_value))
            and float(raw_value) in (0.0, 1.0)
        ):
            return cast(_ConfigValueT, bool(raw_value)), None
        return default_value, (
            f"'{key}' expects a boolean, got {raw_value!r} — keeping default {default_value!r}"
        )

    if (
        expected_type is int
        and isinstance(raw_value, float)
        and (not math.isfinite(raw_value) or not raw_value.is_integer())
    ):
        return default_value, (
            f"'{key}' expects a whole number, got {raw_value!r} "
            f"— keeping default {default_value!r}"
        )
    if (
        expected_type is float
        and isinstance(raw_value, (int, float))
        and not isinstance(raw_value, bool)
        and not math.isfinite(float(raw_value))
    ):
        return default_value, (
            f"'{key}' expects a finite number, got {raw_value!r} "
            f"— keeping default {default_value!r}"
        )

    try:
        return cast(_ConfigValueT, expected_type(raw_value)), None
    except (ValueError, TypeError):
        return default_value, (
            f"'{key}' expects {expected_type.__name__}, got {raw_value!r} "
            f"({type(raw_value).__name__}) — keeping default {default_value!r}"
        )

_RETIRED_OUTPUT_KEYS = frozenset({
    "output_format", "enable_hls_companion", "auto_dash_4k",
    "segment_duration", "segment_list_size", "segment_extra_window",
    "segment_lease_timeout_secs",
})

_RETIRED_CONFIG_KEYS = _RETIRED_OUTPUT_KEYS | frozenset({
    "primary_connections",
    "kms_direct_enabled",  # Read through migration; write only the canonical name.
    "xcstream_m3u_path", "xcstream_xml_path", "ram_disk",
    "http_debug", "debug_ffmpeg_commands", "redact_sensitive_log_values",
    "validator_detail_logging", "analyzer_logging", "validator_commit_deadline_secs",
    "audio_codec", "audio_bitrate",
    "hw_accel", "transcode_enabled", "transcode_width", "transcode_height",
    "transcode_bitrate", "transcode_codec", "transcode_preset",
    "transcode_ten_bit", "videotoolbox_encoding_control",
    "videotoolbox_quality",
    "outage_display", "show_options_access_url",
    "recording_repair_enabled", "recording_repair_path",
    "recording_repair_preserve_original", "epg_log_boundary_grace_secs",
    "map_retry_delay", "codec_retry_delay", "validator_bitrate_floor_ratio",
    "log_history_size", "protected_slate_handoff", "streaming_priority",
    "validator_sample_seconds", "validator_black_frame_analysis",
    "vod_enabled", "series_enabled", "xtream_output_enabled", "client_username", "client_password", "provider_connection_limit", "provider_shared_live",
})

_LEGACY_TRANSCODE_CONFIG_KEYS = frozenset({
    "hw_accel", "transcode_enabled", "transcode_width", "transcode_height",
    "transcode_bitrate", "transcode_codec", "transcode_preset",
    "transcode_ten_bit", "videotoolbox_encoding_control",
    "videotoolbox_quality",
})
_LEGACY_TRANSCODE_ENV_KEYS = frozenset({
    "XC_HW_ACCEL", "XC_TRANSCODE", "XC_TRANSCODE_WIDTH",
    "XC_TRANSCODE_HEIGHT", "XC_TRANSCODE_BITRATE", "XC_TRANSCODE_CODEC",
    "XC_TRANSCODE_PRESET", "XC_TRANSCODE_10BIT",
    "XC_VIDEOTOOLBOX_ENCODING_CONTROL", "XC_VIDEOTOOLBOX_QUALITY",
})
_LEGACY_TRANSCODE_SETTINGS_SEEN = False

def _migrate_config_payload(data: dict) -> dict:
    """Retire removed controls, retaining explicit choices unrelated to them."""
    global _LEGACY_TRANSCODE_SETTINGS_SEEN
    result = dict(data)
    if "direct_enabled" not in result and "kms_direct_enabled" in result:
        result["direct_enabled"] = result["kms_direct_enabled"]
    if _LEGACY_TRANSCODE_CONFIG_KEYS & set(result):
        _LEGACY_TRANSCODE_SETTINGS_SEEN = True
    if "verbose_diagnostics" not in result and "validator_detail_logging" in result:
        result["verbose_diagnostics"] = _coerce_config_value(
            "verbose_diagnostics", result["validator_detail_logging"], False,
        )[0]
    return {key: value for key, value in result.items() if key not in _RETIRED_CONFIG_KEYS}

@dataclass
class Config:
    server_host:   str = "0.0.0.0"
    m3u_host:      str = ""
    proxy_port:    int = 5004
    dashboard_port: int = 5005
    available_tuners: int = 5
    tuner_limit: bool = True  # OFF is reserved, not operational until managed overflow is qualified.
    direct_enabled: bool = False
    failover_method: str = ""
    native_backups: list = field(default_factory=list, repr=False)
    provider_name: str = ""  # of this one, shown when there are others
    providers: list = field(default_factory=list)  # the others, see xcstream/providers.py
    player_password: str = field(default="", repr=False)  # see xcstream/login.py
    player_user: str = ""  # chosen in place of the automatic user name, see xcstream/frontdoor.py
    own_ports: bool = False  # of one of the others: open ports besides those of the first
    dispatcharr_url: str = ""
    dispatcharr_token: str = field(default="", repr=False)
    m3u_path: str = ""
    live_source: str = "auto"
    epg_source: str = "auto"
    standard_m3u_enabled: bool = True
    coaxial: str = ""  # its address. The xtream_ fields then hold what it said last, see xcstream/coaxial.py
    coaxial_provider: str = ""
    coaxial_tuners: int = 0  # 0: it has no number, so available_tuners counts
    xtream_server: str = ""
    xtream_username: str = ""
    xtream_password: str = field(default="", repr=False)
    xtream_epg_enabled: bool = False
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    custom_slate_video: str = ""
    xmltv_path: str = ""
    buffer_dir:       str  = ""
    use_ramdisk:      bool = False
    max_buffer_bytes: int  = 512 * 1024 * 1024
    output_format:    str   = "ts"       # intrinsic internal transport identity
    hdhomerun_enabled: bool = False
    process_terminate_timeout_secs: float = 3.0
    hw_accel: str = "none"
    log_file:      str = ""  # blank directory override; runtime path is never saved
    log_max_bytes: int = 10 * 1024 * 1024
    verbose_diagnostics: bool = False
    hud_recent_events_rows: int = 11
    web_recent_events_rows: int = 21
    recent_events_consolidation: bool = True
    event_consolidation_minutes: int = 1
    upstream_user_agent: str = ""
    check_interval:       float = 2.0
    hud_refresh_secs:     float = 1.0
    web_refresh_secs:     float = 1.0
    drop_retry_delay:     int   = 3
    cornered_reprobe:     float = 60.0
    epg_parse_deadline:   float = 300.0
    stream_map_timeout:   float = 15.0
    ffprobe_min_bytes:    int   = 500_000
    min_serve_bytes:      int   = 131_072
    buffer_gate_timeout:  float = 90.0
    stall_detect_ticks:   int   = 25
    stall_active_restart: int   = 45
    codec_max_strikes:    int   = 3
    epg_poll_interval:    int   = 120
    epg_stop_title_grace_secs: float = 15.0  # STREAM STOPPED title presentation only
    file_settle_secs:     float = 3.0
    file_settle_poll:     float = 0.5
    file_settle_max_wait: float = 180.0
    validator_enabled:               bool  = True
    validator_settle_secs:           float = 4.0
    validator_min_growth_bytes:      int   = 32 * 1024
    validator_dead_air_ticks:        int   = 2
    validator_probe_interval:        float = 30.0
    validator_probe_timeout:         float = 8.0
    validator_max_concurrent_probes: int   = 1
    validator_progress_period:      float = 1.0
    validator_progress_stale_secs:  float = 3.5
    janitor_interval_secs: float = 21600.0   # 6 hours
    transcode_enabled: bool = False
    transcode_width:   int  = 1280
    transcode_height:  int  = 720
    transcode_bitrate: str  = "4M"
    transcode_codec:   str  = "h264"
    transcode_preset:  str  = "fast"
    transcode_ten_bit: bool = False
    # ``legacy`` preserves pre-control behavior for old JSON files: Apple-
    # Silicon HEVC uses Better/q=65 and H.264 remains bitrate-controlled.
    videotoolbox_encoding_control: str = "legacy"
    videotoolbox_quality: str = "better"

    @property
    def runtime_buffer_dir(self) -> str:
        return self.buffer_dir or _dflt_buffer()

    @property
    def runtime_log_file(self) -> str:
        return self.log_file or _dflt_log()

    @property
    def runtime_media_tools(self) -> tuple[str, str]:
        if _PROCESS_MEDIA_TOOLS:
            return _PROCESS_MEDIA_TOOLS
        if self.ffmpeg_path or self.ffprobe_path:
            return (self.ffmpeg_path, self.ffprobe_path)
        if _AUTOMATIC_MEDIA_TOOLS:
            return _AUTOMATIC_MEDIA_TOOLS
        return _bundled_media_tool_pair()

    @property
    def runtime_ffmpeg_path(self) -> str:
        return self.runtime_media_tools[0]

    @property
    def runtime_ffprobe_path(self) -> str:
        return self.runtime_media_tools[1]

    @property
    def runtime_user_agent(self) -> str:
        return self.upstream_user_agent

    @classmethod
    def load(cls, config_path: Optional[str] = None, *, strict: bool = False, environment: bool = True) -> "Config":
        cfg = cls()
        canonical_direct = False
        p = Path(config_path) if config_path else _DEFAULT_CONFIG_PATH
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("configuration must be a JSON object")
                canonical_direct = "direct_enabled" in data
                data = _migrate_config_payload(data)
                data.setdefault("standard_m3u_enabled", bool(data.get("m3u_path") or data.get("iptvboss_m3u_path") or not data.get("direct_enabled")))
                for k, v in data.items():
                    if k in _RETIRED_OUTPUT_KEYS:
                        continue
                    if k == "iptvboss_m3u_path": k = "m3u_path"
                    if k == "iptvboss_xml_path": k = "xmltv_path"
                    if hasattr(cfg, k):
                        if k in ('native_backups', 'dispatcharr_token', 'dispatcharr_url', 'failover_method') and type(v) is not type(getattr(cfg,k)):
                            raise ValueError('Invalid failover configuration.')
                        if k == 'providers': providers.check(v)
                        coerced, warning = _coerce_config_value(k, v, getattr(cfg, k))
                        if warning:
                            if k == 'tuner_limit':
                                warning = 'Tuner Limit requires a boolean; enforcement remains ON.'
                            elif strict:
                                raise ValueError(warning)
                            print(f"[WARN] Config {p}: {warning}", file=sys.stderr)
                        setattr(cfg, k, coerced)
            except Exception as exc:
                if strict:
                    if str(exc) == providers.INVALID: raise ValueError(providers.INVALID) from None
                    raise ValueError("XCstream.json cannot be read or contains invalid settings") from None
                print(f"[WARN] Config {p}: invalid configuration ({type(exc).__name__})", file=sys.stderr)

        _env_map = {
            "XC_KMS_DIRECT_ENABLED": ("direct_enabled", lambda v: v.lower() in ("1", "true", "yes", "on")),
            "XC_SERVER_HOST":       ("server_host",       str),
            "XC_M3U_HOST":          ("m3u_host",          str),
            "XC_PLAYER_PASSWORD":   ("player_password",   str),
            "XC_PROXY_PORT":        ("proxy_port",        int),
            "XC_DASHBOARD_PORT":    ("dashboard_port",    int),
            "XC_AVAILABLE_TUNERS":  ("available_tuners",  int),
            "XC_XTREAM_SERVER": ("xtream_server", str),
            "XC_COAXIAL": ("coaxial", str),
            "XC_LIVE_SOURCE": ("live_source", str),
            "XC_XTREAM_USERNAME": ("xtream_username", str),
            "XC_XTREAM_PASSWORD": ("xtream_password", str),
            "XC_XTREAM_EPG_ENABLED": ("xtream_epg_enabled", lambda v: v.lower() in ("1", "true", "yes", "on")),
            "XC_M3U_PATH":          ("m3u_path",          str),
            "XC_DIRECT_ENABLED": ("direct_enabled", lambda v: v.lower() in ("1", "true", "yes", "on")),
            "XC_FFMPEG_PATH":       ("ffmpeg_path", str),
            "XC_FFPROBE_PATH":      ("ffprobe_path", str),
            "XC_XML_PATH":          ("xmltv_path",        str),
            "XC_BUFFER_DIR":        ("buffer_dir",        str),
            "XC_USE_RAMDISK":       ("use_ramdisk",       lambda v: v.lower() in ("1","true","yes","on")),
            "XC_MAX_BUFFER_MB":     ("max_buffer_bytes",  lambda v: int(v) * 1024 * 1024),
            "XC_HDHOMERUN":         ("hdhomerun_enabled", lambda v: v.lower() in ("1","true","yes","on")),
            "XC_PROCESS_TERMINATE_TIMEOUT": ("process_terminate_timeout_secs", float),
            "XC_LOG_FILE":          ("log_file",          str),
            "XC_LOG_MAX_BYTES":     ("log_max_bytes",     int),
            "XC_VERBOSE_DIAGNOSTICS": ("verbose_diagnostics", lambda v: v.lower() in ("1","true","yes","on")),
            "XC_WEB_REFRESH_SECS": ("web_refresh_secs", float),
            "XC_USER_AGENT":        ("upstream_user_agent", str),
            "XC_EPG_PARSE_DEADLINE": ("epg_parse_deadline", float),
            "XC_SETTLE_SECS":       ("file_settle_secs",     float),
            "XC_SETTLE_POLL":       ("file_settle_poll",     float),
            "XC_SETTLE_WAIT":       ("file_settle_max_wait", float),
            "XC_VALIDATOR":         ("validator_enabled", lambda v: v.lower() in ("1","true","yes","on")),
            "XC_VALIDATOR_SETTLE":  ("validator_settle_secs", float),
            "XC_VALIDATOR_MIN_GROWTH": ("validator_min_growth_bytes", int),
            "XC_VALIDATOR_DEAD_TICKS": ("validator_dead_air_ticks", int),
            "XC_VALIDATOR_PROBE_INTERVAL": ("validator_probe_interval", float),
            "XC_VALIDATOR_PROBE_TIMEOUT":  ("validator_probe_timeout", float),
            "XC_VALIDATOR_PROBE_SLOTS":    ("validator_max_concurrent_probes", int),
            "XC_VALIDATOR_PROGRESS_PERIOD": ("validator_progress_period", float),
            "XC_VALIDATOR_PROGRESS_STALE":  ("validator_progress_stale_secs", float),
            "XC_JANITOR_INTERVAL":     ("janitor_interval_secs",     float),
        }
        for key in ('epg_source', 'standard_m3u_enabled', 'hdhomerun_enabled', 'upstream_user_agent', 'xmltv_path', 'epg_poll_interval'):
            default = getattr(cfg,key)
            convert = (lambda v:v.lower() in ('1','true','yes','on')) if isinstance(default,bool) else int if isinstance(default,int) else str
            _env_map['XC_'+key.upper()] = (key,convert)
        global _LEGACY_TRANSCODE_SETTINGS_SEEN
        if any(key in os.environ for key in _LEGACY_TRANSCODE_ENV_KEYS):
            _LEGACY_TRANSCODE_SETTINGS_SEEN = True
        _CONFIG_ENV_OVERRIDES.clear()
        for env_key, (attr, conv) in _env_map.items():
            if env_key == "XC_KMS_DIRECT_ENABLED" and (canonical_direct or "XC_DIRECT_ENABLED" in os.environ):
                continue
            val = os.environ.get(env_key) if environment else None
            if val is not None:
                try:
                    if strict and isinstance(getattr(cfg, attr), bool) and val.strip().lower() not in (
                        '1', 'true', 'yes', 'on', '0', 'false', 'no', 'off',
                    ):
                        raise ValueError('expected a boolean')
                    setattr(cfg, attr, conv(val))
                    _CONFIG_ENV_OVERRIDES.add(attr)
                except Exception as exc:
                    if strict:
                        raise ValueError(f"{env_key} contains an invalid value") from None
                    print(f"[WARN] {env_key}: invalid value ({type(exc).__name__})", file=sys.stderr)

        if "coaxial" in _CONFIG_ENV_OVERRIDES:
            cfg.live_source = "xtream"
        elif _CONFIG_ENV_OVERRIDES & {"xtream_server", "xtream_username", "xtream_password"}:
            cfg.coaxial = ""  # another login is given, so that is the source
        if environment and cfg.coaxial and os.environ.get("XC_COAXIAL_PASSWORD"):
            cfg.xtream_password = os.environ["XC_COAXIAL_PASSWORD"]

        if environment and (('XC_FFMPEG_PATH' in os.environ) != ('XC_FFPROBE_PATH' in os.environ)):
            raise ValueError('XC_FFMPEG_PATH and XC_FFPROBE_PATH must be supplied together')
        if bool(cfg.ffmpeg_path) != bool(cfg.ffprobe_path):
            raise ValueError('ffmpeg_path and ffprobe_path must be supplied together')

        return _normalize_config(cfg)

    def write_to(self, path: Path, *, preserve_unknown: bool = False) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, object] = {}
        if preserve_unknown and path.is_file():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    payload.update(existing)
            except (OSError, ValueError, TypeError):
                # Validation already fenced the active config signature. A
                # malformed prior document must not override the typed model.
                pass
        payload.update(asdict(self))
        for key in _RETIRED_CONFIG_KEYS:
            payload.pop(key, None)
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        backup_tmp_path: Optional[Path] = None
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, default=str)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            if path.exists():
                backup = path.with_name(f"{path.name}.bak")
                try:
                    backup_fd, backup_tmp_name = tempfile.mkstemp(
                        dir=path.parent,
                        prefix=f".{path.name}.bak.",
                        suffix=".tmp",
                    )
                    backup_tmp_path = Path(backup_tmp_name)
                    with path.open("rb") as source, os.fdopen(backup_fd, "wb") as target:
                        shutil.copyfileobj(source, target)
                        target.flush()
                        os.fsync(target.fileno())
                    os.chmod(backup_tmp_path, 0o600)
                    # Atomic replacement retires a hostile .bak symlink rather
                    # than following it to an unrelated destination.
                    os.replace(backup_tmp_path, backup)
                    backup_tmp_path = None
                except OSError:
                    if backup_tmp_path is not None:
                        try: backup_tmp_path.unlink(missing_ok=True)
                        except OSError: pass
                        backup_tmp_path = None
            os.replace(tmp_path, path)
            if hasattr(os, "O_DIRECTORY"):
                directory_fd = None
                try:
                    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    os.fsync(directory_fd)
                except OSError:
                    pass
                finally:
                    if directory_fd is not None:
                        try: os.close(directory_fd)
                        except OSError: pass
        except (Exception, KeyboardInterrupt):
            try: os.close(fd)
            except OSError: pass
            try: tmp_path.unlink(missing_ok=True)
            except OSError: pass
            if backup_tmp_path is not None:
                try: backup_tmp_path.unlink(missing_ok=True)
                except OSError: pass
            raise

_HOST_TOKEN_RE = re.compile(
    r"(?=.{1,253}\Z)(?:"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r")\Z"
)

def _valid_host_token(value: str) -> bool:
    """Accept IPv4, IPv6 and hostname tokens that are safe in XCstream's URLs."""
    token = str(value).strip()
    if ":" in token:
        try: return ipaddress.ip_address(token.removeprefix("[").removesuffix("]")).version == 6
        except ValueError: return False
    if not token or any(part in token for part in ("://", "/", "\\", "<", ">", "@")):
        return False
    try:
        ipaddress.IPv4Address(token)
        return True
    except ValueError:
        # A dotted numeric token that is not valid IPv4 must not fall through
        # and masquerade as a DNS hostname (for example 999.999.999.999).
        if re.fullmatch(r"[0-9.]+", token):
            return False
        return bool(_HOST_TOKEN_RE.fullmatch(token))

def _valid_advertised_host(value: str) -> bool:
    """Accept a usable IPv4, IPv6, or hostname without URL components."""
    token = str(value).strip()
    if token.startswith("[") and token.endswith("]"):
        token = token[1:-1].strip()
    if not token or any(part in token for part in ("://", "/", "\\", "<", ">", "@")):
        return False
    try:
        return not ipaddress.ip_address(token.split("%", 1)[0]).is_unspecified
    except ValueError:
        return _valid_host_token(token)

def _public_advertised_host(value: str) -> bool:
    """Conservatively identify an intentionally Internet-facing host token."""
    token = str(value).strip().strip("[]").rstrip(".").lower()
    if not token:
        return False
    try:
        return ipaddress.ip_address(token.split("%", 1)[0]).is_global
    except ValueError:
        if "." not in token:
            return False
        private_suffixes = (
            ".local", ".lan", ".home", ".home.arpa", ".internal",
            ".localhost", ".localdomain", ".test", ".example", ".invalid",
        )
        return not token.endswith(private_suffixes)

def _url_host_token(value: str) -> str:
    """Format one validated host for use in an HTTP authority component."""
    token = str(value).strip().strip("[]")
    try:
        parsed = ipaddress.ip_address(token.split("%", 1)[0])
    except ValueError:
        return token
    return f"[{token}]" if parsed.version == 6 else token

def _canonical_path_value(value: str) -> str:
    """Resolve user-facing paths now so a later working directory cannot move them."""
    text = str(value).strip()
    if not text:
        return text
    return str(Path(text).expanduser().resolve(strict=False))

def _bundled_media_tool_pair() -> tuple[str, str]:
    """Return XCstream's installation-owned media tools; never consult PATH."""
    suffix = ".exe" if Platform.IS_WIN else ""
    return (
        str(_SCRIPT_DIR / "bin" / f"ffmpeg{suffix}"),
        str(_SCRIPT_DIR / "bin" / f"ffprobe{suffix}"),
    )


def _validate_media_tools(candidate: Config) -> tuple[list[str], dict[str, str]]:
    errors: list[str] = []
    versions: dict[str, str] = {}
    for name, command in zip(("ffmpeg", "ffprobe"), candidate.runtime_media_tools):
        path = Path(command).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            errors.append(
                f"Bundled {name} is not a regular executable file: {command}"
            )
            continue
        version = _get_cmd_version(command, name)
        if version in ("NOT FOUND", "ERROR"):
            errors.append(f"{name} executable could not launch as {name}: {command}")
        else:
            versions[name] = version
    if (len(versions) == 2 and "OK" not in versions.values()
            and versions["ffmpeg"] != versions["ffprobe"]):
        errors.append("FFmpeg and ffprobe must come from the same release "
                      f"({versions['ffmpeg']} != {versions['ffprobe']}).")
    return errors, versions


def _resolve_process_media_tools(ffmpeg_path: Optional[str], ffprobe_path: Optional[str]) -> Optional[tuple[str, str]]:
    """Validate process-only input tools before startup; never persist them."""
    if ffmpeg_path is None and ffprobe_path is None:
        return None
    if not ffmpeg_path or not ffprobe_path:
        raise ValueError("--ffmpeg-path and --ffprobe-path must be supplied together")
    pair = tuple(str(setup_path(value)) for value in (ffmpeg_path, ffprobe_path))
    versions = []
    for name, command in zip(("ffmpeg", "ffprobe"), pair):
        if not Path(command).is_file() or not os.access(command, os.X_OK):
            raise MediaCompatibilityError(pair, f"{name}: executable not found or permission denied")
        version = _get_cmd_version(command, name)
        if version in ("NOT FOUND", "ERROR", "OK"):
            verify_pair(pair)  # Preserve the actual execution/architecture/timeout cause.
            raise MediaCompatibilityError(pair, f"Tool must identify as {name} with a release version")
        versions.append(version)
    if versions[0] != versions[1]:
        raise MediaCompatibilityError(pair, "FFmpeg and ffprobe must come from the same release")
    return pair

def _config_file_is_valid(path: Path) -> bool:
    """Return True only for a readable object containing a known option."""
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict) or not data:
        return False
    known = {f.name for f in fields(Config)}
    known.update(("iptvboss_m3u_path", "iptvboss_xml_path"))
    return any(key in known for key in data)

def _normalize_config(
    cfg: Config,
    warning_sink=None,
) -> Config:
    """Apply one validation policy to disk and environment inputs."""
    def warn(message: str) -> None:
        for item in fields(Config):
            message = re.sub(r"\b" + re.escape(item.name) + r"\b",
                             config_display_name(item.name), message)
        if warning_sink is not None:
            warning_sink(message)
        else:
            print(f"[WARN] {message}", file=sys.stderr)

    defaults = Config()
    for config_field in fields(Config):
        default_value = getattr(defaults, config_field.name)
        if isinstance(default_value, bool) or not isinstance(
            default_value,
            (int, float),
        ):
            continue
        try:
            finite = math.isfinite(float(getattr(cfg, config_field.name)))
        except (TypeError, ValueError, OverflowError):
            finite = False
        if not finite:
            warn(
                f"{config_field.name} must be finite; using "
                f"{default_value!r}"
            )
            setattr(cfg, config_field.name, default_value)

    cfg.server_host = str(cfg.server_host).strip().strip("[]") or "0.0.0.0"
    cfg.m3u_host = str(cfg.m3u_host).strip()
    if cfg.m3u_host.startswith("[") and cfg.m3u_host.endswith("]"):
        cfg.m3u_host = cfg.m3u_host[1:-1].strip()
    if not _valid_host_token(cfg.server_host):
        warn(f"server_host={cfg.server_host!r} is invalid; using 0.0.0.0")
        cfg.server_host = "0.0.0.0"
    if cfg.m3u_host and not _valid_advertised_host(cfg.m3u_host):
        warn(f"m3u_host={cfg.m3u_host!r} is invalid; using automatic discovery")
        cfg.m3u_host = ""
    for attr in (
        "m3u_path", "xmltv_path", "buffer_dir", "log_file", "ffmpeg_path", "ffprobe_path",
    ):
        setattr(cfg, attr, (str(getattr(cfg, attr)).strip() if attr in ("m3u_path", "xmltv_path") and is_url(getattr(cfg, attr))
                           else _canonical_path_value(getattr(cfg, attr))))
    cfg.upstream_user_agent = str(cfg.upstream_user_agent).strip()
    cfg.proxy_port = max(1, min(65535, int(cfg.proxy_port)))
    cfg.dashboard_port = max(1, min(65535, int(cfg.dashboard_port)))
    cfg.available_tuners = max(1, min(64, int(cfg.available_tuners)))
    cfg.max_buffer_bytes = max(16 * 1024 * 1024, int(cfg.max_buffer_bytes))
    cfg.log_max_bytes = max(64 * 1024, int(cfg.log_max_bytes))
    hud_rows = int(cfg.hud_recent_events_rows)
    cfg.hud_recent_events_rows = hud_rows if 4 <= hud_rows <= 50 else 11
    web_rows = int(cfg.web_recent_events_rows)
    cfg.web_recent_events_rows = web_rows if 10 <= web_rows <= 100 else 21
    consolidation_minutes = int(cfg.event_consolidation_minutes)
    cfg.event_consolidation_minutes = consolidation_minutes if 1 <= consolidation_minutes <= 60 else 1
    cfg.hud_refresh_secs = max(1.0, min(5.0, float(cfg.hud_refresh_secs)))
    cfg.web_refresh_secs = max(1.0, min(5.0, float(cfg.web_refresh_secs)))
    cfg.check_interval = max(0.25, float(cfg.check_interval))
    cfg.epg_poll_interval = max(5, int(cfg.epg_poll_interval))
    stop_title_grace = float(cfg.epg_stop_title_grace_secs)
    cfg.epg_stop_title_grace_secs = max(0.0, stop_title_grace) if math.isfinite(stop_title_grace) else 15.0
    cfg.drop_retry_delay = max(0, int(cfg.drop_retry_delay))
    cfg.cornered_reprobe = max(1.0, float(cfg.cornered_reprobe))
    cfg.stream_map_timeout = max(1.0, float(cfg.stream_map_timeout))
    cfg.ffprobe_min_bytes = max(1, int(cfg.ffprobe_min_bytes))
    cfg.min_serve_bytes = max(
        1,
        min(int(cfg.min_serve_bytes), cfg.max_buffer_bytes),
    )
    cfg.buffer_gate_timeout = max(1.0, float(cfg.buffer_gate_timeout))
    cfg.stall_detect_ticks = max(1, int(cfg.stall_detect_ticks))
    cfg.stall_active_restart = max(
        cfg.stall_detect_ticks + 1,
        int(cfg.stall_active_restart),
    )
    cfg.codec_max_strikes = max(1, int(cfg.codec_max_strikes))
    cfg.file_settle_secs = max(0.0, float(cfg.file_settle_secs))
    cfg.file_settle_poll = max(0.05, float(cfg.file_settle_poll))
    cfg.file_settle_max_wait = max(
        1.0,
        cfg.file_settle_poll,
        float(cfg.file_settle_max_wait),
    )
    cfg.validator_settle_secs = max(0.0, float(cfg.validator_settle_secs))
    cfg.validator_min_growth_bytes = max(1, int(cfg.validator_min_growth_bytes))
    cfg.validator_dead_air_ticks = max(1, int(cfg.validator_dead_air_ticks))
    cfg.validator_probe_interval = max(1.0, float(cfg.validator_probe_interval))
    cfg.validator_probe_timeout = max(0.5, float(cfg.validator_probe_timeout))
    cfg.janitor_interval_secs = max(60.0, float(cfg.janitor_interval_secs))
    cfg.output_format = "ts"
    cfg.epg_parse_deadline = max(1.0, float(cfg.epg_parse_deadline))
    if cfg.epg_parse_deadline == 30.0:
        cfg.epg_parse_deadline = 300.0  # the old default, saved in every settings file, is too short for large guides
    cfg.process_terminate_timeout_secs = max(
        0.5,
        float(cfg.process_terminate_timeout_secs),
    )
    cfg.validator_progress_period = max(0.25, float(cfg.validator_progress_period))
    cfg.validator_progress_stale_secs = max(
        cfg.validator_progress_period * 2.0,
        float(cfg.validator_progress_stale_secs),
    )
    cfg.validator_max_concurrent_probes = max(
        1,
        min(cfg.available_tuners, int(cfg.validator_max_concurrent_probes)),
    )
    # Provider video transcoding is retired from the beta runtime.  Keep the
    # internal fields temporarily for old helper/test compatibility, but no
    # saved configuration or environment override may make them reachable.
    cfg.transcode_enabled = False
    cfg.hw_accel = HWAccel.NONE

    return cfg

CFG = Config()

_RECENT_EVENTS_PRESENTATION_CAPACITY = 100

def _nearest_existing_parent(path: Path) -> Path:
    candidate = path.expanduser()
    if candidate.exists():
        return candidate if candidate.is_dir() else candidate.parent
    while candidate != candidate.parent and not candidate.exists():
        candidate = candidate.parent
    return candidate













def output_mode_description(output_format: Optional[str] = None) -> str:
    """XCstream's sole downstream delivery contract."""
    return "MPEG-TS"


def _output_mode_log_message(config: Config) -> str:
    return "Output → MPEG-TS"








def _resolved_public_host_raw() -> str:
    """Resolve the advertised host without applying URL bracket syntax."""
    if CFG.m3u_host:
        return str(CFG.m3u_host).strip().strip("[]")
    if CFG.server_host not in ("0.0.0.0", "::", ""):
        return str(CFG.server_host).strip().strip("[]")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def get_public_host() -> str:
    """Return the resolved advertised host formatted for generated URLs."""
    return _url_host_token(_resolved_public_host_raw())

# ══════════════════════════════════════════════════════════════════════════════
#  ANSI COLOUR PALETTE
# ══════════════════════════════════════════════════════════════════════════════

RST = "\033[0m"; B = "\033[1m"; DIM = "\033[2m"
cG  = "\033[32m"; cY = "\033[33m"; cR = "\033[31m"
cC  = "\033[36m"; W  = "\033[97m"

# ══════════════════════════════════════════════════════════════════════════════
#  CROSS-PLATFORM RAM DISK MANAGEMENT
# ══════════════════════════════════════════════════════════════════════════════

_RAMDISK_MOUNT:    Optional[str] = None   
_RAMDISK_DEVICE:   Optional[str] = None
_RAMDISK_SIZE_MB:  int           = 0
_LINUX_RAMDISK_DIR: Optional[str] = None
_RAMDISK_OWNER_TOKEN = secrets.token_hex(16)
_RAMDISK_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
_LINUX_RAMDISK_NAME_RE = re.compile(
    r"^xcstream_buffers-(\d+)-(\d+)-([0-9a-f]{8})$"
)
_MACOS_RAMDISK_NAME_RE = re.compile(
    r"^XCstream-(\d+)-(\d+)-([0-9a-f]{8})$"
)


def _ramdisk_owner_record(kind: str, *, device: str = "") -> str:
    return json.dumps(
        {
            "schema": 1,
            "kind": str(kind),
            "uid": os.getuid() if hasattr(os, "getuid") else 0,
            "pid": os.getpid(),
            "token": _RAMDISK_OWNER_TOKEN,
            "device": str(device),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _write_ramdisk_owner_marker(
    directory: Path,
    kind: str,
    *,
    device: str = "",
) -> None:
    marker = directory / ".xcstream-owner"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(marker, flags, 0o600)
    try:
        payload = _ramdisk_owner_record(kind, device=device).encode("utf-8")
        os.write(fd, payload)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _pid_is_running(pid: int) -> bool:
    if int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _macos_mount_device(mount_path: Path) -> str:
    try:
        result = subprocess.run(
            ["mount"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    target = str(mount_path.resolve())
    for line in result.stdout.splitlines():
        match = re.match(r"^(\S+) on (.+?) \(", line)
        if match and match.group(2) == target:
            device = match.group(1)
            return device if re.fullmatch(r"/dev/disk\d+(?:s\d+)?", device) else ""
    return ""


def _owned_orphan_ramdisk_proof(
    path: Path,
    *,
    platform: str,
) -> Optional[dict[str, object]]:
    """Prove one direct child was created by a dead XCstream process."""
    pattern = (
        _LINUX_RAMDISK_NAME_RE
        if platform == "linux" else
        _MACOS_RAMDISK_NAME_RE
    )
    match = pattern.fullmatch(path.name)
    if match is None:
        return None
    uid, pid, token_prefix = map(str, match.groups())
    current_uid = os.getuid() if hasattr(os, "getuid") else 0
    if int(uid) != current_uid or int(pid) == os.getpid():
        return None
    try:
        directory_stat = path.lstat()
        marker = path / ".xcstream-owner"
        marker_stat = marker.lstat()
        if (
            not _stat_mod.S_ISDIR(directory_stat.st_mode)
            or not _stat_mod.S_ISREG(marker_stat.st_mode)
            or directory_stat.st_uid != current_uid
            or marker_stat.st_uid != current_uid
            or marker_stat.st_size <= 0
            or marker_stat.st_size > 2048
        ):
            return None
        raw = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    try:
        record = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        # Legacy Linux directories already bound their token prefix into the
        # direct-child name. Legacy macOS names used an unrelated suffix and
        # deliberately remain untouched because ownership cannot be proven.
        if platform != "linux" or not _RAMDISK_TOKEN_RE.fullmatch(raw):
            return None
        record = {
            "schema": 0,
            "kind": "linux-dir",
            "uid": int(uid),
            "pid": int(pid),
            "token": raw,
            "device": "",
        }
    if not isinstance(record, dict):
        return None
    try:
        record_uid = int(record.get("uid", -1))
        record_pid = int(record.get("pid", -1))
    except (TypeError, ValueError):
        return None
    expected_kind = "linux-dir" if platform == "linux" else "macos-volume"
    token = str(record.get("token", ""))
    if (
        record_uid != int(uid)
        or record_pid != int(pid)
        or str(record.get("kind", "")) != expected_kind
        or not _RAMDISK_TOKEN_RE.fullmatch(token)
        or token[:8] != token_prefix
        or token == _RAMDISK_OWNER_TOKEN
        or _pid_is_running(int(pid))
    ):
        return None
    if platform == "macos":
        device = str(record.get("device", ""))
        if (
            not re.fullmatch(r"/dev/disk\d+(?:s\d+)?", device)
            or not os.path.ismount(path)
            or _macos_mount_device(path) != device
        ):
            return None
    return record


def _owned_current_ramdisk_proof(
    path: Path,
    *,
    platform: str,
) -> Optional[dict[str, object]]:
    """Prove storage still belongs to this process before normal teardown."""
    pattern = _LINUX_RAMDISK_NAME_RE if platform == "linux" else _MACOS_RAMDISK_NAME_RE
    match = pattern.fullmatch(path.name)
    if match is None:
        return None
    uid, pid, token_prefix = map(str, match.groups())
    current_uid = os.getuid() if hasattr(os, "getuid") else 0
    if int(uid) != current_uid or int(pid) != os.getpid():
        return None
    try:
        directory_stat = path.lstat()
        marker = path / ".xcstream-owner"
        marker_stat = marker.lstat()
        if (
            not _stat_mod.S_ISDIR(directory_stat.st_mode)
            or not _stat_mod.S_ISREG(marker_stat.st_mode)
            or directory_stat.st_uid != current_uid
            or marker_stat.st_uid != current_uid
            or marker_stat.st_size <= 0
            or marker_stat.st_size > 2048
        ):
            return None
        raw = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    try:
        record = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        if platform != "linux" or raw != _RAMDISK_OWNER_TOKEN:
            return None
        record = {
            "schema": 0,
            "kind": "linux-dir",
            "uid": int(uid),
            "pid": int(pid),
            "token": raw,
            "device": "",
        }
    if not isinstance(record, dict):
        return None
    try:
        record_uid = int(record.get("uid", -1))
        record_pid = int(record.get("pid", -1))
    except (TypeError, ValueError):
        return None
    expected_kind = "linux-dir" if platform == "linux" else "macos-volume"
    token = str(record.get("token", ""))
    if (
        record_uid != int(uid)
        or record_pid != int(pid)
        or str(record.get("kind", "")) != expected_kind
        or token != _RAMDISK_OWNER_TOKEN
        or token[:8] != token_prefix
    ):
        return None
    return record


def _reclaim_orphan_ramdisk_storage(
    *,
    roots: Optional[tuple[Path, ...]] = None,
    platform: Optional[str] = None,
) -> int:
    """Reclaim only marker-, name-, owner-, and dead-PID-proven storage."""
    resolved_platform = platform or (
        "macos" if Platform.IS_MACOS else
        "linux" if Platform.IS_LINUX else
        "unsupported"
    )
    if resolved_platform not in ("macos", "linux"):
        return 0
    search_roots = roots or (
        (Path("/Volumes"),)
        if resolved_platform == "macos" else
        (Path("/dev/shm"), Path("/tmp"))
    )
    prefix = "XCstream-" if resolved_platform == "macos" else "xcstream_buffers-"
    reclaimed = 0
    for root in search_roots:
        try:
            candidates = sorted(root.glob(f"{prefix}*"))[:256]
        except OSError:
            continue
        for candidate in candidates:
            proof = _owned_orphan_ramdisk_proof(
                candidate,
                platform=resolved_platform,
            )
            if proof is None:
                continue
            try:
                if resolved_platform == "linux":
                    shutil.rmtree(candidate)
                else:
                    result = subprocess.run(
                        ["hdiutil", "detach", "-force", str(proof["device"])],
                        capture_output=True,
                        timeout=10,
                    )
                    if result.returncode != 0:
                        continue
                reclaimed += 1
            except (OSError, subprocess.SubprocessError):
                continue
    return reclaimed

def _create_ramdisk_macos(size_mb: int) -> Optional[str]:
    global _RAMDISK_DEVICE
    uid = os.getuid() if hasattr(os, "getuid") else 0
    volume_name = (
        f"XCstream-{uid}-{os.getpid()}-{_RAMDISK_OWNER_TOKEN[:8]}"
    )
    mount_point = f"/Volumes/{volume_name}"
    device = ""
    try:
        sectors = (size_mb * 1024 * 1024) // 512
        r1 = subprocess.run(["hdiutil", "attach", "-nomount", f"ram://{sectors}"], capture_output=True, text=True, timeout=15)
        device = r1.stdout.strip()
        if not device: return None
        r2 = subprocess.run(
            ["diskutil", "erasevolume", "HFS+", volume_name, device],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r2.returncode != 0:
            subprocess.run(["hdiutil", "detach", "-force", device], capture_output=True, timeout=10)
            device = ""
            return None
        if Path(mount_point).is_dir():
            _RAMDISK_DEVICE = device
            return mount_point
        try:
            mnt_out = subprocess.check_output(["mount"], timeout=5, text=True)
            for line in mnt_out.splitlines():
                if volume_name in line:
                    m = re.search(r" on (.+?) \(", line)
                    if m:
                        actual = m.group(1).strip()
                        if Path(actual).is_dir():
                            _RAMDISK_DEVICE = device
                            return actual
        except (OSError, subprocess.SubprocessError) as exc:
            _record_internal_issue("macOS RAM-disk mount discovery failed", exc)
        subprocess.run(
            ["hdiutil", "detach", "-force", device],
            capture_output=True,
            timeout=10,
        )
        device = ""
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        _record_internal_issue("macOS RAM-disk creation failed", exc, level="WARN")
        return None
    finally:
        if device and _RAMDISK_DEVICE != device:
            try:
                subprocess.run(
                    ["hdiutil", "detach", "-force", device],
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                _record_internal_issue("macOS RAM-disk rollback detach failed", exc, level="WARN")

def _detach_ramdisk_macos(mount: str) -> None:
    target = _RAMDISK_DEVICE or mount
    try: subprocess.run(["hdiutil", "detach", "-force", target], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        _record_internal_issue("macOS RAM-disk detach failed", exc, level="WARN")

def _cleanup_ramdisk_linux(ram_dir: str) -> None:
    """Remove only a process-owned, marker-verified tmpfs directory."""
    try:
        p = Path(ram_dir)
        proof = _owned_current_ramdisk_proof(p, platform="linux")
        if proof is None:
            return
        shutil.rmtree(p)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        _record_internal_issue("Linux RAM-storage cleanup failed", exc, level="WARN")

def _is_memory(path: Path) -> bool:
    """/tmp is on disk on many systems, and in containers."""
    try:
        mounts = [line.split()[1:3] for line in Path("/proc/mounts").read_text().splitlines()]
    except OSError:
        return path == Path("/dev/shm")
    return any(where == str(path) and kind in ("tmpfs", "ramfs") for where, kind in mounts)

def _init_ramdisk_linux(size_mb: int) -> Optional[str]:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    unique_name = (
        f"xcstream_buffers-{uid}-{os.getpid()}-"
        f"{_RAMDISK_OWNER_TOKEN[:8]}"
    )
    for candidate in [Path("/dev/shm"), Path("/tmp")]:
        if not candidate.exists() or not _is_memory(candidate): continue
        try:
            st     = os.statvfs(str(candidate))
            avail  = (st.f_frsize * st.f_bavail) / 1_048_576
            if avail < size_mb * 0.75 * int(os.environ.get(providers.COUNT) or len(CFG.providers) + 1): continue  # for all providers
            ram_dir = candidate / unique_name
            ram_dir.mkdir(mode=0o700)
            _write_ramdisk_owner_marker(ram_dir, "linux-dir")
            probe = ram_dir / ".write_probe"
            probe.write_text("ok")
            probe.unlink()
            return str(ram_dir)
        except Exception: continue
    return None

def _prepare_disk_buffer(config: Config) -> Path:
    """Resolve and verify the disk override without changing saved configuration."""
    path = Path(config.runtime_buffer_dir).expanduser()
    try:
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise OSError("must be a directory, not a file or symbolic link")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, probe = tempfile.mkstemp(prefix=".xcstream-write-check-", dir=path)
        os.close(fd)
        Path(probe).unlink()
    except OSError as exc:
        raise ValueError(f"Buffer Directory is not writable: {path} ({exc})") from exc
    return path


def _init_ramdisk() -> None:
    global BUFFER_DIR, _RAMDISK_MOUNT, _RAMDISK_SIZE_MB, _LINUX_RAMDISK_DIR
    _reclaim_orphan_ramdisk_storage()
    size_mb = CFG.available_tuners * (CFG.max_buffer_bytes // (1024 * 1024))
    if not CFG.use_ramdisk:
        BUFFER_DIR = _prepare_disk_buffer(CFG)
        return

    if Platform.IS_MACOS:
        mount = _create_ramdisk_macos(size_mb)
        if mount:
            ram_path = Path(mount)
            try:
                mount_device = _macos_mount_device(ram_path)
                _write_ramdisk_owner_marker(
                    ram_path,
                    "macos-volume",
                    device=mount_device,
                )
                try: ram_path.chmod(0o700)
                except OSError: pass
                probe = ram_path / ".write_probe"
                probe.write_text("ok")
                probe.unlink()
                BUFFER_DIR       = ram_path
                _RAMDISK_MOUNT   = mount
                _RAMDISK_SIZE_MB = size_mb
                return
            except Exception:
                _detach_ramdisk_macos(mount)

    elif Platform.IS_LINUX:
        ram_dir = _init_ramdisk_linux(size_mb)
        if ram_dir:
            BUFFER_DIR        = Path(ram_dir)
            _RAMDISK_SIZE_MB  = size_mb
            _LINUX_RAMDISK_DIR = ram_dir
            return

    BUFFER_DIR = _prepare_disk_buffer(CFG)
    log(f"Not enough free memory for the buffer ({size_mb} MB) — using the disk at {BUFFER_DIR}. "
        "In Docker, raise shm_size.", "WARN")

def is_buffer_on_ram() -> bool:
    if _RAMDISK_MOUNT: return True
    if _LINUX_RAMDISK_DIR and Path(_LINUX_RAMDISK_DIR) == BUFFER_DIR: return True
    return False

BUFFER_DIR: Path = Path(tempfile.gettempdir()) / "xcstream_buffers"
LOG_FILE:   Path = Path(tempfile.gettempdir()) / "XCstream.log"

_SLATE_PRESENTATION_REVISION = 3
_SLATE_ASSET_NAME = ".xcstream-outage-slate.mp4"
_SLATE_METADATA_NAME = ".xcstream-outage-slate.json"
_SLATE_DURATION_SECONDS = 4
SLATE_ASSET_PATH: Optional[Path] = None
_DEFAULT_SLATE_DESCRIPTIONS: dict[str, str] = {}
SLATE_HEVC_ASSET_PATH: Optional[Path] = None
APP_DATA_DIR: Path = application_data_dir()
MATCHED_SLATE_CACHE: Optional[MatchedSlateCache] = None
_FIXED_SLATE_SIGNATURES: dict = {}


def _report_slate_failure(failure) -> None:
    """Disk-only observation of existing qualified state; never request or probe."""
    profile = failure.profile.base() if hasattr(failure.profile, 'base') else failure.profile
    description = profile.description if profile is not None else 'unqualified media profile'
    log(f'{failure.context}  {SLATE_KINDS[failure.kind]} {failure.outcome} → {description} — '
        f'{failure.stage}: {failure.cause}', 'WARN', hud_silent=True)


def _report_slate_created(profile, context, elapsed: float) -> None:
    kind = 'CUSTOM_MATCHED' if hasattr(profile, 'source_version') else 'ORIGINAL_MATCHED'
    log(f'{context}  {SLATE_KINDS[kind]} CREATED → {profile.description} — {elapsed:.1f}s',
        'NOTE', hud_silent=True)


class SlatePreparationError(RuntimeError):
    """A bounded startup failure for XCstream-owned continuity media."""


def _slate_fingerprint(codec: str = 'h264') -> str:
    if codec not in ('h264', 'hevc'):
        raise SlatePreparationError('Unsupported Slate codec family')
    specification = {
        "version": VERSION,
        "revision": _SLATE_PRESENTATION_REVISION,
        "video": f"{codec}/{'libx264' if codec == 'h264' else 'libx265'}:1280x720:30/1:yuv420p:8-bit",
        "audio": "aac:48000Hz:stereo:silent",
        "presentation": (
            "black|version-white|source-unavailable-amber|recovery-light-gray"
        ),
    }
    payload = json.dumps(
        specification,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _fixed_slate_overlays() -> list[str]:
    """Return the single product-owned outage presentation."""
    return [
        f"drawtext=text='XCstream v{VERSION}':fontcolor=white:fontsize=42"
        ":x=(w-text_w)/2:y=(h-text_h)/2-92",
        "drawtext=text='SOURCE TEMPORARILY UNAVAILABLE':fontcolor=0xd29922"
        ":fontsize=52:x=(w-text_w)/2:y=(h-text_h)/2-12",
        "drawtext=text='Attempting upstream recovery...':fontcolor=0xc9d1d9"
        ":fontsize=32:x=(w-text_w)/2:y=(h-text_h)/2+72",
    ]


def _fixed_slate_generation_command(ffmpeg: str, output: Path, codec: str = 'h264') -> list[str]:
    """Startup-only fixed artwork encode for the selected cached codec family."""
    _slate_fingerprint(codec)  # Refuse unqualified families, never substitute.
    encoder = 'libx264' if codec == 'h264' else 'libx265'
    codec_args = (["-x264-params", "repeat-headers=1:scenecut=0"] if codec == 'h264' else
                  ["-x265-params", "pools=1:frame-threads=1:repeat-headers=1:scenecut=0:open-gop=0",
                   "-tag:v", "hvc1"])
    return [
        str(ffmpeg), "-y", "-nostdin", "-v", "error",
        "-f", "lavfi", "-i", (
            "color=c=black:s=1280x720:r=30:"
            f"d={_SLATE_DURATION_SECONDS}"
        ),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-vf", ",".join(_fixed_slate_overlays()),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", encoder, "-preset", "veryfast", "-tune", "zerolatency",
        "-pix_fmt", "yuv420p", "-r", "30",
        "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
        "-bf", "0", "-flags", "+cgop",
        *codec_args,
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart",
        "-t", str(_SLATE_DURATION_SECONDS),
        str(output),
    ]


def _fraction_value(value: object) -> Optional[Fraction]:
    try:
        parsed = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None
    return parsed if parsed > 0 else None


def _validate_fixed_slate_probe(payload: dict, codec: str = 'h264') -> None:
    """Require the selected fixed video family and silent-AAC contract."""
    _slate_fingerprint(codec)
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(streams, list):
        raise SlatePreparationError("Slate inspection returned no stream list")
    videos = [item for item in streams if item.get("codec_type") == "video"]
    audio = [item for item in streams if item.get("codec_type") == "audio"]
    if len(videos) != 1 or len(audio) != 1:
        raise SlatePreparationError(
            "Slate must contain exactly one video stream and one audio stream"
        )
    video = videos[0]
    rate = _fraction_value(video.get("avg_frame_rate")) or _fraction_value(
        video.get("r_frame_rate")
    )
    if (
        str(video.get("codec_name", "")).lower() != codec
        or int(video.get("width", 0) or 0) != 1280
        or int(video.get("height", 0) or 0) != 720
        or str(video.get("pix_fmt", "")).lower() != "yuv420p"
        or rate != Fraction(30, 1)
    ):
        raise SlatePreparationError(f"Slate video does not match {codec} 1280x720p30 yuv420p")
    audio_stream = audio[0]
    if (
        str(audio_stream.get("codec_name", "")).lower() != "aac"
        or int(audio_stream.get("sample_rate", 0) or 0) != 48000
        or int(audio_stream.get("channels", 0) or 0) != 2
    ):
        raise SlatePreparationError("Slate audio does not match AAC 48kHz stereo")


def _probe_fixed_slate(path: Path, ffprobe: str, codec: str = 'h264') -> None:
    try:
        result = subprocess.run(
            [
                str(ffprobe), "-v", "error", "-show_streams", "-show_format",
                "-of", "json", str(path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15.0,
        )
        if result.returncode != 0:
            raise SlatePreparationError("Bundled ffprobe rejected the Slate asset")
        payload = json.loads(result.stdout)
        _validate_fixed_slate_probe(payload, codec)
        video = next(s for s in payload['streams'] if s.get('codec_type') == 'video')
        audio = next(s for s in payload['streams'] if s.get('codec_type') == 'audio')
        rate = _fraction_value(video.get('avg_frame_rate')) or _fraction_value(video.get('r_frame_rate'))
        _DEFAULT_SLATE_DESCRIPTIONS[codec] = (
            f"{'H.264' if codec == 'h264' else codec.upper()} "
            f"{video['width']}x{video['height']}p{float(rate):g} · "
            f"{audio['codec_name'].upper()} {int(audio['sample_rate']) / 1000:g}kHz "
            f"{'stereo' if int(audio['channels']) == 2 else str(audio['channels']) + 'ch'}"
        )
    except SlatePreparationError:
        raise
    except Exception:
        raise SlatePreparationError("Slate validation could not complete") from None


def _cached_slate_matches(asset: Path, metadata: Path, ffprobe: str, codec: str = 'h264') -> bool:
    if asset.is_symlink() or metadata.is_symlink() or not asset.is_file() or not metadata.is_file():
        return False
    try:
        record = json.loads(metadata.read_text(encoding="utf-8"))
        if record.get("fingerprint") != _slate_fingerprint(codec):
            return False
        _probe_fixed_slate(asset, ffprobe, codec)
        return True
    except (OSError, ValueError, TypeError, SlatePreparationError):
        return False


def _write_slate_metadata(path: Path, codec: str = 'h264') -> None:
    with path.open("w", encoding="utf-8") as handle:
        json.dump(
            {
                "schema": 1,
                "fingerprint": _slate_fingerprint(codec),
                "version": VERSION,
                "presentation_revision": _SLATE_PRESENTATION_REVISION,
            },
            handle,
            sort_keys=True,
        )
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def _prepare_outage_slate(buffer_dir: Path, *, volatile: bool, codec: str = 'h264') -> Path:
    """Generate/validate once at startup or reuse one validated disk cache."""
    root = Path(buffer_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _slate_fingerprint(codec)
    asset = root / (_SLATE_ASSET_NAME if codec == 'h264' else '.xcstream-outage-slate-hevc.mp4')
    metadata = root / (_SLATE_METADATA_NAME if codec == 'h264' else '.xcstream-outage-slate-hevc.json')
    ffmpeg, ffprobe = CFG.runtime_media_tools
    if not volatile and _cached_slate_matches(asset, metadata, ffprobe, codec):
        return asset

    asset_fd, asset_tmp_name = tempfile.mkstemp(
        dir=root,
        prefix=f"{_SLATE_ASSET_NAME}.",
        suffix=".tmp.mp4",
    )
    os.close(asset_fd)
    asset_tmp = Path(asset_tmp_name)
    metadata_fd, metadata_tmp_name = tempfile.mkstemp(
        dir=root,
        prefix=f"{_SLATE_METADATA_NAME}.",
        suffix=".tmp",
    )
    os.close(metadata_fd)
    metadata_tmp = Path(metadata_tmp_name)
    try:
        result = subprocess.run(
            _fixed_slate_generation_command(ffmpeg, asset_tmp, codec),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=90.0,
        )
        if result.returncode != 0:
            raise SlatePreparationError("Bundled FFmpeg could not generate the Slate asset")
        _probe_fixed_slate(asset_tmp, ffprobe, codec)
        os.chmod(asset_tmp, 0o600)
        os.replace(asset_tmp, asset)
        _write_slate_metadata(metadata_tmp, codec)
        os.chmod(metadata_tmp, 0o600)
        os.replace(metadata_tmp, metadata)
        _probe_fixed_slate(asset, ffprobe, codec)
        return asset
    except SlatePreparationError:
        raise
    except Exception:
        raise SlatePreparationError("Slate preparation could not complete") from None
    finally:
        for temporary in (asset_tmp, metadata_tmp):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _prepare_required_outage_slate(buffer_dir: Path, *, volatile: bool) -> Path:
    """Enforce the startup continuity contract with one bounded fatal path."""
    try:
        primary = _prepare_outage_slate(buffer_dir, volatile=volatile)
        global SLATE_HEVC_ASSET_PATH
        SLATE_HEVC_ASSET_PATH = _prepare_outage_slate(buffer_dir, volatile=volatile, codec='hevc')
        return primary
    except SlatePreparationError as exc:
        print(
            "CRITICAL — Outage Slate preparation failed. XCstream cannot guarantee outage continuity. Exiting.\n"
            f"FFmpeg: {CFG.runtime_ffmpeg_path}\nffprobe: {CFG.runtime_ffprobe_path}\n"
            f"Problem: {redact_sensitive_text(str(exc))}\n"
            "Check application-data permissions and install a compatible FFmpeg/ffprobe pair.",
            file=sys.stderr,
        )
        ironclad_exit()
        raise SystemExit(3)


def _cached_slate_remux_command(
    settings: SessionSettings,
    *,
    output_args: list[str],
    progress_args: Optional[list[str]] = None,
    timeline_args: Optional[list[str]] = None,
    codec: str = 'h264',
    matched_asset: Optional[Path] = None,
) -> list[str]:
    """Loop/remux the startup-qualified asset with fresh advancing timestamps."""
    _slate_fingerprint(codec)
    path = matched_asset or (SLATE_HEVC_ASSET_PATH if codec == 'hevc' else SLATE_ASSET_PATH)
    if path is None or not Path(path).is_file():
        raise RuntimeError("validated outage Slate is unavailable")
    return [
        settings.ffmpeg_path, "-y", "-nostdin", "-v", "error",
        "-re", "-stream_loop", "-1", "-fflags", "+genpts",
        "-i", str(path),
        "-map", "0:v:0", "-map", "0:a:0",
        "-c:v", "copy", "-c:a", "copy",
        *(timeline_args or []),
        "-video_track_timescale", "90000",
        "-metadata", "comment=xcstream_engine",
        *(progress_args or []),
        *output_args,
    ]

@dataclass
class RetiredBufferPath:
    tuner_id: str
    path: Path
    first_seen: float
    next_retry: float
    attempts: int = 0
    last_error: str = ""
    warned: bool = False

_BUFFER_CLEANUP_LOCK = threading.RLock()
_BUFFER_READER_CONDITION = threading.Condition(_BUFFER_CLEANUP_LOCK)
_RETIRED_BUFFER_PATHS: dict[str, RetiredBufferPath] = {}
_ACTIVE_BUFFER_READERS: dict[str, int] = {}
_BUFFER_PATHS_RETIRING: set[str] = set()
_BUFFER_READER_ADMISSION_OPEN = True
_BUFFER_SESSION_NAME_RE = re.compile(r"^(T\d+)(?:-g\d+)?(?:\.ts)?$")

def _buffer_path_key(path: Path) -> str:
    try:
        return str(path.resolve(strict=False))
    except OSError:
        return str(path.absolute())

def _owned_buffer_session_path(tuner_id: str, path: Path) -> bool:
    """Validate one top-level XCstream session artifact before removal."""
    try:
        candidate = path.resolve(strict=False)
        root = BUFFER_DIR.resolve(strict=False)
        if candidate.parent != root:
            return False
    except OSError:
        return False
    match = _BUFFER_SESSION_NAME_RE.fullmatch(candidate.name)
    return bool(match and match.group(1) == tuner_id)

def _buffer_reader_acquire(path: Path) -> bool:
    key = _buffer_path_key(path)
    with _BUFFER_READER_CONDITION:
        if not _BUFFER_READER_ADMISSION_OPEN:
            return False
        if any(
            key == retiring or key.startswith(retiring + os.sep)
            for retiring in _BUFFER_PATHS_RETIRING
        ):
            return False
        _ACTIVE_BUFFER_READERS[key] = _ACTIVE_BUFFER_READERS.get(key, 0) + 1
        return True

def _buffer_reader_release(path: Path) -> None:
    key = _buffer_path_key(path)
    with _BUFFER_READER_CONDITION:
        count = _ACTIVE_BUFFER_READERS.get(key, 0) - 1
        if count > 0:
            _ACTIVE_BUFFER_READERS[key] = count
        else:
            _ACTIVE_BUFFER_READERS.pop(key, None)
        _BUFFER_READER_CONDITION.notify_all()

@contextmanager
def _buffer_reader(path: Path) -> Iterator[bool]:
    """Hold one generation-aware read lease across a filesystem operation."""
    admitted = _buffer_reader_acquire(path)
    try:
        yield admitted
    finally:
        if admitted:
            _buffer_reader_release(path)

def _wait_for_buffer_readers(timeout: float) -> bool:
    """Prove every XCstream-owned media/snapshot read has quiesced."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _BUFFER_READER_CONDITION:
        while any(count > 0 for count in _ACTIVE_BUFFER_READERS.values()):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            _BUFFER_READER_CONDITION.wait(timeout=remaining)
        return True

def _close_buffer_reader_admission_and_wait(timeout: float) -> bool:
    """Reject late storage work, then drain readers and active deletions."""
    global _BUFFER_READER_ADMISSION_OPEN
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _BUFFER_READER_CONDITION:
        _BUFFER_READER_ADMISSION_OPEN = False
        while (
            any(count > 0 for count in _ACTIVE_BUFFER_READERS.values())
            or bool(_BUFFER_PATHS_RETIRING)
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            _BUFFER_READER_CONDITION.wait(timeout=remaining)
        return True

def _buffer_path_has_readers(path: Path) -> bool:
    parent_key = _buffer_path_key(path)
    prefix = parent_key + os.sep
    with _BUFFER_CLEANUP_LOCK:
        return any(
            count > 0 and (key == parent_key or key.startswith(prefix))
            for key, count in _ACTIVE_BUFFER_READERS.items()
        )

def _remove_retired_buffer_path(
    item: RetiredBufferPath,
    *,
    shutdown_owned: bool = False,
) -> tuple[bool, str]:
    if not _owned_buffer_session_path(item.tuner_id, item.path):
        return True, ""
    retiring_key = _buffer_path_key(item.path)
    prefix = retiring_key + os.sep
    with _BUFFER_READER_CONDITION:
        if not _BUFFER_READER_ADMISSION_OPEN and not shutdown_owned:
            return False, "storage retirement admission closed for shutdown"
        if any(
            count > 0 and (key == retiring_key or key.startswith(prefix))
            for key, count in _ACTIVE_BUFFER_READERS.items()
        ):
            return False, "active XCstream reader still holds this generation"
        # Atomically close per-generation admission before releasing the
        # reader lock. Deletion may then run without blocking unrelated rings,
        # while late requests for this exact retired generation fail safely.
        _BUFFER_PATHS_RETIRING.add(retiring_key)
    try:
        if not item.path.exists():
            return True, ""
        if item.path.is_dir():
            shutil.rmtree(item.path)
        else:
            item.path.unlink(missing_ok=True)
        return True, ""
    except (PermissionError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        with _BUFFER_READER_CONDITION:
            _BUFFER_PATHS_RETIRING.discard(retiring_key)
            _BUFFER_READER_CONDITION.notify_all()

def _retire_buffer_path(
    tuner_id: str,
    path: Optional[Path],
    grace_seconds: float = 0.0,
    *,
    shutdown_owned: bool = False,
) -> None:
    """Remove immediately when safe, otherwise hand ownership to the reaper."""
    if path is None:
        return
    candidate = Path(path)
    if not _owned_buffer_session_path(tuner_id, candidate):
        log(f"{tuner_id}: Refusing to retire unexpected buffer path {candidate}", "WARN")
        return
    now = time.monotonic()
    item = RetiredBufferPath(
        tuner_id,
        candidate,
        now,
        now + max(0.0, float(grace_seconds)),
    )
    if grace_seconds > 0:
        with _BUFFER_CLEANUP_LOCK:
            _RETIRED_BUFFER_PATHS[_buffer_path_key(candidate)] = item
        return
    removed, error = _remove_retired_buffer_path(
        item,
        shutdown_owned=shutdown_owned,
    )
    if removed:
        return
    item.attempts = 1
    item.last_error = error
    item.next_retry = now + 0.25
    with _BUFFER_CLEANUP_LOCK:
        _RETIRED_BUFFER_PATHS[_buffer_path_key(candidate)] = item
    log(
        f"{tuner_id}: Buffer generation retired; cleanup deferred ({error})",
        "NOTE",
        hud_silent=True,
    )


def _queue_stale_buffer_paths() -> None:
    """Adopt safely named, inactive artifacts left by an earlier process."""
    try:
        candidates = list(BUFFER_DIR.iterdir())
    except OSError:
        return
    active: set[str] = set()
    if _state is not None:
        with _state.lock:
            tuners = list(_state.tuners.values())
        for tuner in tuners:
            with tuner.lock:
                paths = (tuner.buffer_file,)
            active.update(_buffer_path_key(p) for p in paths if p is not None)
    for candidate in candidates:
        match = _BUFFER_SESSION_NAME_RE.fullmatch(candidate.name)
        if match is None or _buffer_path_key(candidate) in active:
            continue
        key = _buffer_path_key(candidate)
        with _BUFFER_CLEANUP_LOCK:
            already_queued = key in _RETIRED_BUFFER_PATHS
        if not already_queued:
            _retire_buffer_path(match.group(1), candidate)

def retired_buffer_reaper_loop() -> None:
    """Retrys sharing violations away from the media control path."""
    while not APP.shutdown_event.is_set():
        now = time.monotonic()
        with _BUFFER_CLEANUP_LOCK:
            due = [
                item for item in _RETIRED_BUFFER_PATHS.values()
                if item.next_retry <= now
            ]
        for item in due:
            removed, error = _remove_retired_buffer_path(item)
            key = _buffer_path_key(item.path)
            with _BUFFER_CLEANUP_LOCK:
                current = _RETIRED_BUFFER_PATHS.get(key)
                if current is not item:
                    continue
                if removed:
                    _RETIRED_BUFFER_PATHS.pop(key, None)
                    continue
                item.attempts += 1
                item.last_error = error
                if item.attempts < 12:
                    delay = min(60.0, 0.25 * (2 ** min(item.attempts - 1, 8)))
                else:
                    delay = max(300.0, float(CFG.janitor_interval_secs))
                    if not item.warned:
                        item.warned = True
                        log(
                            f"{item.tuner_id}: Retired buffer cleanup remains pending "
                            f"after {item.attempts} attempts ({error})",
                            "WARN",
                            hud_silent=True,
                        )
                item.next_retry = time.monotonic() + delay
        if APP.wait(0.25):
            break

# ══════════════════════════════════════════════════════════════════════════════
#  HTTP DEBUG LOGGER
# ══════════════════════════════════════════════════════════════════════════════

def _http_log_write(level: str, msg: str, peer_ip: str = "-") -> None:
    """Keep HTTP framework callbacks quiet; raw request logging is retired."""
    return

def _open_private_append(path: Path, *, text: bool = True):
    """Open a user-private regular log without following a final symlink."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        result = os.fstat(fd)
        if not _stat_mod.S_ISREG(result.st_mode):
            raise OSError("private log target is not a regular file")
        if hasattr(os, "getuid") and result.st_uid != os.getuid():
            raise OSError("private log target is not owned by this user")
        if hasattr(os, "fchmod"):
            try: os.fchmod(fd, 0o600)
            except OSError: pass
        return os.fdopen(
            fd,
            "a" if text else "ab",
            encoding="utf-8" if text else None,
        )
    except Exception:
        os.close(fd)
        raise





# ══════════════════════════════════════════════════════════════════════════════
#  THE JANITOR (psutil Cleanup)
# ══════════════════════════════════════════════════════════════════════════════

def _tracked_ffmpeg_pids() -> set[int]:
    """Snapshot every live FFmpeg role owned by a tuner generation."""
    state = _state
    if state is None:
        return set()
    with state.lock:
        tuners = list(state.tuners.values())
    live_pids: set[int] = set()
    for tuner in tuners:
        with tuner.lock:
            processes = (tuner.ffmpeg_proc, tuner.ts_continuity_proc)
        for process in processes:
            pid = getattr(process, "pid", None)
            if isinstance(pid, int) and pid > 0:
                live_pids.add(pid)
    return live_pids


def _has_other_owner(process) -> bool:
    """Whether another XCstream that still runs started it. An orphan's parent is the system's."""
    try:
        parent = process.parent()
        if parent is None or parent.pid == os.getpid(): return False
        command = parent.cmdline()
        return any(Path(part).name.lower().startswith("xcstream") for part in command[:4])
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False

def cleanup_zombie_ffmpeg(known_pids: Optional[set] = None) -> None:
    if not _HAS_PSUTIL:
        msg = "psutil module not found — Janitor process cleanup is disabled; run 'pip install psutil' for maximum stability"
        if _state is not None: log(msg, "WARN")
        else: print(f"[WARN] {msg}", file=sys.stderr)
        return
        
    target_uid = None
    target_user = None
    if hasattr(os, "getuid"):
        target_uid = os.getuid()
    else:
        try: target_user = getpass.getuser()
        except Exception: pass

    protected_pids = set(known_pids or ())
    protected_pids.update(_tracked_ffmpeg_pids())
    count = 0
    attrs = ['pid', 'name', 'username', 'cmdline']
    if not Platform.IS_WIN:
        attrs.append('uids')

    terminated_procs = []
    try:
        for proc in psutil.process_iter(attrs):
            try:
                if proc.info['name'] and 'ffmpeg' in proc.info['name'].lower():
                    if target_uid is not None and 'uids' in proc.info:
                        uids = proc.info.get('uids')
                        if uids and uids.real != target_uid:
                            continue
                    elif target_user is not None:
                        if proc.info.get('username') != target_user:
                            continue
                    
                    cmdline = proc.info.get('cmdline') or []
                    if any(marker in str(cmdline) for marker in ("xcstream_v1", "xcstream_engine")):
                        if proc.info['pid'] in protected_pids:
                            continue  # currently-tracked, live tuner backend -- not an orphan
                        if _has_other_owner(proc):
                            continue  # of another XCstream on this computer
                        proc.terminate()
                        terminated_procs.append(proc)
                        count += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if terminated_procs:
            _, alive = psutil.wait_procs(terminated_procs, timeout=2)
            for proc in alive:
                try: proc.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied): pass

        if count > 0:
            msg = f"The Janitor safely terminated {count} orphaned XCstream FFmpeg process(es)"
            if _state is not None: log(msg, "NOTE")
            else: print(f"[\033[36mNOTE\033[0m] {msg}", file=sys.stderr)
    except Exception as e:
        if _state is not None: log(f"Janitor error: {e}", "WARN")
        else: print(f"[WARN] Janitor error: {e}", file=sys.stderr)

# ══════════════════════════════════════════════════════════════════════════════
#  ASYNCHRONOUS LOGGING
# ══════════════════════════════════════════════════════════════════════════════

LOG_QUEUE: queue.Queue = queue.Queue()
LOG_STOP_EVENT = threading.Event()
LOG_LEVEL_COLOR = {"INFO": DIM, "NOTE": W, "WARN": cY, "FAIL": cR}
RECENT_EVENT_COLOR = {"INFO": DIM, "NOTE": DIM, "WARN": cY, "FAIL": cR}
_LOGGER_LAST_ERROR_AT = 0.0
_OBSERVER_HEALTH_LAST_AT: Optional[float] = None


def _log_observer_health() -> None:
    """Read existing counters once a minute, only into verbose disk logging."""
    global _OBSERVER_HEALTH_LAST_AT
    if not CFG.verbose_diagnostics or _state is None or LOG_STOP_EVENT.is_set():
        return
    now = time.monotonic()
    if _OBSERVER_HEALTH_LAST_AT is not None and now - _OBSERVER_HEALTH_LAST_AT < 60.0:
        return
    _OBSERVER_HEALTH_LAST_AT = now
    try:
        with _state.lock:
            tuners = tuple(_state.tuners.items())
        for tid, tuner in tuners:
            # Retain worker references, then read metrics outside state/tuner
            # locks. Each record identifies its own immutable generation.
            validator = tuner.validator
            reentry = tuner.ts_reentry_observer
            workers = (
                ('coverage', getattr(validator, 'coverage_worker', None)),
                ('reentry', getattr(reentry, '_worker', None)),
                ('bridge', tuner.ts_bridge_worker),
            )
            for role, worker in workers:
                if worker is None:
                    continue
                counters = ' '.join(f'{key}={value}' for key, value in asdict(worker.metrics()).items())
                log(f'{tid}: OBSERVER HEALTH — {role} generation={worker.generation} {counters}',
                    'NOTE', hud_silent=True)
    except Exception as exc:
        _record_internal_issue('Observer health diagnostic unavailable', exc)

def _event_level_tag(level: str) -> str:
    """Return one of the fixed four-character operator event tags."""
    candidate = str(level).strip().upper()
    return candidate if candidate in LOG_LEVEL_COLOR else "INFO"

def strip_ansi(s: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", s)

def async_logger_worker() -> None:
    global _LOGGER_LAST_ERROR_AT
    while not LOG_STOP_EVENT.is_set() or not LOG_QUEUE.empty():
        _log_observer_health()
        try:
            level, clean_msg, ts_full = LOG_QUEUE.get(timeout=0.25)
        except queue.Empty:
            continue
        try:
            lf = LOG_FILE
            if lf.exists() and lf.stat().st_size >= CFG.log_max_bytes:
                rotated = lf.with_suffix(".log.1")
                try:
                    lf.replace(rotated)
                except OSError:
                    lf.unlink(missing_ok=True)
            lf.parent.mkdir(parents=True, exist_ok=True)
            with _open_private_append(lf) as f:
                if level == "__RAW__":
                    f.write(clean_msg)
                else:
                    f.write(f"[{ts_full}] {level.ljust(4)} {clean_msg}\n")
        except Exception as exc:
            now = time.monotonic()
            if now - _LOGGER_LAST_ERROR_AT >= 60.0:
                _LOGGER_LAST_ERROR_AT = now
                print(
                    f"[WARN] Private disk logging is degraded "
                    f"({type(exc).__name__}).",
                    file=sys.stderr,
                )
        finally:
            LOG_QUEUE.task_done()

def queue_log_banner() -> None:
    """Write a one-time run-boundary banner directly to the log file, bypassing
    the standard [timestamp] LEVEL message format. Queued ahead of every other
    startup message so it's always first, marking where a new run begins in an
    otherwise-accumulating log file. Never touches _state.log_history, so it
    doesn't also show up in the HUD/Dashboard event feed — that's the live
    version header's job, not the scrolling event log's."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    banner_text = f"XCstream v{VERSION}  Started: {ts}  Platform: {Platform.description()}"
    separator = "=" * len(banner_text)
    banner = "\n" + separator + "\n" + banner_text + "\n" + separator + "\n\n"
    LOG_QUEUE.put(("__RAW__", banner, ts))

_pre_startup_log: list[tuple[str, str]] = []
_state: Optional["EmulatorState"] = None



def log(
    msg: str,
    level: str = "INFO",
    hud_silent: bool = False,
    display_msg: Optional[str] = None,
    xcstream_owned_endpoint: bool = False,
    disk_silent: bool = False,
    recent_key: Optional[tuple] = None,
    acquisition: Optional[tuple] = None,
    absorbed: Optional[tuple] = None,
    absorbed_end: Optional[tuple] = None,
) -> None:
    level = _event_level_tag(level)
    clean_msg = (
        strip_ansi(msg)
        if xcstream_owned_endpoint else
        redact_sensitive_text(strip_ansi(msg))
    )
    ts_short  = time.strftime("%H:%M:%S")
    ts_full   = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if absorbed_end is not None and _state is not None:
        _state.end_absorbed_episode(absorbed_end)
    
    if hud_silent:
        if acquisition is not None and _state is not None:
            # Disk-only operational messages can carry a separately gated
            # presentation transition without changing their disk timestamp.
            _state.append_log(msg, level, queue_it=False, display_msg=display_msg,
                              acquisition=acquisition)
        if not disk_silent:
            LOG_QUEUE.put((level, clean_msg, ts_full))
        return

    if _state is None:
        _pre_startup_log.append((level, msg))
        colour = LOG_LEVEL_COLOR.get(level, "")
        print(f"{colour}[{level}] {clean_msg}{RST}", file=sys.stderr)
        return
        
    _state.append_log(
        msg,
        level,
        queue_it=not disk_silent,
        display_msg=display_msg,
        **({"recent_key": recent_key} if recent_key is not None else {}),
        **({"acquisition": acquisition} if acquisition is not None else {}),
        **({"absorbed": absorbed} if absorbed is not None else {}),
    )


_INTERNAL_DIAGNOSTIC_LOCK = threading.Lock()
_INTERNAL_DIAGNOSTIC_LAST: dict[str, float] = {}


def _record_internal_issue(
    context: str,
    exc: BaseException,
    *,
    level: str = "NOTE",
    interval: float = 60.0,
) -> None:
    """Rate-limit credential-safe diagnostics from best-effort boundaries."""
    now = time.monotonic()
    with _INTERNAL_DIAGNOSTIC_LOCK:
        previous = _INTERNAL_DIAGNOSTIC_LAST.get(context, 0.0)
        if now - previous < max(0.0, interval):
            return
        _INTERNAL_DIAGNOSTIC_LAST[context] = now
    message = f"{context} ({safe_exception_summary(exc)})"
    if _state is None:
        print(f"[{level}] {message}", file=sys.stderr)
    else:
        log(message, level, hud_silent=True)

# ══════════════════════════════════════════════════════════════════════════════
#  TOOL VERSION HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def _get_cmd_version(cmd: str, expected_name: Optional[str] = None) -> str:
    try:
        out = subprocess.check_output(
            [cmd, "-version"],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=3,
        )
        if expected_name and not re.search(
            rf"(?im)^\s*{re.escape(expected_name)}\s+version\b",
            out,
        ):
            return "ERROR"
        m = re.search(r"version\s+([0-9][^\s,]+)", out)
        return m.group(1) if m else "OK"
    except FileNotFoundError: return "NOT FOUND"
    except Exception: return "ERROR"

def _listener_binding_error(host: str, ports: tuple[int, ...]) -> str:
    """Preflight every public listener while keeping all probes reserved."""
    sockets: list[socket.socket] = []
    try:
        for port in ports:
            probe = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, int(port)))
            sockets.append(probe)
        return ""
    except OSError as exc:
        return f"{host}:{port} could not be bound ({exc})"
    finally:
        for probe in sockets:
            try: probe.close()
            except OSError: pass

RESOLVED_HW_ACCEL: str                        = HWAccel.NONE
# Existing strict-bridge accelerator fence only. Ordinary outage is independently
# qualified software and must never inherit the normal provider encoder recipe.
SLATE_HW_ACCEL:    str                        = HWAccel.NONE
TRANSCODE_PROFILE: Optional[object]           = None
# Sustained/private TS reentry has no independently qualified pass-through
# seam recipe in this beta. Keep the conservative abstention explicit.
_PASS_THROUGH_SUSTAINED_REENTRY = False
PROXY_SEMAPHORE:   threading.BoundedSemaphore = threading.BoundedSemaphore(7)
DAEMON_START_TIME: Optional[datetime]         = None

# ══════════════════════════════════════════════════════════════════════════════
#  M3U / XMLTV PARSERS & EPG ENGINE
# ══════════════════════════════════════════════════════════════════════════════

_lineup_lock: threading.RLock = threading.RLock()
_M3U_GENERATION_LOCK = threading.Lock()
UPSTREAM_LINEUP: dict = {}
_INITIAL_M3U_SNAPSHOT = None
CURRENT_EPG:     dict = {}
# Latest guide timelines by XMLTV identity, independent of mutable lineup IDs.
_XMLTV_EPG:      dict = {}
_current_program_cache: dict = {}
_EPG_PLACEHOLDER_TITLES = frozenset({"no event today"})
_HDHOMERUN_PROJECTION = HDHomeRunProjection()
_HDHOMERUN_PROJECTION_ERROR = ""


def _hdhomerun_identity_path() -> Path:
    """Return the private identity-ledger path beside the canonical config."""
    return _ACTIVE_CONFIG_PATH.parent / "hdhomerun-identities.json"


def _refresh_hdhomerun_projection(lineup: Optional[dict] = None) -> None:
    """Reconcile one compiled-lineup snapshot without creating a second lineup."""
    global _HDHOMERUN_PROJECTION_ERROR
    if not CFG.hdhomerun_enabled:
        _HDHOMERUN_PROJECTION.clear_active()
        _HDHOMERUN_PROJECTION_ERROR = ""
        return
    if lineup is None:
        with _lineup_lock:
            lineup = dict(UPSTREAM_LINEUP)
    try:
        _HDHOMERUN_PROJECTION.reconcile(lineup, _hdhomerun_identity_path())
        _HDHOMERUN_PROJECTION_ERROR = ""
    except HDHomeRunIdentityError as exc:
        diagnostic = safe_exception_summary(exc)
        if diagnostic != _HDHOMERUN_PROJECTION_ERROR:
            log(
                "HDHomeRun identity update failed — retaining previous published "
                f"projection; new assignments deferred ({diagnostic})",
                "WARN",
                hud_silent=True,
            )
        _HDHOMERUN_PROJECTION_ERROR = diagnostic

def _empty_programme() -> dict:
    return {"title": "", "start": 0.0, "stop": 0.0, "live": False, "order": 0}

def _is_placeholder_programme(programme: dict) -> bool:
    title = " ".join(str(programme.get("title", "")).split()).casefold()
    return title in _EPG_PLACEHOLDER_TITLES

def _programme_rank(programme: dict) -> tuple:
    """Rank simultaneous entries for display and canonical XMLTV publication.

    Explicit live entries win first, then meaningful titles, then the entry
    with the latest start. A shorter duration and original XML order provide
    stable tie-breakers for duplicate or overlapping provider data.
    """
    start = float(programme.get("start", 0.0))
    stop = float(programme.get("stop", 0.0))
    duration = max(0.0, stop - start)
    return (
        bool(programme.get("live", False)),
        not _is_placeholder_programme(programme),
        start,
        -duration,
        -int(programme.get("order", 0)),
        str(programme.get("title", "")).casefold(),
    )

def _select_programme_at(programmes, when: float) -> dict:
    active = [
        programme
        for programme in programmes
        if float(programme.get("start", 0.0)) <= when
        < float(programme.get("stop", 0.0))
    ]
    return max(active, key=_programme_rank) if active else _empty_programme()

# Some lists use single quotes. An apostrophe inside double quotes is not one.
_EXTINF_ATTR = re.compile(r'''(?<![\w-])([\w-]+)=(?:"([^"]*)"|'([^']*)')''')

def _parse_extinf_attrs(extinf_line: str) -> dict:
    attrs = {}
    header = extinf_line[:_extinf_name_at(extinf_line)]
    for m in _EXTINF_ATTR.finditer(header):
        attrs[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3).replace('"', " ")
    return attrs

def _extinf_name_at(line: str) -> int:
    """Where the comma before the name is: the first one outside quotes."""
    end = 0
    for m in _EXTINF_ATTR.finditer(line):
        if "," in line[end:m.start()]: break
        end = m.end()
    comma = line.find(",", end)
    return comma if comma >= 0 else len(line)

def load_m3u(path: str, *, issues=None) -> dict:
    lineup: dict = {}
    fallback_index = 1
    if not os.path.exists(path):
        if issues is None:
            log(f"M3U not found at {path}", "FAIL")
        return lineup

    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            lines = []
            for ln in f:
                check_input_cancelled()
                if ln.strip(): lines.append(ln.strip())
    except InputCheckCancelled:
        raise
    except Exception as exc:
        if issues is None:
            log(f"M3U read error: {exc}", "FAIL")
        return lineup

    c_name = ""; c_raw_attrs: dict = {}; c_chno: Optional[str] = None
    c_tvgid = ""; c_logo = ""; c_group = ""

    for line in lines:
        check_input_cancelled()
        if line.startswith("#EXTINF:"):
            if issues is not None and c_name:
                issues['invalid'] += 1
            c_name      = line[_extinf_name_at(line) + 1:].strip() if ',' in line else line
            c_raw_attrs = _parse_extinf_attrs(line)
            if issues is not None and (not c_name or ',' not in line):
                c_name = c_raw_attrs.get('tvg-name', '').strip()
            c_chno      = c_raw_attrs.get("tvg-chno") or None
            c_tvgid     = c_raw_attrs.get("tvg-id", "")
            c_logo      = c_raw_attrs.get("tvg-logo", "")
            c_group     = c_raw_attrs.get("group-title", "")
        elif line.startswith("#EXTGRP:"):
            if c_name and not c_group:
                c_group = line[8:].strip().replace('"', "'")
                c_raw_attrs["group-title"] = c_group
        elif not line.startswith("#"):
            if c_name:
                if c_chno:
                    base = c_chno; ch_id = base; suffix = 2
                    while ch_id in lineup: ch_id = f"{base}_{suffix}"; suffix += 1
                elif c_tvgid:
                    base = c_tvgid; ch_id = base; suffix = 2
                    while ch_id in lineup: ch_id = f"{base}_{suffix}"; suffix += 1
                else:
                    while str(fallback_index) in lineup: fallback_index += 1
                    ch_id = str(fallback_index); fallback_index += 1

                lineup[ch_id] = {
                    "name": c_name, "url": line, "tvg_id": c_tvgid,
                    "logo": c_logo, "group": c_group, "raw_attrs": c_raw_attrs,
                }
                if not c_chno and not c_tvgid:
                    lineup[ch_id]["by_place"] = True  # see Players.renumber()
                c_name = ""; c_raw_attrs = {}; c_chno = None; c_tvgid = ""; c_logo = ""; c_group = ""
            elif issues is not None:
                issues['invalid'] += 1
    if issues is not None and c_name:
        issues['invalid'] += 1
    return lineup

# What FFmpeg can open: scheme://, also nested, and absolute paths.
_ADDRESS = re.compile(r"(?:[a-z][a-z0-9+.-]*:)*[/\\]", re.IGNORECASE)

def _has_address(lineup: dict) -> bool:
    """False when a provider sent only text, such as "Account expired", where the addresses belong."""
    return any(_ADDRESS.match(entry["url"]) or os.path.exists(entry["url"]) for entry in lineup.values())

_COAXIAL_QUIET: Optional[coaxial.Quiet] = None
_COAXIAL_SAID: list[tuple[str, str]] = []  # at the start, when there was no log yet
_COAXIAL_GONE = False  # this provider was removed there

def _downloads_wait(kind: str) -> bool:
    """With Coaxial, while somebody watches. Not when there is no lineup at all."""
    return _COAXIAL_QUIET is not None and bool(kind != "m3u" or UPSTREAM_LINEUP) and _COAXIAL_QUIET.waits()

def _resolve_provider_input(kind: str, refresh_failure=None, *, diagnostics=None):
    def validate(path):
        try:
            if kind == "m3u":
                lineup = load_m3u(str(path))
                if not _has_address(lineup): raise ValueError("Empty lineup")
                return lineup
            return EPGEngine._prepare_canonical_snapshot(path)
        except (ET.ParseError, OSError, ValueError) as exc:
            if kind == "xml":
                raise InputValidationError(exc) from None
            raise ValueError("Invalid provider input") from None
    return resolve_input(CFG, kind, APP_DATA_DIR, validate,
                         refresh_failure or (lambda message: log(message, "WARN", hud_silent=True)),
                         diagnostics=diagnostics, reuse_validated=True, wait=_downloads_wait(kind))


def _resolve_runtime_input(kind, refresh_failure, diagnostics=None):
    result = _resolve_provider_input(kind, refresh_failure, diagnostics=diagnostics)
    if isinstance(result, ValidatedInput):
        return result.path, result
    return result, None


def _load_resolved_lineup(path, parsed):
    if parsed is not None and parsed.path == path:
        lineup = parsed.current()
        if lineup is not None:
            return lineup
    return load_m3u(str(path))


def _report_catalog_counts(diagnostics, previous):
    # Compare only published totals, even when the generated M3U bytes did not change.
    counts = diagnostics.get('catalog_counts')
    if counts is None or counts == previous:
        return previous
    if any(counts):
        log(catalog_advisory(counts), "WARN")
    allowed = diagnostics.get('connections')
    if allowed and allowed < CFG.available_tuners:
        log(f"The provider allows {allowed} connection{'s' if allowed > 1 else ''}, and there are {CFG.available_tuners} tuners. "
            f"Set {'Connections on the page of Coaxial' if coaxial.used(CFG) else 'Tuners'} to {allowed}{'' if coaxial.used(CFG) else ' in Setup'}, or it can end a stream or block the account.", "WARN")
    return counts


def _load_initial_lineup():
    """Seed the normal refresh loop, including an offline or cached first load."""
    global _INITIAL_M3U_SNAPSHOT
    _INITIAL_M3U_SNAPSHOT = None
    if not has_lineup(CFG): return {}
    diagnostics = {}
    failures = []
    try:
        path, parsed = _resolve_runtime_input("m3u", failures.append, diagnostics)
        lineup = _load_resolved_lineup(path, parsed)
        if not lineup: raise ValueError("Selected Live TV input contains no usable channels")
    except (ValueError, OSError):
        path, lineup = None, {}
        failures.append("M3U input unavailable or empty — retrying on refresh")
    failure = False
    counts = None
    if failures:
        failure = _record_m3u_refresh_failure(failures[-1], False, diagnostics, bool(lineup))
        if coaxial.used(CFG):  # its page does not tell whether the password is another one now
            log("Coaxial: " + (coaxial.REFUSED if diagnostics.get("catalog_error") == "Authentication denied" else coaxial.VPN), "WARN")
    else:
        counts = _report_catalog_counts(diagnostics, None)
    _INITIAL_M3U_SNAPSHOT = (CFG, path, _source_file_signature(path) if path else None, failure, counts)
    return lineup


def get_current_program(channel_id: str, *, epg_channel_id: Optional[str] = None) -> dict:
    """Use a captured XMLTV identity for sessions; lineup IDs for non-session UI."""
    now = time.time()
    with _lineup_lock:
        cache_key = channel_id if epg_channel_id is None else ("xmltv", epg_channel_id)
        cached = _current_program_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

        programmes = tuple(CURRENT_EPG.get(channel_id, ()) if epg_channel_id is None
                           else _XMLTV_EPG.get(epg_channel_id, ()))
        result = _select_programme_at(programmes, now)
        boundaries = [
            float(programme.get("start", 0.0))
            for programme in programmes
            if float(programme.get("start", 0.0)) > now
        ]
        if result.get("stop", 0.0) > now:
            boundaries.append(float(result["stop"]))
        expiry = min(boundaries) if boundaries else now + 30.0
        if not result.get("title"):
            expiry = min(expiry, now + 30.0)
        _current_program_cache[cache_key] = (result, max(now + 0.1, expiry))
        return result

def get_lifecycle_program(
    channel_id: str, phase: str, *, when: Optional[float] = None,
    epg_channel_id: Optional[str] = None,
) -> dict:
    """Use the exact published interval for lifecycle titles as well as display."""
    observed = time.time() if when is None else float(when)
    with _lineup_lock:
        programmes = tuple(CURRENT_EPG.get(channel_id, ()) if epg_channel_id is None
                           else _XMLTV_EPG.get(epg_channel_id, ()))
        return _select_programme_at(programmes, observed)

def _stop_event_title(channel_id: str, stopped_at: float, session_elapsed: float,
                      current_title: str, *, epg_channel_id: Optional[str] = None) -> str:
    """Label only the final stop event; never shift admission or display time.

    Existing monotonic session age must exceed the age of the published stop
    boundary. A new session admitted at/after that boundary is not eligible.
    Missing guide/session evidence leaves the exact current title unchanged.
    """
    grace = CFG.epg_stop_title_grace_secs
    if grace <= 0 or session_elapsed <= 0:
        return current_title
    with _lineup_lock:
        programmes = tuple(CURRENT_EPG.get(channel_id, ()) if epg_channel_id is None
                           else _XMLTV_EPG.get(epg_channel_id, ()))
    boundaries = sorted({float(p.get("stop", 0.0)) for p in programmes
                         if 0 <= stopped_at - float(p.get("stop", 0.0)) <= grace
                         and stopped_at - float(p.get("stop", 0.0)) < session_elapsed}, reverse=True)
    for boundary in boundaries:
        previous = _select_programme_at(programmes, math.nextafter(boundary, -math.inf))
        if previous.get("stop") == boundary and previous.get("title"):
            return str(previous["title"])
    return current_title

def generate_and_write_xcstream_m3u() -> None:
    """Publish one deterministic playlist snapshot at a time."""
    if CFG.direct_enabled and not has_lineup(CFG):
        return
    with _M3U_GENERATION_LOCK:
        _generate_and_write_xcstream_m3u()

def _generate_and_write_xcstream_m3u() -> None:
    with _lineup_lock: lineup_snap = dict(UPSTREAM_LINEUP)
    _refresh_hdhomerun_projection(lineup_snap)
    
    m3u_host = get_public_host()
    epg_url = f"http://{m3u_host}:{CFG.dashboard_port}/epg.xml"
    if not has_guide(CFG) and _PLAYERS is not None:
        epg_url = f"http://{m3u_host}:{CFG.dashboard_port}/xmltv.php"  # the provider's own
    lines   = [f'#EXTM3U url-tvg="{epg_url}" x-tvg-url="{epg_url}"']

    for ch_id, d in lineup_snap.items():
        name = d.get("name", "Unknown")
        raw_attrs = d.get("raw_attrs", {})
        endpoint = f"/watch/{quote(str(ch_id), safe='')}"
        if _PLAYERS is not None:
            raw_attrs, endpoint = _PLAYERS.entry(ch_id, d, raw_attrs)
        if raw_attrs:
            attr_str = " ".join(f'{k}="{v}"' for k, v in raw_attrs.items())
            extinf   = f"#EXTINF:-1 {attr_str},{name}"
        else:
            tvg_id = d.get("tvg_id", "")
            logo   = d.get("logo", "")
            group  = d.get("group", "")
            number = "" if str(ch_id).startswith("xc-") else f' tvg-chno="{ch_id}"'
            extinf = f'#EXTINF:-1{number} tvg-id="{tvg_id}" tvg-name="{name}"'
            if group: extinf += f' group-title="{group}"'
            if logo: extinf += f' tvg-logo="{logo}"'
            extinf += f",{name}"
        lines.append(extinf)
        lines.append(f"http://{m3u_host}:{CFG.proxy_port}{endpoint}")

    content  = "\n".join(lines) + "\n"
    out_path = APP_DATA_DIR / "XCstream.m3u"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, tmp = tempfile.mkstemp(dir=out_path.parent, suffix=".m3u.tmp", text=True)
        with os.fdopen(fd, "w", encoding="utf-8") as tf: tf.write(content)
        os.replace(tmp, out_path)
        log(
            f"XCstream M3U compiled → {out_path}  ({len(lineup_snap)} channels)",
            "NOTE",
            hud_silent=True,
        )
    except Exception as exc:
        log(f"XCstream M3U write failed: {exc}", "FAIL")

# ══════════════════════════════════════════════════════════════════════════════
#  TRANSCODING PROFILE
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class TranscodeProfile:
    enabled:  bool
    accel:    str
    vcodec:   str
    bitrate:  str
    preset:   str
    scale_w:  int
    scale_h:  int
    enc_args: list
    ten_bit:  bool = False
    quality_mode: bool = False
    encoding_control: str = "bitrate"
    quality_preset: str = ""

    @property
    def rate_label(self) -> str:
        return (
            f"{self.quality_preset.title()} quality"
            if self.quality_mode and self.quality_preset else
            "quality mode" if self.quality_mode else self.bitrate
        )

    @property
    def resolution_label(self) -> str:
        if self.scale_w == 0 and self.scale_h == 0:
            return "native res"
        return f"{self.scale_w or 'source'}×{self.scale_h or 'source'}"

    @property
    def label(self) -> str:
        if not self.enabled: return "disabled"
        depth = "10-bit" if self.ten_bit else "8-bit"
        return f"{self.vcodec} {depth} {self.resolution_label} @ {self.rate_label}"

    @property
    def short_label(self) -> str:
        return f"⚡ {self.label}" if self.enabled else ""

def validate_transcode_profile(config: Optional[Config] = None) -> TranscodeProfile:
    config = CFG if config is None else config
    _disabled = TranscodeProfile(
        enabled=False, accel=HWAccel.NONE, vcodec="", bitrate="",
        preset="", scale_w=0, scale_h=0, enc_args=[]
    )
    codec  = config.transcode_codec.lower().strip()
    if codec == "avc": codec = "h264"
    if codec in ("h.265", "h265"): codec = "hevc"
    if codec not in ("h264", "hevc"):
        log(f"Unsupported transcode_codec={config.transcode_codec!r} — forcing H.264", "WARN", hud_silent=True)
        codec = "h264"
    width  = config.transcode_width
    height = config.transcode_height
    br     = config.transcode_bitrate
    preset = config.transcode_preset
    ten_bit = bool(config.transcode_ten_bit)
    if codec == "h264" and ten_bit:
        ten_bit = False
        config.transcode_ten_bit = False
        log("10-bit H.264 requested — forcing 8-bit for mobile/Apple TV decoder compatibility", "WARN", hud_silent=True)
    if not config.transcode_enabled: return _disabled

    accel  = HWAccel.resolve(config.hw_accel, config.runtime_ffmpeg_path, codec)
    enc_args = HWAccel.build_transcode_enc_args(
        accel,
        codec,
        width,
        height,
        br,
        preset,
        ten_bit,
        config.videotoolbox_encoding_control,
        config.videotoolbox_quality,
    )
    try: vcodec = enc_args[enc_args.index("-c:v") + 1]
    except (ValueError, IndexError): vcodec = "unknown"

    def _run_test(test_enc_args: list, test_accel: str) -> bool:
        cmd = [
            config.runtime_ffmpeg_path, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=25",
            *test_enc_args,
            "-an", "-t", "1", "-f", "null", "-",
        ]
        proc: Optional[subprocess.Popen] = None
        try:
            proc = _spawn_ffmpeg_process(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            proc.wait(timeout=20)
            return proc.returncode == 0
        except subprocess.TimeoutExpired:
            try:
                if (
                    os.name != "nt"
                    and hasattr(os, "killpg")
                    and hasattr(os, "getpgid")
                ):
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except (OSError, AttributeError):
                try: proc.kill()
                except OSError: pass
            try: proc.wait(timeout=2)
            except subprocess.TimeoutExpired: pass
            return False
        except Exception:
            if proc is not None:
                try: proc.kill(); proc.wait(timeout=2)
                except Exception: pass
            return False

    if _run_test(enc_args, accel):
        return TranscodeProfile(
            enabled=True, accel=accel, vcodec=vcodec, bitrate=br,
            preset=preset, scale_w=width, scale_h=height, enc_args=enc_args,
            ten_bit=ten_bit, quality_mode="-q:v" in enc_args,
            encoding_control=("quality" if "-q:v" in enc_args else "bitrate"),
            quality_preset=(
                config.videotoolbox_quality if "-q:v" in enc_args else ""
            ),
        )

    log(f"Transcoding validation failed for {vcodec} ({HWAccel.label(accel, codec)}) — retrying with software encode", "WARN", hud_silent=True)
    sw_enc_args = HWAccel.build_transcode_enc_args(
        HWAccel.NONE, codec, width, height, br, preset, ten_bit,
    )
    sw_vcodec = "libx265" if (codec.lower() in ("h265", "hevc")) else "libx264"
    if _run_test(sw_enc_args, HWAccel.NONE):
        return TranscodeProfile(
            enabled=True, accel=HWAccel.NONE, vcodec=sw_vcodec, bitrate=br,
            preset=preset, scale_w=width, scale_h=height, enc_args=sw_enc_args,
            ten_bit=ten_bit,
        )

    raise ValueError(
        "Video transcoding failed validation for the requested output, including "
        "the software encoder. Pass-through was not substituted. "
        "Adjust the transcoding settings or explicitly disable video transcoding."
    )

def _encoder_identity(cmd: list, accel: str, role: str) -> dict:
    """Bounded reporting only; a selected encoder is not GPU measurement."""
    encoder = cmd[cmd.index("-c:v") + 1] if "-c:v" in cmd else "unknown"
    allowed = "-allow_sw" in cmd and cmd[cmd.index("-allow_sw") + 1] == "1"
    return {
        "role": role, "resolved_accelerator": accel, "encoder": encoder,
        "software_fallback_allowed": allowed,
        "software_selected": (None if allowed else encoder in ("libx264", "libx265")),
        "hardware_verified": False,
    }


# The picture and every audio track that has sound, in the source's order. By default FFmpeg
# takes one. "u" leaves out a track that is only announced: with it the output would not start.
# One that falls silent later may hold back the others for a second, instead of ten.
_SOURCE_TRACKS = ["-map", "0:v:0?", "-map", "0:a:u:?", "-max_interleave_delta", "1000000"]

@dataclass(frozen=True)
class AudioOutput:
    requested: str
    codec: str
    bitrate: str = ""
    reason: str = ""
    source_codec: str = ""
    sample_tag: str = ""

    @property
    def copied(self) -> bool:
        return self.codec == "copy"

    @property
    def args(self) -> list[str]:
        tag_args = ["-tag:a", self.sample_tag] if self.sample_tag else []
        if self.copied:
            return ["-c:a", "copy", *tag_args]
        # Encoded audio follows the qualified live media clock,
        # filling or trimming discontinuities before the common output offset
        # is applied. Source-copy paths remain bit-for-bit untouched.
        return [
            "-af", "aresample=async=1000:first_pts=0",
            "-c:a", self.codec,
            "-b:a", self.bitrate,
            *tag_args,
        ]

    @property
    def label(self) -> str:
        names = {"aac": "AAC", "ac3": "AC-3", "eac3": "E-AC-3"}
        if self.copied:
            return "Stream Copy"
        return f"{names.get(self.codec, self.codec.upper())} {self.bitrate}"

_SLATE_AUDIO_NAMES: dict[str, str] = {
    "aac": "AAC",
    "ac3": "AC-3",
    "eac3": "E-AC-3",
}

def _normalize_audio_codec_name(value: str) -> str:
    key = re.sub(r"[^a-z0-9]", "", str(value).strip().lower())
    return {
        "aac": "aac",
        "ac3": "ac3",
        "eac3": "eac3",
    }.get(key, key)

def _audio_encoder_available(codec: str, ffmpeg_path: Optional[str] = None) -> bool:
    if codec == "copy":
        return True
    tool = ffmpeg_path or CFG.runtime_ffmpeg_path
    return bool(re.search(rf"(?m)^\s*A\S*\s+{re.escape(codec)}\s", HWAccel._all_encoders(tool)))

def resolve_audio_output(
    output_format: str,
    *,
    for_slate: bool = False,
    observed_codec: str = "",
    validate_encoder: bool = False,
    settings: Optional[SessionSettings] = None,
) -> AudioOutput:
    """Resolve the intrinsic MPEG-TS Stream Copy audio policy.

    Normal source audio is always copied.
    A generated Slate cannot copy synthetic audio, so it follows the last
    observed copy-compatible codec where possible and otherwise uses AAC.
    """
    config = settings or CFG
    requested = "copy"
    codec = requested
    reason = ""
    source_codec = _normalize_audio_codec_name(observed_codec)
    sample_tag = ""

    if requested == "copy" and for_slate:
        codec = source_codec if source_codec in _SLATE_AUDIO_NAMES else "aac"
        reason = (
            f"synthetic Slate matched observed {_SLATE_AUDIO_NAMES[source_codec]}"
            if source_codec in _SLATE_AUDIO_NAMES else
            "synthetic Slate cannot copy audio; using AAC"
        )

    if validate_encoder and codec != "copy" and not _audio_encoder_available(codec, config.runtime_ffmpeg_path):
        if codec != "aac" and _audio_encoder_available("aac", config.runtime_ffmpeg_path):
            reason = f"{codec} encoder unavailable; using AAC"
            codec = "aac"
            sample_tag = ""
        else:
            raise RuntimeError(f"required audio encoder unavailable: {codec}")

    return AudioOutput(
        requested=requested,
        codec=codec,
        bitrate="" if codec == "copy" else "128k",
        reason=reason,
        source_codec=source_codec,
        sample_tag=sample_tag,
    )


def resolve_session_audio_output(
    output_format: str,
    upstream_url: str,
    settings: Optional[SessionSettings] = None,
) -> AudioOutput:
    """Resolve one immutable audio policy for an entire tuner session."""
    return resolve_audio_output("ts", settings=settings)

def wait_for_file_settle(path: str, stable_secs: float = 3.0, poll_interval: float = 0.5, max_wait: float = 180.0) -> bool:
    deadline = time.monotonic() + max_wait
    stable_since: Optional[float] = None
    last_size = -1; last_mtime = -1.0

    while time.monotonic() < deadline:
        try:
            st = os.stat(path)
            sz, mt = st.st_size, st.st_mtime
        except PermissionError:
            if APP.wait(poll_interval):
                return False
            continue
        except OSError:
            stable_since = None
            last_size, last_mtime = -1, -1.0
            if APP.wait(poll_interval):
                return False
            continue
            
        now = time.monotonic()
        if sz != last_size or mt != last_mtime:
            last_size, last_mtime = sz, mt
            stable_since = now
        elif stable_since is not None and (now - stable_since) >= stable_secs:
            return True
        if APP.wait(poll_interval):
            return False
    return False

def _source_file_signature(path: Path) -> Optional[tuple[str, int, int, int]]:
    """Identity-aware signature for atomic replacements and older restores."""
    try:
        stat = path.stat()
        return (
            str(path.expanduser().resolve()),
            int(getattr(stat, "st_ino", 0)),
            int(stat.st_size),
            int(stat.st_mtime_ns),
        )
    except OSError:
        return None

_XMLTV_RECENT_FAILURE = (
    "XMLTV update failed — NOW AIRING may be stale or unavailable; "
    "streaming unaffected"
)
_XMLTV_RECENT_RESTORED = "XMLTV update restored — NOW AIRING refreshed"

def _record_xmltv_refresh_failure(detail: str, episode_active: bool) -> bool:
    """Keep every failure detail on disk; project one warning per episode."""
    if episode_active:
        log(detail, "WARN", hud_silent=True)
    else:
        log(detail, "WARN", display_msg=_XMLTV_RECENT_FAILURE)
    return True

def _record_xmltv_refresh_restored(episode_active: bool) -> bool:
    """Close one XMLTV failure episode on Recent Events without a disk record."""
    if episode_active and _state is not None:
        _state.append_log(
            _XMLTV_RECENT_RESTORED,
            "INFO",
            queue_it=False,
        )
    return False

def _record_m3u_refresh_failure(detail, episode_active, diagnostics=None, has_previous=True):
    """Report a changed provider condition once; keep legacy M3U disk detail."""
    reason = (diagnostics or {}).get('catalog_error')
    action = "keeping previous lineup" if has_previous else "retrying on refresh"
    if reason:
        warning = f"Xtream Codes: {reason} — {action}"
        if warning != episode_active:
            log(warning, "WARN")
        return warning
    if episode_active:
        log(detail, "WARN", hud_silent=True)
    else:
        log(detail, "WARN", display_msg="M3U update failed — " + action)
    return True

def _record_m3u_refresh_restored(episode_active: bool | str) -> bool:
    if episode_active and _state is not None:
        _state.append_log("M3U update restored — lineup refreshed", "INFO", queue_it=False)
    return False

_PUBLISHED_XMLTV = b""
_XMLTV_CHANNEL_CORRECTION_SIGNATURE = None

class EPGEngine:
    @staticmethod
    def parse_time(ts_str: str) -> float:
        """Parse XMLTV timestamps for the private, read-only display index."""
        value = str(ts_str or "").strip()
        try:
            value = re.sub(r"\s*([+-]\d{4})$", r" \1", value)
            return datetime.strptime(value, "%Y%m%d%H%M%S %z").timestamp()
        except Exception:
            try:
                return datetime.strptime(
                    value[:14],
                    "%Y%m%d%H%M%S",
                ).replace(tzinfo=timezone.utc).timestamp()
            except Exception:
                return 0.0

    @staticmethod
    def pick_title_elem(elem, tag: str):
        """Prefer English XMLTV display text, then the first non-empty value."""
        candidates = elem.findall(tag)
        if not candidates:
            return None
        for candidate in candidates:
            if (
                candidate.get("lang", "").lower().startswith("en")
                and candidate.text
                and candidate.text.strip()
            ):
                return candidate
        for candidate in candidates:
            if candidate.text and candidate.text.strip():
                return candidate
        return candidates[0]

    @staticmethod
    def _programme_metadata(elem, order: int) -> dict:
        title = EPGEngine.pick_title_elem(elem, "title")
        subtitle = EPGEngine.pick_title_elem(elem, "sub-title")
        text = (title.text or "").strip() if title is not None else ""
        sub = (subtitle.text or "").strip() if subtitle is not None else ""
        return {"start": EPGEngine.parse_time(elem.get("start", "")),
                "stop": EPGEngine.parse_time(elem.get("stop", "")),
                "title": f"{text}: {sub}" if sub and sub.lower() != text.lower() else text,
                "live": elem.find("live") is not None, "order": order}

    @staticmethod
    def _canonical_guide(source: Path, *, on_skip=None, on_channel=None) -> tuple[bytes, dict]:
        """Resolve overlapping intervals with the existing display precedence.

        Rank original programmes, not their clipped fragments. Adjacent pieces
        merge only when they belong to the very same original programme.
        No event is extended beyond its published interval.
        """
        deadline = time.monotonic() + max(1.0, CFG.epg_parse_deadline)
        def check() -> None:
            check_input_cancelled()
            if APP.shutdown_event.is_set():
                raise InterruptedError("shutdown requested")
            if time.monotonic() > deadline:
                raise TimeoutError("XMLTV canonicalization deadline exceeded")
        with source.open('rb') as stream:
            root = ET.parse(CheckedInputReader(stream)).getroot()
        if root.tag != "tv":
            raise ValueError("XMLTV root must be tv")
        channel_elements = root.findall("channel")
        # IDs remain exact, case-sensitive associations. In particular, never
        # trim a padded ID onto another channel or rewrite programme references.
        def metadata_key(elem):
            return (elem.tag, tuple(sorted(elem.attrib.items())),
                    (elem.text or "").strip(), tuple(metadata_key(c) for c in elem))

        accepted = {}
        conflicted = set()
        for elem in channel_elements:
            check()
            channel = elem.get("id", "")
            reason = ""
            if not channel.strip() or channel != channel.strip():
                reason = "invalid channel ID"
            elif channel not in accepted:
                accepted[channel] = deepcopy(elem)
            else:
                kept = accepted[channel]
                conflict = metadata_key(kept) != metadata_key(elem)
                if conflict:
                    conflicted.add(channel)
                    # The ID is usable, but conflicting descriptive metadata is
                    # not authoritative. Keep only metadata shared by every
                    # declaration; never pick a conflicting name/logo as truth.
                    kept.attrib = {k: v for k, v in kept.attrib.items()
                                   if elem.get(k) == v}
                    if (kept.text or "").strip() != (elem.text or "").strip():
                        kept.text = None
                    shared = {metadata_key(child) for child in elem}
                    kept[:] = [child for child in kept if metadata_key(child) in shared]
                reason = "conflicting duplicate metadata" if conflict else "duplicate channel ID"
            if reason and on_channel is not None:
                # Provider IDs/metadata can contain secrets. Use an opaque
                # fingerprint for bounded diagnostic examples, never raw text.
                on_channel(reason, hashlib.sha256(ET.tostring(elem)).hexdigest())
        if not accepted:
            raise ValueError("XMLTV channel identities are invalid or duplicated")
        declared = set(accepted)
        names = {}
        for elem in accepted.values():
            if elem.get('id') in conflicted and elem.find('display-name') is None:
                ET.SubElement(elem, 'display-name').text = elem.get('id')
            name = EPGEngine.pick_title_elem(elem, "display-name")
            names[elem.get("id")] = ((name.text or "").strip()
                                     if name is not None else "")

        def required_time(value: str) -> bool:
            # parse_time's display fallback deliberately tolerates suffixes;
            # publication must reject malformed offsets rather than assume UTC.
            value = value.strip()
            if not re.fullmatch(r"\d{14}(?:\s*[+-]\d{4})?", value):
                return False
            try:
                value = re.sub(r"\s*([+-]\d{4})$", r" \1", value)
                datetime.strptime(value, "%Y%m%d%H%M%S %z" if " " in value else "%Y%m%d%H%M%S")
                return True
            except ValueError:
                return False

        groups: dict = {}
        for order, elem in enumerate(root.findall("programme")):
            check()
            channel = elem.get("channel", "")
            meta = EPGEngine._programme_metadata(elem, order)
            reason = ""
            if channel not in declared:
                reason = "invalid channel reference"
            elif not required_time(elem.get("start", "")):
                reason = "missing or malformed start timestamp"
            elif not required_time(elem.get("stop", "")):
                reason = "missing or malformed stop timestamp"
            elif not 0 < meta["start"] < meta["stop"]:
                reason = "invalid interval"
            if reason:
                if on_skip is not None:
                    on_skip(names.get(channel) or channel or "Unknown channel",
                            meta["title"] or "Unknown program", reason)
                continue
            groups.setdefault(channel, []).append((meta, elem))
        if not groups:
            raise ValueError("XMLTV snapshot has no usable programmes")
        normalized = ET.Element(root.tag, dict(root.attrib))
        emitted = set()
        for elem in root:
            check()
            if elem.tag == "channel":
                channel = elem.get("id", "")
                if channel in accepted and channel not in emitted:
                    normalized.append(accepted[channel])
                    emitted.add(channel)
            elif elem.tag != "programme":
                normalized.append(deepcopy(elem))
        timeline: dict = {}
        for channel in sorted(groups):
            check()
            entries = groups[channel]
            boundaries: dict = {}
            for i, (meta, _) in enumerate(entries):
                check_input_cancelled()
                boundaries.setdefault(meta["start"], [[], []])[0].append(i)
                boundaries.setdefault(meta["stop"], [[], []])[1].append(i)
            active: set = set()
            segments: list = []
            points = sorted(boundaries)
            for start, stop in zip(points, points[1:]):
                check()
                additions, removals = boundaries[start]
                active.difference_update(removals)
                active.update(additions)
                if not active:
                    continue
                winner = max(active, key=lambda i: _programme_rank(entries[i][0]))
                if segments and segments[-1][2] == winner and segments[-1][1] == start:
                    segments[-1][1] = stop
                else:
                    segments.append([start, stop, winner])
            for start, stop, winner in segments:
                check_input_cancelled()
                original, elem = entries[winner]
                fragment = deepcopy(elem)
                for key, value in (("start", start), ("stop", stop)):
                    fragment.set(key, datetime.fromtimestamp(value, timezone.utc).strftime("%Y%m%d%H%M%S +0000"))
                normalized.append(fragment)
                timeline.setdefault(channel, []).append({**original, "start": start, "stop": stop})
        payload = ET.tostring(normalized, encoding="utf-8", xml_declaration=True)
        check_input_cancelled()
        # Validate the complete serialized representation before publication.
        previous: dict = {}
        for elem in ET.fromstring(payload).findall("programme"):
            check()
            channel = elem.get("channel")
            meta = EPGEngine._programme_metadata(elem, 0)
            if (channel not in declared or meta["start"] >= meta["stop"]
                    or meta["start"] < previous.get(channel, 0)):
                raise ValueError("Canonical XMLTV failed timeline validation")
            previous[channel] = meta["stop"]
        return payload, timeline

    @staticmethod
    def _prepare_canonical_snapshot(source: Path):
        """Validate and collect bounded diagnostics without publishing or logging."""
        skipped = 0
        channel_counts = {"invalid channel ID": 0, "duplicate channel ID": 0,
                          "conflicting duplicate metadata": 0}
        channel_examples = []
        skip_examples = []
        def record_channel(reason: str, fingerprint: str) -> None:
            channel_counts[reason] += 1
            if len(channel_examples) < 20:
                channel_examples.append(f"EPG CHANNEL: {reason} (declaration {fingerprint[:12]})")
        def record_skip(channel: str, title: str, reason: str) -> None:
            nonlocal skipped
            skipped += 1
            # Bound both the number and length of provider-controlled warnings.
            # Details are disk-only; publish a single Recent Events summary.
            if skipped <= 20:
                def label(value: str) -> str:
                    return " ".join("".join(c if c.isprintable() else " "
                                            for c in value).split())[:160]
                skip_examples.append(f"EPG SKIP: {label(channel)} — {label(title)} — {reason}")
        payload, timeline = EPGEngine._canonical_guide(
            source, on_skip=record_skip, on_channel=record_channel)
        invalid_channels = channel_counts["invalid channel ID"]
        conflicts = channel_counts["conflicting duplicate metadata"]
        duplicates = channel_counts["duplicate channel ID"] + conflicts
        counts = (duplicates, conflicts, invalid_channels, skipped)
        return payload, timeline, counts, channel_examples, skip_examples

    @staticmethod
    def _publish_canonical_snapshot(source: Path, destination: Path, prepared=None) -> int:
        """Commit the validated guide and its correction state together."""
        global _PUBLISHED_XMLTV, CURRENT_EPG, _XMLTV_EPG, _XMLTV_CHANNEL_CORRECTION_SIGNATURE
        if prepared is None:
            prepared = EPGEngine._prepare_canonical_snapshot(source)
        else:
            # A reused guide was validated before the file-settling wait.
            check_input_cancelled()
            if APP.shutdown_event.is_set():
                raise InterruptedError("shutdown requested")
        payload, timeline, counts, channel_examples, skip_examples = prepared
        duplicates, conflicts, invalid_channels, skipped = counts
        correction_signature = counts if any(counts) else None
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=destination.parent,
            suffix=".xml.tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as dst:
                dst.write(payload)
                dst.flush()
                os.fsync(dst.fileno())
            with _lineup_lock:
                display = {key: timeline.get(str(value.get("tvg_id") or key).strip(), [])
                           for key, value in UPSTREAM_LINEUP.items()}
                os.replace(tmp_path, destination)
                _PUBLISHED_XMLTV = payload
                CURRENT_EPG = display
                _XMLTV_EPG = timeline
                _current_program_cache.clear()
                report_channels = (correction_signature is not None and
                                   correction_signature != _XMLTV_CHANNEL_CORRECTION_SIGNATURE)
                _XMLTV_CHANNEL_CORRECTION_SIGNATURE = correction_signature
            if report_channels and (duplicates or invalid_channels):
                for example in channel_examples:
                    log(example, "WARN", hud_silent=True)
                summary = (f"EPG updated — {duplicates} channel declarations consolidated, "
                           f"{invalid_channels} skipped ({conflicts} metadata conflicts)")
                log(summary, "WARN", hud_silent=True)
            if report_channels and skipped:
                for example in skip_examples:
                    log(example, "WARN", hud_silent=True)
                log(f"EPG updated — {skipped} invalid programs skipped", "WARN", hud_silent=True)
            if report_channels:
                log(f"EPG updated — {duplicates} consolidated ({conflicts} conflicts), "
                    f"{invalid_channels} channels and {skipped} programs skipped",
                    "WARN", disk_silent=True)
            return len(payload)
        except Exception:
            try: os.close(fd)
            except OSError: pass
            try: tmp_path.unlink(missing_ok=True)
            except OSError: pass
            raise

    @staticmethod
    def _refresh_display_index(snapshot: Path) -> int:
        """Build NOW AIRING state without ever writing to the XMLTV snapshot.

        The parsed result is committed atomically only after a complete,
        successful pass. A malformed or slow guide therefore cannot replace
        the last known-good display index and cannot affect EPG publication.
        """
        global CURRENT_EPG, _XMLTV_EPG

        now = time.time()
        deadline = time.monotonic() + max(1.0, CFG.epg_parse_deadline)
        new_epg: dict = {}
        parsed = 0

        for _event, elem in ET.iterparse(snapshot, events=("end",)):
            if APP.shutdown_event.is_set():
                raise InterruptedError("shutdown requested")
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"display index exceeded {CFG.epg_parse_deadline:.0f}s"
                )
            if elem.tag != "programme":
                # Child title elements must remain intact until their parent
                # programme closes. Top-level channel elements can be released.
                if elem.tag == "channel":
                    elem.clear()
                continue

            xml_id = elem.attrib.get("channel", "")
            # Keep guide identities even when removed from the current lineup:
            # an admitted session may still own one of these timelines.
            if xml_id:
                start = EPGEngine.parse_time(elem.attrib.get("start", ""))
                stop = EPGEngine.parse_time(elem.attrib.get("stop", ""))
                # Retain just-ended entries for stop-log presentation only.
                # All active/start/NOW AIRING selection still uses exact time.
                if start > 0.0 and stop > start and stop >= now - CFG.epg_stop_title_grace_secs:
                    title_elem = EPGEngine.pick_title_elem(elem, "title")
                    subtitle_elem = EPGEngine.pick_title_elem(elem, "sub-title")
                    if title_elem is not None and title_elem.text:
                        title = title_elem.text.strip()
                        subtitle = (
                            subtitle_elem.text.strip()
                            if subtitle_elem is not None and subtitle_elem.text
                            else ""
                        )
                        display_title = (
                            f"{title}: {subtitle}"
                            if subtitle and subtitle.lower() != title.lower()
                            else title
                        )
                        programme = {
                            "start": start,
                            "stop": stop,
                            "title": display_title,
                            "live": elem.find("live") is not None,
                            "order": parsed,
                        }
                        new_epg.setdefault(xml_id, []).append(programme)
                        parsed += 1
            elem.clear()

        for programmes in new_epg.values():
            programmes.sort(key=lambda item: item["start"])

        with _lineup_lock:
            _XMLTV_EPG = new_epg
            CURRENT_EPG = {key: new_epg.get(str(value.get("tvg_id") or key).strip(), [])
                           for key, value in UPSTREAM_LINEUP.items()}
            _current_program_cache.clear()
        return parsed

    @staticmethod
    def refresh_cache_loop() -> None:
        global UPSTREAM_LINEUP, _INITIAL_M3U_SNAPSHOT
        startup = _INITIAL_M3U_SNAPSHOT
        _INITIAL_M3U_SNAPSHOT = None
        if startup is not None and startup[0] is not CFG:
            startup = None
        last_m3u_signature: Optional[tuple[str, int, int, int]] = startup[2] if startup is not None else None
        last_xml_signature: Optional[tuple[str, int, int, int]] = None
        display_index_signature: Optional[tuple[str, int, int, int]] = None
        xmltv_failure_active = False
        m3u_failure_active = startup[3] if startup else False
        catalog_counts = startup[4] if startup else None
        xmltv_recovery_pending = False
        backup_worker = None

        def refresh_backups(pool, lineup):
            from xcstream.input_sources import input_check_scope
            try:
                with input_check_scope(APP.shutdown_event):
                    pool.refresh(lineup, load_m3u, lambda msg: log(msg, 'WARN'),
                                 backup_warning=lambda msg, recent: log(
                                     msg, 'WARN', hud_silent=not recent, display_msg=recent))
            except InputCheckCancelled:
                return

        while not APP.shutdown_event.is_set():
            m3u_updated = False
            m3u_fetch_failed = False
            parsed_m3u = None
            diagnostics = {}
            xml_fetch_failed = False
            def m3u_failure(detail):
                nonlocal m3u_failure_active, m3u_fetch_failed
                m3u_fetch_failed = True
                m3u_failure_active = _record_m3u_refresh_failure(
                    detail, m3u_failure_active, diagnostics, bool(UPSTREAM_LINEUP))
            def xml_failure(detail):
                nonlocal xmltv_failure_active, xmltv_recovery_pending, xml_fetch_failed
                xml_fetch_failed = True
                xmltv_recovery_pending = False
                xmltv_failure_active = _record_xmltv_refresh_failure(detail, xmltv_failure_active)
            try:
                if startup is not None:
                    # Use the startup snapshot once. The next scheduled cycle
                    # refreshes normally; Guide loading is not delayed.
                    m3u_path = startup[1]
                    startup = None
                else:
                    m3u_path, parsed_m3u = _resolve_runtime_input("m3u", m3u_failure, diagnostics)
                signature = _source_file_signature(m3u_path) if m3u_path is not None else None
                if signature is not None:
                    with _lineup_lock:
                        lineup_is_empty = not UPSTREAM_LINEUP
                    should_reload = (
                        signature != last_m3u_signature
                        and (
                            last_m3u_signature is not None
                            or lineup_is_empty
                        )
                    )
                    if should_reload:
                        if not wait_for_file_settle(str(m3u_path), CFG.file_settle_secs, CFG.file_settle_poll, CFG.file_settle_max_wait):
                            m3u_failure(f"M3U settle timeout ({CFG.file_settle_max_wait:.0f}s) — will retry next cycle")
                        else:
                            stable_signature = _source_file_signature(m3u_path)
                            new_lineup = _load_resolved_lineup(m3u_path, parsed_m3u)
                            if new_lineup:
                                if _PLAYERS is not None: new_lineup = _PLAYERS.refresh(m3u_path, new_lineup)
                                with _lineup_lock:
                                    old_count = len(UPSTREAM_LINEUP)
                                    UPSTREAM_LINEUP = new_lineup
                                    if _PLAYERS is not None: _PLAYERS.use()
                                delta = len(new_lineup) - old_count
                                delta_str = f"+{delta}" if delta > 0 else str(delta) if delta < 0 else "±0"
                                log(
                                    f"M3U reloaded — {len(new_lineup)} ch ({delta_str} vs {old_count})",
                                    "INFO",
                                    hud_silent=not bool(delta),
                                    display_msg=f"LINEUP CHANGED — {len(new_lineup)} channels ({delta_str})",
                                )
                                generate_and_write_xcstream_m3u()
                                m3u_updated = True
                                last_m3u_signature = stable_signature
                            else:
                                m3u_failure("M3U changed but parsed empty — keeping previous lineup")
                                last_m3u_signature = stable_signature
                    elif last_m3u_signature is None:
                        # Startup already loaded this exact file.
                        last_m3u_signature = signature
                    if not m3u_fetch_failed and (m3u_updated or diagnostics.get('authenticated')):
                        catalog_counts = _report_catalog_counts(diagnostics, catalog_counts)
                        m3u_failure_active = _record_m3u_refresh_restored(m3u_failure_active)
                elif m3u_path is not None:
                    m3u_failure("M3U input unavailable — keeping previous lineup")
            except Exception as exc: m3u_failure(f"M3U reload error: {exc}")
            finally:
                parsed_m3u = None  # Release unused channels before Guide processing and the poll wait.

            pool = getattr(_state, 'native_pool', None)
            if pool is not None and (backup_worker is None or not backup_worker.is_alive()):
                # Do not hold up the Guide or service startup on five remote inputs.
                backup_worker = APP.start_worker('backup-sources',
                    lambda p=pool, lineup=UPSTREAM_LINEUP: refresh_backups(p, lineup))

            try:
                if not has_guide(CFG):
                    with _lineup_lock:
                        CURRENT_EPG.clear()
                        _XMLTV_EPG.clear()
                        _current_program_cache.clear()
                    last_xml_signature = display_index_signature = None
                    xmltv_failure_active = False
                    if APP.wait(CFG.epg_poll_interval):
                        break
                    continue
                xml_path, parsed_xml = _resolve_runtime_input("xml", xml_failure)
                if not xml_path.exists():
                    parsed_xml = None
                    xmltv_recovery_pending = False
                    xmltv_failure_active = _record_xmltv_refresh_failure(
                        f"EPG XML not found at {xml_path} — EPG disabled",
                        xmltv_failure_active,
                    )
                    if APP.wait(CFG.epg_poll_interval):
                        break
                    continue

                xml_signature = _source_file_signature(xml_path)
                if (
                    xml_signature is not None
                    and xml_signature != last_xml_signature
                ):
                    if not wait_for_file_settle(
                        str(xml_path),
                        CFG.file_settle_secs,
                        CFG.file_settle_poll,
                        CFG.file_settle_max_wait,
                    ):
                        parsed_xml = None
                        xmltv_failure_active = _record_xmltv_refresh_failure(
                            f"XML settle timeout ({CFG.file_settle_max_wait:.0f}s) — "
                            "preserving previous snapshot",
                            xmltv_failure_active,
                        )
                        if APP.wait(CFG.epg_poll_interval):
                            break
                        continue

                    try:
                        stable_signature = _source_file_signature(xml_path)
                        out_path = APP_DATA_DIR / "XCstream.xml"
                        # A changed file or an uncertain identity requires fresh validation.
                        parsed_xml = (parsed_xml.current() if parsed_xml is not None
                                      and stable_signature is not None else None)
                        copied = EPGEngine._publish_canonical_snapshot(xml_path, out_path, parsed_xml)
                        xmltv_recovery_pending = not xml_fetch_failed
                        last_xml_signature = stable_signature
                        log(
                            f"EPG snapshot updated → {out_path} "
                            f"({copied // 1024} KB canonical XMLTV)",
                            "NOTE",
                            hud_silent=True,
                        )
                    except Exception as exc:
                        xmltv_recovery_pending = False
                        xmltv_failure_active = _record_xmltv_refresh_failure(
                            f"EPG snapshot update failed — preserving previous snapshot: {exc}",
                            xmltv_failure_active,
                        )

                parsed_xml = None  # Drop unused guide data before independent NOW AIRING indexing.
                out_path = APP_DATA_DIR / "XCstream.xml"
                if (
                    out_path.exists()
                    and (
                        m3u_updated
                        or display_index_signature != last_xml_signature
                    )
                ):
                    try:
                        parsed = EPGEngine._refresh_display_index(out_path)
                        display_index_signature = last_xml_signature
                        log(
                            f"NOW AIRING index refreshed — {parsed} future/current programs",
                            "NOTE",
                            hud_silent=True,
                        )
                        if xmltv_recovery_pending:
                            xmltv_failure_active = _record_xmltv_refresh_restored(xmltv_failure_active)
                            xmltv_recovery_pending = False
                    except InterruptedError:
                        break
                    except Exception as exc:
                        xmltv_failure_active = _record_xmltv_refresh_failure(
                            "NOW AIRING index refresh failed — published XMLTV "
                            f"remains intact; preserving previous display data: {exc}",
                            xmltv_failure_active,
                        )

            except Exception as exc:
                xmltv_recovery_pending = False
                xmltv_failure_active = _record_xmltv_refresh_failure(
                    f"XML reload error: {exc}",
                    xmltv_failure_active,
                )
            finally:
                parsed_xml = None
            if APP.wait(CFG.epg_poll_interval):
                break

# ══════════════════════════════════════════════════════════════════════════════
#  CORE STATE & DATA MODEL
# ══════════════════════════════════════════════════════════════════════════════

class StreamState(str, Enum):
    """FFmpeg process lifecycle, deliberately separate from HUD health state."""
    IDLE = "IDLE"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    TERMINATING = "TERMINATING"

def _completed_event() -> threading.Event:
    event = threading.Event()
    event.set()
    return event

@dataclass(frozen=True)
class RecoveryTicket:
    """Immutable ownership claim for one asynchronous tuner recovery."""

    tuner_id: str
    session_gen: int
    writer_gen: int
    token: int
    settings: SessionSettings


@dataclass(frozen=True)
class TSPublicationOwnership:
    """Detached control objects owned by one session-public TS writer."""

    session_gen: int
    stop_event: threading.Event
    public_queue: queue.Queue
    thread: Optional[threading.Thread]
    continuity_proc: Optional[subprocess.Popen]
    reentry_observer: Optional[PrivateTSReentryObserver]
    bridge_worker: Optional[TSCoverageWorker]

@dataclass
class TunerSession:
    tuner_id:    str
    buffer_file: Path
    settings: Optional[SessionSettings] = field(default=None, repr=False)

    channel_id   : str = ""
    channel_name : str = ""
    upstream_url : str = ""
    direct_source: Optional[StreamSource] = field(default=None, repr=False)
    native_route: Optional[failover.NativeRoute] = field(default=None, repr=False)
    dispatch_link: Optional[DispatchLink] = field(default=None, repr=False)
    playing: Optional[object] = field(default=None, repr=False)  # players.Playing of a tuner without an engine
    pass_through_named: bool = False
    stream_mark: str = ""  # what is on the channel, for Players.current(): pass_through_named and this are of players.py
    reader_at: Optional[int] = None  # how far the reader is in the ring
    had_picture: bool = False  # in this session
    source_pause: float = 0.0  # and the longest one of the provider, and how many tracks it has
    source_tracks: int = 0
    source_apart: float = 0.0  # between whole pictures
    source_path: str = ""  # what all of this is about: a backup is another one
    long_look: bool = False  # FFmpeg has to look at it for longer the next time
    watch_reopens: int = 0  # how often _SourceWatch asked for it since the source last played
    quick_reopens: int = 0  # how many tries are left, see Engine._reopen_ended()
    status       : str = "IDLE"
    lifecycle    : StreamState = StreamState.IDLE
    ffmpeg_proc  : Optional[subprocess.Popen] = field(default=None, repr=False)
    encoder_identity: dict = field(default_factory=dict, repr=False)
    bridge_encoder_identity: dict = field(default_factory=dict, repr=False)
    ffmpeg_stderr_fatal: bool = False
    resolved_audio_output: Optional[AudioOutput] = field(default=None, repr=False)
    matched_slate_profile: Optional[SlateProfile] = field(default=None, repr=False)
    active_slate_profile: Optional[SlateProfile] = field(default=None, repr=False)
    slate_provenance: Optional[tuple] = field(default=None, repr=False)
    profile_probe_clean: bool = False
    profile_first_writer_gen: int = 0
    # Bounded diagnostic copy of replacement upstream bytes, never Slate/ring bytes.
    upstream_profile_sample: Optional[bytearray] = field(default=None, repr=False)
    last_size   : int            = 0
    stall_count : int            = 0
    stall_since : Optional[float] = None

    secured      : bool            = False
    # Session history, not producer readiness; only real upstream commits set it.
    ever_secured_upstream: bool = False

    last_vcodec    : str   = "---"
    last_acodec    : str   = "---"
    audio_tracks   : int   = 1  # presentation only
    map_started_at : float = 0.0

    writer_gen         : int   = 0
    session_gen        : int   = 0
    outage_count       : int   = 0
    codec_strikes      : int   = 0
    codec_retry_at     : float = 0.0
    respawn_after      : float = 0.0
    respawn_session_gen: int   = 0
    respawn_writer_gen : int   = 0
    respawn_mode       : str   = "UPSTREAM"
    source_return_after: float = 0.0
    return_to_slate_on_failure: bool = False

    session_start       : float = 0.0
    stream_bps          : float = 0.0
    validator_dead_air  : bool  = False
    validator           : Optional[StreamValidator] = field(default=None, repr=False)
    output_format       : str   = "ts"
    buffer_bytes        : int   = 0
    validator_commit_count: int = 0
    validator_last_commit: float = 0.0
    validator_last_progress: float = 0.0
    validator_progress_out_us: int = 0
    # Monotonic output time survives producer replacements within this client
    # session, then resets at final stop/new admission.
    timeline_next_us: int = 0
    timeline_offset_us: int = 0
    ffmpeg_media_health: str = ""
    ffmpeg_media_health_at: float = 0.0
    validator_fault     : str = ""
    validator_fault_at  : float = 0.0
    writer_bytes_total  : int = 0
    watchdog_committed_bytes: int = 0
    writer_last_commit  : float = 0.0
    client_heartbeat    : float = 0.0
    media_heartbeat     : float = 0.0
    cleanup_scheduled   : bool = False
    recovery_sequence   : int = 0
    active_recovery_token: int = 0
    backend_mode        : str = "UPSTREAM"
    recovery_pending    : bool = False
    recovery_fault_at   : float = 0.0
    recovery_reason     : str = ""
    recovery_log_origin : str = field(default="", repr=False)
    last_recovery_secs  : float = 0.0
    session_recovery_seconds: float = 0.0
    session_recoveries: int = 0
    session_absorbed: int = 0
    # Presentation only: an established containment episode survives internal
    # source probes. Engine decisions continue to use status/backend_mode.
    slate_since: Optional[float] = None
    slate_vcodec: str = "---"
    slate_acodec: str = "---"
    slate_bps: float = 0.0
    # Presentation-only recovery synchronization. Watchdog/recovery authority
    # continues to consume ``status`` directly; this latch only prevents a
    # stale TUNING label after committed upstream recovery has been recorded.
    recovery_display_streaming: bool = False
    storage_generation  : int = 0
    stall_writer_gen    : int = 0
    lifecycle_start_title: str = ""
    lifecycle_start_title_until: float = 0.0
    # Presentation only: resolved at admission, never rebound by lineup reload.
    epg_channel_id: str = ""
    # Presentation-only accounting. This is set only after an established
    # downstream response ends because of a proven XCstream-side delivery
    # exception; provider/backend recovery attempts are deliberately excluded.
    downstream_drop_recorded: bool = False
    # Observation only. Existing timeline/recovery fields remain the
    # media authority until a later approved phase proves equivalence.
    continuity_clock: OutputClock = field(default_factory=OutputClock, repr=False)
    # Existing MPEG-TS continuity ownership; observational evidence alone
    # never authorizes recovery.
    continuity_bridge_active: bool = False
    continuity_bridge_announced: bool = False
    continuity_fallback_rejoin: bool = False
    continuity_bridge_attempted_writer_gen: int = 0
    # Session-owned continuous-TS publication.  The queue and public writer
    # survive an upstream producer recycle so a continuity producer can keep
    # the one client-facing ring advancing behind the existing watchdog.
    ts_public_queue: queue.Queue = field(
        default_factory=lambda: queue.Queue(maxsize=128),
        repr=False,
    )
    ts_public_stop: threading.Event = field(default_factory=threading.Event, repr=False)
    ts_public_thread: Optional[threading.Thread] = field(default=None, repr=False)
    ts_public_retry_after: float = 0.0
    ts_public_mode: str = "LIVE"
    ts_continuity_proc: Optional[subprocess.Popen] = field(default=None, repr=False)
    ts_continuity_token: int = 0
    ts_upstream_bytes_total: int = 0
    ts_continuity_bytes_total: int = 0
    ts_rejoin_skip_until: int = 0
    ts_continuity_profile: Optional[ContinuityProfile] = field(default=None, repr=False)
    ts_reentry_observer: Optional[PrivateTSReentryObserver] = field(default=None, repr=False)
    ts_bridge_worker: Optional[TSCoverageWorker] = field(default=None, repr=False)
    ts_bridge_video: Optional[FrontierEstimate] = field(default=None, repr=False)
    ts_bridge_audio: Optional[FrontierEstimate] = field(default=None, repr=False)
    ts_handoff: Optional[TSContinuityStreamAdapter] = field(default=None, repr=False)
    ts_timeline: Optional[PublicationTimeline] = field(default=None, repr=False)
    ts_pending_input: Optional[tuple] = field(default=None, repr=False)
    lock : threading.RLock = field(default_factory=threading.RLock, repr=False)
    termination_lock    : threading.Lock = field(default_factory=threading.Lock, repr=False)
    writer_wrap_event    : threading.Event = field(default_factory=threading.Event, repr=False)
    writer_restart_event : threading.Event = field(default_factory=threading.Event, repr=False)
    writer_done_event    : threading.Event = field(default_factory=threading.Event, repr=False)
    stderr_done_event    : threading.Event = field(default_factory=_completed_event, repr=False)

    def update_heartbeat(self, kind: str = "client") -> bool:
        """Atomically update one active monotonic clock without conflating them."""
        now = time.monotonic()
        with self.lock:
            if self.lifecycle not in (StreamState.STARTING, StreamState.RUNNING):
                return False
            if kind == "media":
                self.media_heartbeat = now
            else:
                self.client_heartbeat = now
            return True

# A source that was open for so many seconds is opened again at once when it ends. So it is asked for at
# most this often, whatever it does.
PLAYED_OUT_AFTER = 10.0
QUICK_REOPENS = 3
WRAP_WAIT = 2.0  # seconds, see Engine._wait_for_reader()

# A tuner with this status plays a movie, an episode or catch-up. It has no engine, so
# the Watchdog and recovery leave it alone; its lifecycle stays IDLE.
PASS_THROUGH = "PASS"

def _take_pass_through(name: str) -> Optional[TunerSession]:
    """Admit a tuner without an engine, or None when all are in use."""
    if APP.shutdown_event.is_set(): return None
    with _state.lock:
        for i in range(1, CFG.available_tuners + 1):
            t = _state.tuners[f"T{i}"]
            with t.lock:
                if t.status == "IDLE" and t.lifecycle == StreamState.IDLE:
                    t.status, t.channel_name, t.session_start = PASS_THROUGH, str(name), time.monotonic()
                    t.playing = getattr(name, "playing", None)
                    _state.sessions_total += 1
                    break
        else:
            return None
    return t  # announced by _rename_pass_through(), when its title is known

def _give_pass_through(t: TunerSession) -> None:
    with t.lock:
        if t.status != PASS_THROUGH: return  # shutdown took it
        name, t.channel_name, t.session_start, t.playing, t.pass_through_named, t.status = t.channel_name, "", 0.0, None, False, "IDLE"
    log(f"{t.tuner_id}: {name}  STOPPED", "INFO")

def _rename_pass_through(t: TunerSession, name: str) -> None:
    with t.lock:
        if t.status != PASS_THROUGH: return
        first = not t.pass_through_named
        t.channel_name, t.pass_through_named = str(name), True
    if first: log(f"{t.tuner_id}: {name}  STARTED", "INFO")

def _audio_label(t: TunerSession) -> str:
    """AAC, or AAC+1 with a second track."""
    return t.last_acodec + (f"+{t.audio_tracks - 1}" if t.audio_tracks > 1 and t.last_acodec != "---" else "")

def _tuner_is_free() -> bool:
    with _state.lock:
        return any(t.status == "IDLE" and t.lifecycle == StreamState.IDLE for t in _state.tuners.values())

class EmulatorState:
    def __init__(self, buffer_dir: Path, available_tuners: int) -> None:
        self.lock = threading.Lock()
        self.native_pool = None
        self.dispatcharr = None
        self.tuners: dict[str, TunerSession] = {
            f"T{i}": TunerSession(tuner_id=f"T{i}", buffer_file=buffer_dir / f"T{i}.ts")
            for i in range(1, available_tuners + 1)
        }
        self.log_history:    list[dict] = []
        self._recent_event_order = 0
        self._slate_events: dict[str, dict] = {}  # At most one current session per tuner.
        self.sessions_total: int        = 0
        self.total_backend_faults: int  = 0
        self.total_downstream_drops: int = 0
        self.total_absorbed: int        = 0
        self.total_recoveries: int      = 0
        self.total_recovery_seconds: float = 0.0
        self.active_stalls:  int        = 0

    @property
    def total_drops(self) -> int:
        """Established downstream sessions XCstream unexpectedly lost."""
        return self.total_downstream_drops

    @total_drops.setter
    def total_drops(self, value: int) -> None:
        self.total_downstream_drops = int(value)

    def append_log(
        self,
        msg: str,
        level: str = "INFO",
        queue_it: bool = True,
        display_msg: Optional[str] = None,
        recent_key: Optional[tuple] = None,
        acquisition: Optional[tuple] = None,
        absorbed: Optional[tuple] = None,
    ) -> None:
        level = _event_level_tag(level)
        clean_msg = redact_sensitive_text(strip_ansi(msg))
        clean_display = redact_sensitive_text(strip_ansi(display_msg)) if display_msg is not None else clean_msg
        event_time = time.time()
        ts_short = datetime.fromtimestamp(event_time).strftime("%H:%M:%S")
        entry     = {
            "ts": ts_short,
            "_event_time": event_time,
            "level": level,
            "msg": clean_msg,
            "display_msg": clean_display,
        }
        with self.lock:
            self._recent_event_order += 1
            entry['_event_order'] = self._recent_event_order
            if acquisition is not None:
                self._present_acquisition(entry, acquisition)
            elif absorbed is not None:
                self._present_absorbed(entry, absorbed)
            elif recent_key is not None:
                # Bounded by the existing presentation cache; no worker or
                # timer. The configured inactivity period starts a new episode.
                key = hashlib.sha256(repr(recent_key).encode("utf-8")).digest()
                now = time.monotonic()
                attempts = 1
                for index in range(len(self.log_history) - 1, -1, -1):
                    previous = self.log_history[index]
                    if previous.get("_retry_key") == key:
                        if (CFG.recent_events_consolidation and previous.get('_retry_enabled', True)
                                and now - previous["_retry_at"] <= CFG.event_consolidation_minutes * 60):
                            attempts = previous["_attempts"] + 1
                            del self.log_history[index]
                        break
                entry.update(_retry_key=key, _retry_at=now, _attempts=attempts,
                             _retry_enabled=CFG.recent_events_consolidation)
                if attempts > 1:
                    head, peer, tail = clean_display.rpartition(" (player ")
                    entry["display_msg"] = (f"{head} · {attempts} attempts{peer}{tail}" if peer
                                            else f"{clean_display} · {attempts} attempts")
            if acquisition is None:
                self.log_history.append(entry)
            # Full wall-clock timestamps include the date; the serialized
            # update order breaks exact ties. Sort before retention and before
            # either interface selects its visible rows.
            self.log_history.sort(key=lambda row: (
                row.get('_event_time', float('-inf')), row.get('_event_order', 0)))
            # Keep the presentation cache large enough for the maximum Web
            # choice without turning either row control into a retention or
            # disk-logging setting.
            limit = _RECENT_EVENTS_PRESENTATION_CAPACITY
            if len(self.log_history) > limit: del self.log_history[:-limit]
        if queue_it:
            LOG_QUEUE.put((level, clean_msg, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

    def end_absorbed_episode(self, owner: tuple) -> None:
        """Close presentation bursts, including for disk-only Slate events."""
        with self.lock:
            for index, row in enumerate(self.log_history):
                if row.get('_absorbed_key', ())[:2] == owner:
                    self.log_history[index] = dict(row, _absorbed_closed=True)

    def _present_absorbed(self, entry: dict, event: tuple) -> None:
        """Consolidate only retained, uninterrupted bursts; caller holds lock."""
        key, prefix, elapsed = event
        now = time.monotonic()
        count, total = 1, elapsed
        for index in range(len(self.log_history) - 1, -1, -1):
            previous = self.log_history[index]
            if previous.get('_absorbed_key', ())[:2] != key[:2]:
                continue
            if (CFG.recent_events_consolidation and previous['_absorbed_key'] == key
                    and not previous.get('_absorbed_closed')
                    and now - previous['_absorbed_at'] <= CFG.event_consolidation_minutes * 60):
                count += previous['_absorbed_count']
                total += previous['_absorbed_seconds']
                del self.log_history[index]
            break
        entry.update(_absorbed_key=key, _absorbed_at=now,
                     _absorbed_count=count, _absorbed_seconds=total,
                     _absorbed_closed=not CFG.recent_events_consolidation)
        if count > 1:
            prefix = redact_sensitive_text(strip_ansi(prefix))
            entry['display_msg'] = (
                f'{prefix}  ABSORBED ×{count} — {total:.1f}s total; no restart')

    def _present_acquisition(self, entry: dict, event: tuple) -> None:
        """Presentation only, under self.lock; never acquire a tuner lock here.

        Updates replace a retained row before chronological ordering. Bounded
        per-tuner outage state suppresses repeated Slate events even after eviction.
        Tuner fields are read only as a display fence, never lifecycle authority.
        """
        tid, session_gen, writer_gen, stage, prefix, detail = event
        key = (tid, session_gen)
        index = next((i for i, row in enumerate(self.log_history)
                      if row.get('_acquisition') == key), None)
        tuner = self.tuners.get(tid)
        current = tuner is not None and tuner.session_gen == session_gen
        if stage == 'STARTING':
            if index is None and current:
                self._slate_events.pop(tid, None)
                entry.update(_acquisition=key, _stage=stage,
                             _prefix=redact_sensitive_text(strip_ansi(prefix)),
                             _transport=detail)
                self.log_history.append(entry)
            return
        outage = self._slate_events.get(tid)
        if outage is not None and outage['session'] != session_gen:
            outage = None
        if (outage is None and stage == 'BUFFERED' and current and index is not None
                and self.log_history[index]['_stage'] != 'READY'
                and (tuner.recovery_pending or tuner.session_recoveries
                     or writer_gen != tuner.profile_first_writer_gen)
                and tuner.writer_gen == writer_gen):
            outage = dict(session=session_gen, active=False, waiting_first=True,
                          transport=self.log_history[index]['_transport'])
            self._slate_events[tid] = outage
        if stage in ('SLATE', 'RECOVERED') or (outage and outage['waiting_first']):
            if (not current or tuner.writer_gen != writer_gen or tuner.cleanup_scheduled
                    or tuner.status in ('IDLE', 'DEAD')
                    or tuner.lifecycle not in (StreamState.STARTING, StreamState.RUNNING)):
                return
            if stage == 'SLATE':
                if not tuner.secured or tuner.backend_mode != 'SLATE':
                    return
                established, transport = detail
                if outage is None:
                    outage = dict(session=session_gen, active=False,
                                  waiting_first=not established, transport=transport)
                    self._slate_events[tid] = outage
                if outage['active']:
                    return
                outage['active'] = True
                outage.pop('buffer_writer', None)
                entry['display_msg'] = (
                    f'{redact_sensitive_text(strip_ansi(prefix))}  OUTAGE — SLATE ACTIVATED')
                if not established:
                    if index is not None and self.log_history[index]['_stage'] not in ('READY', 'UNAVAILABLE'):
                        self.log_history[index] = dict(self.log_history[index], **entry, _stage='UNAVAILABLE')
                else:
                    self.log_history.append(entry)
                return
            if stage == 'RECOVERED':
                if outage is not None:
                    outage['active'] = False
                    if outage['waiting_first'] and outage.get('buffer_writer') == writer_gen:
                        outage['suffix'] = redact_sensitive_text(strip_ansi(detail or ''))
                if outage is None or not outage['waiting_first']:
                    self.log_history.append(entry)
                return
            if (tuner.backend_mode != 'UPSTREAM' or not tuner.secured
                    or tuner.status != 'STREAMING'):
                return
            if stage == 'BUFFERED':
                outage.update(active=False, buffer_writer=writer_gen, buffered_kb=detail, suffix='')
            elif (stage == 'READY' and outage.get('buffer_writer') == writer_gen
                  and not tuner.recovery_pending):
                entry['display_msg'] = (
                    f"{redact_sensitive_text(strip_ansi(prefix))}  READY — {outage['transport']} · "
                    f"{redact_sensitive_text(strip_ansi(str(detail)))} · {outage['buffered_kb']} KB buffered · Recovered"
                    f"{outage['suffix']}")
                if index is not None:
                    self.log_history[index] = dict(self.log_history[index], **entry, _stage='READY')
                outage['waiting_first'] = False
            return
        if index is None:
            return
        previous = self.log_history[index]
        if previous['_stage'] in ('READY', 'CLOSED', 'UNAVAILABLE'):
            return
        if (not current or tuner.writer_gen != writer_gen
                or writer_gen != tuner.profile_first_writer_gen
                or tuner.lifecycle not in (StreamState.STARTING, StreamState.RUNNING)
                or tuner.status != 'STREAMING'
                or not tuner.secured or tuner.cleanup_scheduled or tuner.backend_mode != 'UPSTREAM'
                or tuner.recovery_pending or tuner.session_recoveries
                or tuner.session_absorbed or tuner.continuity_bridge_attempted_writer_gen):
            self.log_history[index] = dict(previous, _stage='CLOSED')
            return
        if stage == 'BUFFERED' and previous['_stage'] == 'STARTING':
            details = f'BUFFERED — {detail} KB'
            entry['_buffered_kb'] = detail
        elif stage == 'READY' and previous['_stage'] == 'BUFFERED':
            codecs = redact_sensitive_text(strip_ansi(str(detail)))
            details = (f"READY — {previous['_transport']} · {codecs} · "
                       f"{previous['_buffered_kb']} KB buffered")
        else:
            return
        self.log_history[index] = {
            **previous, **entry, '_stage': stage,
            'display_msg': f"{previous['_prefix']}  {details}",
        }

def _recovery_log_route(t: TunerSession) -> str:
    """Identify the route for logging only, without retaining upstream URLs."""
    if t.native_route is not None:
        return t.native_route.backup_name
    if t.dispatch_link is not None and t.direct_source is not None:
        return t.direct_source.source_id
    return ""


def _record_backend_fault(
    t: TunerSession,
    reason: str,
    now: Optional[float] = None,
    *,
    expected_session_gen: Optional[int] = None,
    expected_writer_gen: Optional[int] = None,
    recovery_token: Optional[int] = None,
) -> bool:
    """Count an engine-side fault without claiming the downstream lost continuity."""
    observed_at = time.monotonic() if now is None else now
    with t.lock:
        if (
            (expected_session_gen is not None and t.session_gen != expected_session_gen)
            or (expected_writer_gen is not None and t.writer_gen != expected_writer_gen)
            or (
                recovery_token is not None
                and t.active_recovery_token != recovery_token
            )
            or (
                expected_session_gen is not None
                and t.status in ("IDLE", "DEAD")
            )
        ):
            return False
        if not t.recovery_pending:
            t.recovery_pending = True
            t.recovery_fault_at = observed_at
            t.recovery_reason = reason
            t.recovery_log_origin = _recovery_log_route(t)
        t.recovery_display_streaming = False
    with _state.lock:
        _state.total_backend_faults += 1
    return True

def _record_downstream_drop(
    t: TunerSession,
    reason: str,
    *,
    expected_session_gen: int,
) -> bool:
    """Count one proven XCstream-side loss of an established client stream.

    This counter has no media or recovery authority. Client disconnects,
    shutdown, ordinary stops, provider/backend faults, absorbed stalls, and
    successful recoveries never call this boundary.
    """
    with t.lock:
        if (
            APP.shutdown_event.is_set()
            or t.session_gen != expected_session_gen
            or t.downstream_drop_recorded
        ):
            return False
        t.downstream_drop_recorded = True
    with _state.lock:
        _state.total_downstream_drops += 1
    try:
        log(
            f"{_lp(t.tuner_id, t)}  DOWNSTREAM DROP — {reason}",
            "FAIL",
            hud_silent=True,
        )
    except Exception:
        pass
    return True

def _log_slate_activation(tid, t, session_gen, writer_gen):
    prefix = _lp(tid, t)
    with t.lock:
        owner = t.slate_provenance
        if (APP.shutdown_event.is_set() or t.session_gen != session_gen or t.writer_gen != writer_gen
                or t.status in ('IDLE', 'DEAD') or t.cleanup_scheduled
                or t.backend_mode != 'SLATE' or not t.secured
                or owner is None or owner[:2] != (session_gen, writer_gen)):
            return
        label = SLATE_KINDS[owner[2]]
        if owner[3]:
            label += f' — {owner[3]}'
        established = t.ever_secured_upstream
        transport = output_mode_description(t.output_format)
    log(f'{prefix}  SLATE ACTIVE → {label}', 'INFO', hud_silent=True,
        absorbed_end=(tid, session_gen),
        acquisition=(tid, session_gen, writer_gen, 'SLATE', prefix, (established, transport)))


def _record_recovery(t: TunerSession, mechanism: str, *,
                     expected_session_gen: Optional[int] = None,
                     expected_writer_gen: Optional[int] = None) -> bool:
    """Close and time one pending fault after committed live output is healthy."""
    now = time.monotonic()
    with t.lock:
        if ((expected_session_gen is not None and t.session_gen != expected_session_gen)
                or (expected_writer_gen is not None and t.writer_gen != expected_writer_gen)
                or t.status in ("IDLE", "DEAD")):
            return False
        if t.backend_mode != "UPSTREAM":
            return False
        pending = t.recovery_pending
        started = t.recovery_fault_at
        reason = t.recovery_reason or "backend fault"
        elapsed = max(0.0, now - started) if started > 0 else 0.0
        event_owner = (t.tuner_id, t.session_gen)
        event_writer = t.writer_gen
        # Compare the committed route with the first fault, not intermediate probes.
        route = _recovery_log_route(t)
        method = ""
        if route != t.recovery_log_origin:
            if t.native_route is not None:
                method = route or "Primary"
            elif route:
                method = "Dispatcharr"
        t.recovery_log_origin = ""
        t.recovery_pending = False
        t.recovery_fault_at = 0.0
        t.recovery_reason = ""
        t.last_recovery_secs = elapsed
        t.slate_since = None
        if pending:
            t.session_recovery_seconds += elapsed
            t.recovery_display_streaming = True
            t.session_recoveries += 1
    if not pending:
        return False
    with _state.lock:
        _state.total_recoveries += 1
        _state.total_recovery_seconds += elapsed
    prefix = _lp(t.tuner_id, t)
    suffix = f" ({method} Failover)" if method else ""
    diagnostics = f"{reason}; {mechanism}"
    if method:
        diagnostics += f" — {method} Failover"
    log(
        f"{prefix}  RECOVERED — committed live output resumed "
        f"after {elapsed:.1f}s ({diagnostics})",
        "INFO",
        display_msg=f"{prefix}  RECOVERED — {elapsed:.1f}s; pipeline restored{suffix}",
        absorbed_end=event_owner,
        acquisition=(*event_owner, event_writer, 'RECOVERED', prefix, suffix),
    )
    return True

def _record_absorbed_stall(
    t: TunerSession,
    mechanism: str,
    now: Optional[float] = None,
) -> bool:
    """Clear one soft stall only when no FFmpeg intervention owns the episode."""
    resumed_at = time.monotonic() if now is None else now
    with t.lock:
        if (
            t.status != "STALLED" or
            t.recovery_pending or
            t.cleanup_scheduled or
            t.backend_mode != "UPSTREAM" or
            t.stall_writer_gen != t.writer_gen or
            t.continuity_bridge_active or
            t.ts_public_mode != "LIVE"
        ):
            return False
        started_at = t.stall_since
        elapsed = max(0.0, resumed_at - started_at) if started_at else 0.0
        t.status = "STREAMING"
        t.stall_since = None
        t.stall_writer_gen = 0
        t.session_absorbed += 1
        event_owner = (t.tuner_id, t.session_gen, t.writer_gen, t.channel_id, t.epg_channel_id)
    with _state.lock:
        if _state.active_stalls > 0:
            _state.active_stalls -= 1
        _state.total_absorbed += 1
    prefix = _lp(t.tuner_id, t)
    programme = get_current_program(event_owner[3], epg_channel_id=event_owner[4])
    event_key = event_owner + tuple(programme.get(field, '') for field in ('title', 'start', 'stop'))
    log(
        f"{prefix}  ABSORBED — committed live output resumed "
        f"after {elapsed:.1f}s ({mechanism}; downstream pipe remained open; "
        "FFmpeg continued)",
        "INFO",
        display_msg=(
            f"{prefix}  ABSORBED — {elapsed:.1f}s; no restart"
        ),
        absorbed=(event_key, prefix, elapsed),
    )
    return True

def _total_recovery_seconds() -> float:
    """Return exact elapsed time from completed RECOVERED events only."""
    if _state is None:
        return 0.0
    with _state.lock:
        return float(_state.total_recovery_seconds)

def _format_hhmmss(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"

def _format_recovery_summary(count: int, seconds: float) -> str:
    """Compact the existing recovery count and accumulated time for display."""
    recoveries = max(0, int(count))
    if recoveries == 0:
        return "0"
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        duration = f"{hours}h {minutes}m {secs}s"
    elif minutes:
        duration = f"{minutes}m {secs}s"
    else:
        duration = f"{secs}s"
    return f"{recoveries} ({duration})"


# ══════════════════════════════════════════════════════════════════════════════
#  UTILITY FUNCTIONS
# ══════════════════════════════════════════════════════════════════════════════

def _lp(tid: str, t: TunerSession, phase: str = "") -> str:
    channel = t.channel_name or "Unknown"
    programme = ""
    if (
        phase == "start"
        and t.lifecycle_start_title
        and time.time() < t.lifecycle_start_title_until
    ):
        programme = t.lifecycle_start_title
    else:
        programme = get_current_program(t.channel_id, epg_channel_id=t.epg_channel_id).get("title", "")
    if programme and programme != channel:
        return f"{tid}: {channel} — {programme}"
    return f"{tid}: {channel}"

def _no_tuner_log_message(
    channel_id: str,
    channel_name: str,
    occupied: int,
    capacity: int,
    peer_ip: str,
) -> str:
    """Format one concise admission-denial record without affecting allocation."""
    channel = " ".join(str(channel_name).split()) or str(channel_id)
    programme = ""
    try:
        current = get_current_program(channel_id)
        now = time.time()
        if (
            float(current.get("start", 0.0)) <= now
            < float(current.get("stop", 0.0))
        ):
            programme = " ".join(str(current.get("title", "")).split())
    except Exception:
        # XMLTV is optional context. A lookup failure must never interfere
        # with admission denial or add a second denial-related log record.
        programme = ""
    unusable_titles = {
        "unknown",
        "no programme data",
        "n/a",
        *_EPG_PLACEHOLDER_TITLES,
    }
    if programme.casefold() in unusable_titles:
        programme = ""
    label = (
        f"{channel} — {programme}"
        if programme and programme != channel else
        channel
    )
    peer = " ".join(str(peer_ip).split())
    return (
        f"{label} refused: {'the only tuner is' if capacity == 1 else f'all {capacity} tuners are'}"
        f" in use (player {peer})"
    )




def _log_validator_detail(
    tuner_id: str,
    tuner: TunerSession,
    message: str,
) -> None:
    """Gate verbose Validator disk telemetry without gating Validator work."""
    if CFG.verbose_diagnostics:
        log(
            f"{_lp(tuner_id, tuner)}  VALIDATOR — {message}",
            "NOTE",
            hud_silent=True,
        )

def _format_uptime() -> str:
    if DAEMON_START_TIME is None: return ""
    total_s = int((datetime.now() - DAEMON_START_TIME).total_seconds())
    d, rem = divmod(total_s, 86400); h, rem = divmod(rem, 3600); m = rem // 60
    if d: return f"{d}d {h}h {m}m"
    if h: return f"{h}h {m}m"
    return f"{m}m"

def get_buffer_dir_mb() -> float:
    if _state is None: return 0.0
    with _state.lock:
        total = sum(max(0, int(t.buffer_bytes)) for t in _state.tuners.values())
    return total / 1_048_576

def system_health() -> str:
    if _state is None: return "GREEN"
    with _state.lock:
        statuses = [_operator_tuner_status(t.status, t.recovery_display_streaming, t.slate_since)
                    for t in _state.tuners.values()]
    if any(s == "OUTAGE" for s in statuses): return "RED"
    if "STALLED" in statuses:
        return "YELLOW"
    return "GREEN"

def get_gpu_display_state() -> tuple:
    """Green means an active accelerator encoder path, not verified GPU use.

    Read only the owned process and its launched encoder identity. Neither an
    OUTAGE label nor a selected transcode profile proves active accelerator work.
    Gray retains the resolved backend when idle, including pass-through.
    """
    accelerators = (HWAccel.VIDEOTOOLBOX, HWAccel.QSV, HWAccel.AMF, HWAccel.NVENC)
    tuners = []
    if _state is not None:
        with _state.lock:
            tuners = list(_state.tuners.values())
    for tuner in tuners:
        with tuner.lock:
            producers = (
                (tuner.ffmpeg_proc, dict(tuner.encoder_identity)),
                (tuner.ts_continuity_proc, dict(tuner.bridge_encoder_identity)),
            )
        for process, identity in producers:
            accel = identity.get("resolved_accelerator")
            if (process is None or accel not in accelerators
                    or identity.get("encoder") not in (f"h264_{accel}", f"hevc_{accel}")):
                continue
            try:
                if process.poll() is None:
                    return True, True, accel
            except Exception:
                # Missing process information must not claim active work.
                pass
    profile = TRANSCODE_PROFILE
    available = profile.accel if profile is not None and profile.enabled else RESOLVED_HW_ACCEL
    if available in accelerators:
        return True, False, available
    return False, False, HWAccel.NONE

def _gpu_backend_label(accel: str) -> str:
    return HWAccel.label(accel)

def _active_encoder_status(t: TunerSession) -> dict:
    """Call under the tuner lock. Launched recipe identity, not a GPU probe."""
    return {
        "producer": dict(t.encoder_identity) if t.ffmpeg_proc is not None else None,
        "strict_bridge": dict(t.bridge_encoder_identity) if t.ts_continuity_proc is not None else None,
    }

def _active_encoder_report() -> list[dict]:
    if _state is None:
        return []
    with _state.lock:
        tuners = list(_state.tuners.values())
    report = []
    for tuner in tuners:
        with tuner.lock:
            identities = _active_encoder_status(tuner)
            for identity in identities.values():
                if identity:
                    report.append({"tuner": tuner.tuner_id, **identity})
    return report

def probe_stream_details(fp: Path, timeout: Optional[float] = None) -> dict:
    """Return the first runtime video/audio stream description from *fp*.

    The observer treats an actively-written transport stream as an imperfect
    diagnostic source: any probe failure is returned as an empty result and is
    never allowed to interrupt the producer or client connection.
    """
    try:
        min_bytes = min(
            CFG.ffprobe_min_bytes,
            max(32 * 1024, CFG.validator_min_growth_bytes),
        )
        if not fp.exists() or fp.stat().st_size < min_bytes: return {}
    except Exception: return {}
    try:
        cmd = [
            CFG.runtime_ffprobe_path, "-v", "quiet",
            "-read_intervals", "%+#512",
            "-show_packets",
            "-show_entries",
            "stream=index,codec_type,codec_name,profile,level,pix_fmt,width,height,"
            "avg_frame_rate,r_frame_rate,time_base,codec_tag_string,sample_aspect_ratio,has_b_frames,"
            "bits_per_raw_sample,color_range,color_primaries,color_transfer,color_space,"
            "sample_fmt,sample_rate,channels,channel_layout,initial_padding:"
            "stream_tags=language:"
            "format=start_time,duration:packet=stream_index,pts_time,dts_time",
            "-of", "json", str(fp),
        ]
        out = subprocess.check_output(
            cmd,
            stdin=subprocess.DEVNULL,
            timeout=timeout or 4.0,
        )
        payload = json.loads(out)
        video: dict = {}
        audio: dict = {}
        for s in payload.get("streams", []):
            ct = s.get("codec_type")
            if ct == "video" and not video: video = dict(s)
            elif ct == "audio" and not audio: audio = dict(s)
        video["decoder_config_fingerprint"] = video_fingerprint(video) if video else ""
        audio["decoder_config_fingerprint"] = audio_fingerprint(audio) if audio else ""
        container = str((payload.get("format", {}) or {}).get("format_name", ""))
        return {
            "video": video,
            "audio": audio,
            "audio_tracks": sum(s.get("codec_type") == "audio" for s in payload.get("streams", [])),
            "format": payload.get("format", {}),
            "packets": payload.get("packets", []),
            "mux_fingerprint": mux_fingerprint(
                container=container,
                video_hash=str(video.get("decoder_config_fingerprint", "")),
                audio_hash=str(audio.get("decoder_config_fingerprint", "")),
            ),
        }
    except Exception: return {}


def _probe_acquisition_details(t: TunerSession, session: int, generation: int,
                               path: Path, timeout: float) -> dict:
    """Probe only this upstream generation after a startup replacement.

    The delivery ring intentionally retains earlier Slate. A bounded diagnostic
    sample avoids qualifying that fallback as the recovered provider's profile.
    No probing or file I/O occurs under the tuner lock.
    """
    with t.lock:
        if (t.session_gen != session or t.writer_gen != generation
                or t.backend_mode != 'UPSTREAM' or not t.secured
                or t.cleanup_scheduled or t.status in ('IDLE', 'DEAD')):
            return {}
        clean = t.profile_probe_clean
        sample = bytes(t.upstream_profile_sample or b'') if not clean else None
    if clean:
        with _buffer_reader(path) as admitted:
            return probe_stream_details(path, timeout=timeout) if admitted else {}
    if not sample:
        return {}
    try:
        with tempfile.TemporaryDirectory(prefix='xcstream-profile-') as directory:
            target = Path(directory) / 'upstream.ts'
            target.write_bytes(sample)
            return probe_stream_details(target, timeout=timeout)
    except OSError:
        return {}  # Diagnostic failure never owns delivery or recovery.


def _measure_av_drift_ms(details: dict) -> Optional[float]:
    """Measure bounded A/V packet-clock skew without decoding the media."""
    video = details.get("video", {})
    audio = details.get("audio", {})
    try:
        video_index = int(video["index"])
        audio_index = int(audio["index"])
    except (KeyError, TypeError, ValueError):
        return None

    clocks: dict[int, list[float]] = {video_index: [], audio_index: []}
    for packet in details.get("packets", []):
        if not isinstance(packet, dict):
            continue
        try:
            stream_index = int(packet.get("stream_index"))
            timestamp = float(packet.get("pts_time", packet.get("dts_time")))
        except (TypeError, ValueError):
            continue
        if stream_index in clocks and math.isfinite(timestamp):
            clocks[stream_index].append(timestamp)

    video_clock = clocks[video_index]
    audio_clock = clocks[audio_index]
    if len(video_clock) < 2 or len(audio_clock) < 2:
        return None
    head_skew = min(video_clock) - min(audio_clock)
    tail_skew = max(video_clock) - max(audio_clock)
    return max(abs(head_skew), abs(tail_skew)) * 1000.0

def _start_codec_probe(tid: str, t: TunerSession, session: int, generation: int,
                       settings: SessionSettings) -> None:
    """One acquisition worker per upstream generation; no waits in the Watchdog."""
    def current() -> bool:
        # Called under t.lock. A stall pauses identification, not supervision.
        return (t.session_gen == session and t.writer_gen == generation
                and t.backend_mode == 'UPSTREAM' and t.secured
                and not t.cleanup_scheduled and not t.recovery_pending
                and t.status in ('STREAMING', 'STALLED'))

    with t.lock:
        if not current():
            return
        path = t.buffer_file
        periodic = t.codec_strikes >= settings.codec_max_strikes
        t.codec_retry_at = 0.0  # Consume the deadline before dispatch.

    def _async_codec_probe() -> None:
        while True:
            if not periodic and APP.wait(2.0):
                return
            with t.lock:
                if not current():
                    return
                if t.status == 'STALLED':
                    t.codec_retry_at = time.monotonic()
                    return
            details = _probe_acquisition_details(
                t, session, generation, path, max(0.5, settings.validator_probe_timeout))
            vc = str(details.get('video', {}).get('codec_name', '---')).upper()
            ac = str(details.get('audio', {}).get('codec_name', '---')).upper()
            identified = vc != '---' or ac != '---'
            profile = ContinuityProfile.from_probe(details)
            matched = SlateProfile.from_continuity(profile) if identified else None
            with t.lock:
                if not current():
                    return
                if t.status == 'STALLED':
                    t.codec_retry_at = time.monotonic()
                    return
                if identified:
                    t.last_vcodec, t.last_acodec = vc, ac
                    t.audio_tracks = details.get('audio_tracks', 1)
                    t.codec_strikes = 0
                    t.upstream_profile_sample = None
                    if matched is not None:
                        t.matched_slate_profile = matched
                    identity = (t.channel_id, t.epg_channel_id, t.channel_name)
                    break
                if not periodic:
                    t.codec_strikes += 1
                    if t.codec_strikes < settings.codec_max_strikes:
                        continue
                # After replacement the ring can still contain Slate. Refill
                # the bounded upstream-only sample instead of retrying stale bytes.
                if t.upstream_profile_sample is not None:
                    t.upstream_profile_sample.clear()
                t.codec_retry_at = time.monotonic() + settings.cornered_reprobe
            if not periodic:
                if MATCHED_SLATE_CACHE is not None:
                    try:
                        MATCHED_SLATE_CACHE.unsupported(profile, context=_lp(tid, t))
                    except Exception:
                        pass  # Diagnostic failures never own recovery.
                log(f"{_lp(tid, t)}  CODEC UNKNOWN after {settings.codec_max_strikes} probe attempts — "
                    f"reprobing every {settings.cornered_reprobe:.0f}s", "WARN")
            return

        log(f"{_lp(tid, t, 'start')}  Codec identified: V={vc}, A={ac}", "INFO",
            display_msg=f"{_lp(tid, t, 'start')}  STREAM READY — {vc}/{ac}",
            hud_silent=t.session_recoveries > 0,
            acquisition=(tid, session, generation, 'READY', _lp(tid, t, 'start'), f'{vc}/{ac}'))
        # READY and live delivery never wait for matched asset preparation.
        with t.lock:
            if not current():
                return
        if MATCHED_SLATE_CACHE is not None:
            try:
                channel_id, epg_id, name = identity
                programme = get_current_program(channel_id, epg_channel_id=epg_id).get('title', '')
                context = f'{tid}: {name}'
                if programme and programme != name:
                    context += f' — {programme}'
                if matched is not None:
                    MATCHED_SLATE_CACHE.request(matched, context=context)
                else:
                    MATCHED_SLATE_CACHE.unsupported(profile, context=context)
            except Exception:
                pass  # Preparation diagnostics never own recovery.

    try:
        APP.start_worker(f"probe-{tid}-{generation}", _async_codec_probe)
    except Exception as exc:
        with t.lock:
            if current():
                t.codec_retry_at = time.monotonic() + settings.cornered_reprobe
        log(f"{_lp(tid, t)}  Codec probe worker could not start: {safe_exception_summary(exc)}",
            "WARN", hud_silent=True)


def _parse_bitrate_bps(value: str, fallback: float = 4_000_000.0) -> float:
    """Parse FFmpeg-style decimal bitrate strings (e.g. 800k, 4M, 0.02G)."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?)\s*", str(value))
    if not match: return fallback
    number = float(match.group(1))
    scale = {"": 1.0, "k": 1_000.0, "m": 1_000_000.0, "g": 1_000_000_000.0}
    return number * scale[match.group(2).lower()]

_VALIDATOR_PROBE_SEMAPHORE = threading.BoundedSemaphore(1)


class StreamValidator:
    """Generation-scoped commit/liveness observer for one tuner.

    The MPEG-TS writer publishes committed-byte truth independently from FFmpeg's
    media clock and progress-channel heartbeat. The observer never restarts a
    producer; it only publishes corroborated state for the Engine watchdog.
    """

    _HDR_TRANSFERS = frozenset(("smpte2084", "arib-std-b67"))
    # Protect the next generation from encoder priming packets that can precede
    # its nominal video start. This internal seam is not a user option.
    _TIMELINE_SEAM_GUARD_US = 50_000

    def __init__(self, slot_id: str, media_path: Path,
                 config: Config | SessionSettings,
                 tuner: "TunerSession", generation: int,
                 timeline_offset_us: int = 0) -> None:
        self.slot_id = slot_id
        self.media_path = Path(media_path)
        self.config = config
        self.tuner = tuner
        self.generation = generation
        self.timeline_offset_us = max(0, int(timeline_offset_us))
        self.check_interval = max(0.25, float(config.check_interval))
        self.file_settle_secs = min(5.0, max(3.0, float(config.validator_settle_secs)))
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        # A signal can interrupt Thread.start() after native creation but
        # before Python publishes the Thread's started state. Keep those
        # admissions explicit so teardown fails closed until the monitor either
        # enters its target or the bounded drain expires.
        self._starting_threads: set[threading.Thread] = set()
        self._threads_lock = threading.Lock()
        self._warning_keys: set[str] = set()
        self._started_at = time.monotonic()
        self._last_media_clock_advance = self._started_at
        self._last_progress_report_at = self._started_at
        self._media_clock_seen = False
        self._last_progress_out_us = -1
        self._last_progress_frame = -1
        self._last_progress_size = -1
        self._last_progress_sample_at = self._started_at
        self._fault = ""
        self._fault_dead_air = False
        self._fault_started_at = 0.0
        self._fault_first = ""
        self._fault_episode_dead_air = False
        self._candidate_fault = ""
        self._candidate_description = ""
        self._candidate_dead_air = False
        self._candidate_started_at = 0.0
        self._candidate_ticks = 0
        self._fault_debounce_secs = max(
            1.0,
            2.0,
        )
        self._next_probe_at = time.monotonic() + max(
            self.file_settle_secs, float(config.validator_probe_interval)
        )
        self.mux_telemetry: Optional[MuxTelemetryLedger] = None
        if (
            config.validator_enabled
            and _ffmpeg_supports_mux_telemetry(config.runtime_ffmpeg_path)
        ):
            self.mux_telemetry = MuxTelemetryLedger(
                generation,
                (lambda video, audio: (
                    self.tuner.continuity_clock.observe_exact_frontiers(
                        generation,
                        video,
                        audio,
                    )
                )),
            )
        self.coverage_worker: Optional[TSCoverageWorker] = None
        if config.validator_enabled:
            self.coverage_worker = TSCoverageWorker(
                generation,
                lambda observed_generation, video, audio: (
                    self.tuner.continuity_clock.observe_frontier_estimates(
                        observed_generation,
                        video,
                        audio,
                    )
                ),
                timeline_origin=media_time(self.timeline_offset_us, 1_000_000),
                publish_packets=(
                    self.mux_telemetry.observe_committed_packets
                    if self.mux_telemetry is not None else
                    None
                ),
            )

        self._progress_listener: Optional[socket.socket] = None
        self._progress_port = 0
        listener: Optional[socket.socket] = None
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            listener.setblocking(False)
            self._progress_listener = listener
            self._progress_port = int(listener.getsockname()[1])
        except OSError as exc:
            if listener is not None:
                try: listener.close()
                except OSError: pass
            self._warn_once("progress-bind", f"progress listener unavailable: {exc}")

    @property
    def progress_args(self) -> list[str]:
        if self._progress_port <= 0: return []
        return [
            "-progress", f"tcp://127.0.0.1:{self._progress_port}",
            "-stats_period", f"{max(0.25, self.config.validator_progress_period):.3f}",
        ]

    @property
    def mux_telemetry_args(self) -> list[str]:
        """Return the verified, shadow-only pre-mux telemetry options."""
        if self.mux_telemetry is None:
            return []
        return [
            "-stats_mux_pre:v", "pipe:2",
            "-stats_mux_pre:a:0", "pipe:2",  # recovery goes by the first audio track, see _SOURCE_TRACKS
            "-stats_mux_pre_fmt:v", TELEMETRY_FORMAT,
            "-stats_mux_pre_fmt:a:0", TELEMETRY_FORMAT,
        ]

    def start_monitoring(self) -> None:
        if not self.config.validator_enabled: return
        targets = [
            (self._progress_loop, f"progress-{self.slot_id}-{self.generation}"),
            (self._commit_and_health_loop, f"validator-{self.slot_id}-{self.generation}"),
        ]
        # Registration and Thread.start() are one serialized admission. A
        # concurrent final stop either observes every started monitor or sets
        # the stop fence before this block can admit any of them.
        try:
            if self.coverage_worker is not None:
                self.coverage_worker.start()
            with self._threads_lock:
                if self._stop_event.is_set() or self._threads:
                    return
                for target, name in targets:
                    if self._stop_event.is_set():
                        break
                    def run_monitor(
                        monitor_target=target,
                    ) -> None:
                        current = threading.current_thread()
                        with self._threads_lock:
                            self._starting_threads.discard(current)
                        monitor_target()

                    thread = threading.Thread(
                        target=run_monitor,
                        daemon=True,
                        name=name,
                    )
                    self._threads.append(thread)
                    self._starting_threads.add(thread)
                    try:
                        thread.start()
                    except Exception:
                        if not bool(getattr(thread, "is_alive", lambda: False)()):
                            self._starting_threads.discard(thread)
                            self._threads.remove(thread)
                        raise
                    except BaseException:
                        # SystemExit/KeyboardInterrupt can land inside
                        # Thread.start() during its native/publication gap. Do
                        # not guess that is_alive()==False means unstarted.
                        # run_monitor clears the pending admission once entered;
                        # otherwise the final drain remains false and storage is
                        # preserved.
                        raise
                    else:
                        self._starting_threads.discard(thread)
        except BaseException:
            # A two-monitor validator is one ownership unit. If the second
            # Thread.start() fails, stop and positively drain the first before
            # exposing the failure to the spawn funnel.
            self.stop_monitoring(wait=_validator_drain_timeout(self.config))
            raise

    def stop_monitoring(self, wait: float = 0.0) -> bool:
        """Signal this generation's observers and optionally prove they exited."""
        deadline = time.monotonic() + max(0.0, wait)
        self._stop_event.set()
        if self.mux_telemetry is not None:
            self.mux_telemetry.stop()
        if self.coverage_worker is not None:
            self.coverage_worker.stop(0.0)
        listener = self._progress_listener
        self._progress_listener = None
        if listener is not None:
            try: listener.close()
            except OSError: pass
        with self._threads_lock:
            threads = list(self._threads)
        if wait > 0:
            for thread in threads:
                if thread is threading.current_thread(): continue
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    try:
                        thread.join(timeout=remaining)
                        break
                    except RuntimeError:
                        # Join-before-start is possible only during the tiny
                        # native/publication gap described above. Wait in
                        # bounded increments; never infer that storage is safe.
                        time.sleep(min(0.01, remaining))
        with self._threads_lock:
            starting = set(self._starting_threads)
        coverage_drained = True
        if self.coverage_worker is not None:
            coverage_drained = self.coverage_worker.stop(
                max(0.0, deadline - time.monotonic()) if wait > 0 else 0.0
            )
        if starting:
            return False
        return coverage_drained and all(
            thread is threading.current_thread()
            or not bool(getattr(thread, "is_alive", lambda: True)())
            for thread in threads
        )

    def _is_current(self) -> bool:
        return (
            not self._stop_event.is_set()
            and self.tuner.writer_gen == self.generation
            and self.tuner.status not in ("IDLE", "DEAD")
            and self.tuner.lifecycle in (StreamState.STARTING, StreamState.RUNNING)
        )

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warning_keys: return
        self._warning_keys.add(key)
        log(
            f"{_lp(self.slot_id, self.tuner)}  VALIDATOR — {message}",
            "WARN",
            hud_silent=True,
        )





    def _progress_loop(self) -> None:
        listener = self._progress_listener
        if listener is None: return
        client: Optional[socket.socket] = None
        pending = ""
        block: dict[str, str] = {}
        try:
            while self._is_current():
                readers = [listener]
                if client is not None: readers.append(client)
                try: ready, _, _ = select.select(readers, [], [], 0.5)
                except (OSError, ValueError): break
                if listener in ready:
                    try:
                        new_client, _ = listener.accept()
                        new_client.setblocking(False)
                        if client is not None:
                            try: client.close()
                            except OSError: pass
                        client = new_client
                        pending = ""
                        block = {}
                    except OSError:
                        pass
                if client is not None and client in ready:
                    try: payload = client.recv(65536)
                    except BlockingIOError: payload = b""
                    except OSError: payload = b""
                    if not payload:
                        try: client.close()
                        except OSError: pass
                        client = None
                        continue
                    pending += payload.decode("utf-8", errors="replace")
                    while "\n" in pending:
                        line, pending = pending.split("\n", 1)
                        line = line.strip()
                        if "=" not in line: continue
                        key, value = line.split("=", 1)
                        block[key] = value
                        if key == "progress":
                            self._consume_progress(block)
                            block = {}
        finally:
            if client is not None:
                try: client.close()
                except OSError: pass

    @staticmethod
    def _progress_int(value, fallback: int = -1) -> int:
        try: return int(str(value).strip())
        except (TypeError, ValueError): return fallback

    def _consume_progress(self, block: dict[str, str]) -> None:
        now = time.monotonic()
        self._last_progress_report_at = now
        out_us = self._progress_int(block.get("out_time_us", block.get("out_time_ms")))
        frame = self._progress_int(block.get("frame"))
        total_size = self._progress_int(block.get("total_size"))
        media_clock_advanced = (
            out_us > self._last_progress_out_us
            if out_us >= 0 else
            frame > self._last_progress_frame
        )
        output_bytes_advanced = (
            total_size > self._last_progress_size
        )
        absolute_out_us: Optional[int] = None
        if media_clock_advanced:
            self._media_clock_seen = True
            self._last_media_clock_advance = now
            with self.tuner.lock:
                if self.tuner.writer_gen != self.generation:
                    return
                self.tuner.validator_last_progress = now
                self.tuner.update_heartbeat("media")
                if out_us >= 0:
                    absolute_out_us = self.timeline_offset_us + out_us
                    self.tuner.validator_progress_out_us = absolute_out_us
                    self.tuner.timeline_next_us = max(
                        self.tuner.timeline_next_us,
                        absolute_out_us + self._TIMELINE_SEAM_GUARD_US,
                    )
        if absolute_out_us is not None:
            # Observational only: FFmpeg processing remains distinct from the
            # public writer commit. OutputClock cannot change media state.
            self.tuner.continuity_clock.observe_progress(
                self.generation,
                media_time(absolute_out_us, 1_000_000),
                total_size=(
                    total_size
                    if total_size >= 0
                    else None
                ),
            )
        if output_bytes_advanced:
            previous_size = self._last_progress_size
            previous_at = self._last_progress_sample_at
            with self.tuner.lock:
                if self.tuner.writer_gen != self.generation:
                    return
                if total_size >= 0 and previous_size >= 0 and now > previous_at:
                    instant = max(0.0, total_size - previous_size) / (now - previous_at)
                    self.tuner.stream_bps = self.tuner.stream_bps * 0.75 + instant * 0.25
            self._last_progress_sample_at = now
        self._last_progress_out_us = max(self._last_progress_out_us, out_us)
        self._last_progress_frame = max(self._last_progress_frame, frame)
        self._last_progress_size = max(self._last_progress_size, total_size)

    def _commit_and_health_loop(self) -> None:
        log(
            f"{_lp(self.slot_id, self.tuner, 'start')}  Stream validator "
            "engaged (progress + FFmpeg progress)",
            "INFO",
            hud_silent=True,
        )
        while self._is_current():
            self._stop_event.wait(0.5)
            if self._stop_event.is_set(): break
            now = time.monotonic()

            observation = self._classify_health(now)
            if observation is None:
                self._observe_healthy()
            else:
                fault, description, dead_air = observation
                self._observe_fault(fault, description, dead_air)

            if self.mux_telemetry is not None:
                self.mux_telemetry.refresh()

            if now >= self._next_probe_at:
                self._next_probe_at = now + max(10.0, float(self.config.validator_probe_interval))
                if _VALIDATOR_PROBE_SEMAPHORE.acquire(blocking=False):
                    try: self._run_media_analysis()
                    finally: _VALIDATOR_PROBE_SEMAPHORE.release()

    def _classify_health(self, now: float) -> Optional[tuple[str, str, bool]]:
        """Return one corroborated health observation, or None when healthy."""
        settled = now - self._started_at >= self.file_settle_secs
        if not settled:
            return None

        media_clock_stale = (
            self._media_clock_seen and
            now - self._last_media_clock_advance >
            self.config.validator_progress_stale_secs
        )
        progress_reportable = (
            media_clock_stale and
            now - self._last_media_clock_advance > max(
                10.0,
                self.config.validator_progress_stale_secs * 2.0,
            )
        )
        progress_transport_alive = (
            now - self._last_progress_report_at <= max(
                2.0,
                self.config.validator_progress_period * 3.0,
            )
        )


        with self.tuner.lock:
            writer_last_commit = self.tuner.writer_last_commit
        ts_commit_deadline = max(
            10.0,
            self.config.validator_progress_stale_secs * 2.0,
            self.check_interval * 3.0,
        )
        baseline = writer_last_commit or (
            self._started_at + self.file_settle_secs
        )
        delivery_stale = now - baseline > ts_commit_deadline

        if delivery_stale and media_clock_stale:
            return (
                "ts-pipeline-stalled",
                "MPEG-TS committed bytes and media clock both stalled",
                True,
            )
        if delivery_stale:
            return (
                "ts-delivery-stalled",
                "media clock advances but the MPEG-TS writer stopped committing bytes",
                True,
            )
        if progress_reportable and progress_transport_alive:
            return (
                "ts-media-clock-stalled",
                "FFmpeg reports continue but the MPEG-TS media clock is frozen",
                True,
            )
        if progress_reportable:
            return (
                "progress-lagging",
                "FFmpeg progress channel stopped reporting while MPEG-TS delivery continues",
                False,
            )
        return None

    def _observe_fault(self, fault: str, description: str, dead_air: bool) -> None:
        """Debounce telemetry uncertainty before publishing watchdog state."""
        now = time.monotonic()

        if self._fault and not dead_air:
            self._clear_fault()

        same_dead_air_family = (
            bool(self._candidate_fault) and
            self._candidate_dead_air and
            dead_air
        )
        if not self._candidate_fault:
            self._candidate_fault = fault
            self._candidate_description = description
            self._candidate_dead_air = dead_air
            self._candidate_started_at = now
            self._candidate_ticks = 1
            _log_validator_detail(
                self.slot_id,
                self.tuner,
                f"TELEMETRY LAG — {description}",
            )
        elif fault == self._candidate_fault or same_dead_air_family:
            self._candidate_fault = fault
            self._candidate_description = description
            self._candidate_dead_air = dead_air
            self._candidate_ticks += 1
        else:
            self._clear_candidate(log_clear=True)
            self._candidate_fault = fault
            self._candidate_description = description
            self._candidate_dead_air = dead_air
            self._candidate_started_at = now
            self._candidate_ticks = 1
            _log_validator_detail(
                self.slot_id,
                self.tuner,
                f"TELEMETRY LAG — {description}",
            )

        if not dead_air:
            return

        required_ticks = max(2, int(self.config.validator_dead_air_ticks))
        candidate_age = max(0.0, now - self._candidate_started_at)
        if (
            self._candidate_ticks >= required_ticks and
            candidate_age >= self._fault_debounce_secs
        ):
            self._set_fault(fault, description, dead_air=True)

    def _observe_healthy(self) -> None:
        had_fault = bool(self._fault)
        if had_fault:
            self._clear_fault()
        self._clear_candidate(log_clear=not had_fault)

    def _clear_candidate(self, log_clear: bool = False) -> None:
        if not self._candidate_fault:
            return
        fault = self._candidate_fault
        elapsed = max(0.0, time.monotonic() - self._candidate_started_at)
        escalated = bool(self._fault)
        self._candidate_fault = ""
        self._candidate_description = ""
        self._candidate_dead_air = False
        self._candidate_started_at = 0.0
        self._candidate_ticks = 0
        if log_clear and not escalated:
            _log_validator_detail(
                self.slot_id,
                self.tuner,
                f"TELEMETRY LAG CLEARED after {elapsed:.1f}s ({fault})",
            )

    def _set_fault(self, fault: str, description: str, dead_air: bool) -> None:
        if self._fault == fault: return
        first_fault = not self._fault
        previous = self._fault
        self._fault = fault
        self._fault_dead_air = dead_air
        self._fault_episode_dead_air = self._fault_episode_dead_air or dead_air
        if first_fault:
            # The candidate began when health first crossed the qualified
            # deadline. Preserve that origin through the later visible state so
            # presentation debounce never extends watchdog recovery authority.
            self._fault_started_at = (
                self._candidate_started_at or time.monotonic()
            )
            self._fault_first = fault
        with self.tuner.lock:
            if self.tuner.writer_gen != self.generation: return
            self.tuner.validator_fault = fault
            self.tuner.validator_dead_air = dead_air
            if first_fault:
                self.tuner.validator_fault_at = self._fault_started_at
        if first_fault:
            log(
                f"{_lp(self.slot_id, self.tuner)}  VALIDATOR — sustained "
                f"{description}; "
                "watchdog retains recovery authority",
                "NOTE",
                hud_silent=True,
            )
        else:
            log(
                f"{_lp(self.slot_id, self.tuner)}  VALIDATOR — state changed "
                f"{previous} → {fault}; watchdog authority unchanged",
                "NOTE",
                hud_silent=True,
            )

    def _clear_fault(self) -> None:
        if not self._fault: return
        episode = self._fault_first or self._fault
        dead_air = self._fault_episode_dead_air
        elapsed = max(0.0, time.monotonic() - self._fault_started_at)
        self._fault = ""
        self._fault_dead_air = False
        self._fault_started_at = 0.0
        self._fault_first = ""
        self._fault_episode_dead_air = False
        with self.tuner.lock:
            if self.tuner.writer_gen != self.generation: return
            self.tuner.validator_fault = ""
            self.tuner.validator_dead_air = False
            self.tuner.validator_fault_at = 0.0
        recovery = (
            "committed output and media clock resumed"
            if dead_air else
            "media-clock telemetry resumed"
        )
        log(
            f"{_lp(self.slot_id, self.tuner)}  VALIDATOR — {recovery} "
            f"after {elapsed:.1f}s ({episode} cleared)",
            "NOTE",
            hud_silent=True,
        )












    def _run_media_analysis(self) -> None:
        if not self._is_current(): return
        timeout = max(2.0, float(self.config.validator_probe_timeout))
        target = self.media_path
        with _buffer_reader(target) as admitted:
            if not admitted:
                return
            details = probe_stream_details(target, timeout=timeout)
            if not details or not self._is_current(): return
            video = details.get("video", {})
            audio = details.get("audio", {})
            profile = ContinuityProfile.from_probe(details)
            self.tuner.continuity_clock.observe_profile(
                self.generation,
                profile,
            )
            if self.coverage_worker is not None:
                self.coverage_worker.set_video_frame_rate(profile.frame_rate)
            with self.tuner.lock:
                if self.tuner.writer_gen == self.generation:
                    if video.get("codec_name"):
                        self.tuner.last_vcodec = str(video["codec_name"]).upper()
                    if audio.get("codec_name"):
                        self.tuner.last_acodec = str(audio["codec_name"]).upper()
                        self.tuner.audio_tracks = details.get("audio_tracks", 1)
            self._compare_metadata(video)

    def _compare_metadata(self, video: dict) -> None:
        if not video: return
        codec = str(video.get("codec_name", "")).lower()
        profile = str(video.get("profile", "")).lower()
        pix_fmt = str(video.get("pix_fmt", "")).lower()
        transfer = str(video.get("color_transfer", "")).lower()
        tp = TRANSCODE_PROFILE
        if tp is None or not tp.enabled: return

        expected_codec = "hevc" if ("hevc" in tp.vcodec or "265" in tp.vcodec) else "h264"
        if codec and codec not in (expected_codec, "h265" if expected_codec == "hevc" else expected_codec):
            self._warn_once("codec-mismatch", f"expected {expected_codec}, observed codec={codec}")

        observed_ten_bit = (
            "10" in pix_fmt or "p010" in pix_fmt or "main 10" in profile or "main10" in profile
        )
        if not tp.ten_bit and observed_ten_bit:
            self._warn_once(
                "unexpected-10bit",
                f"encoder ignored 8-bit target (profile={profile or 'unknown'}, pix_fmt={pix_fmt or 'unknown'})",
            )
        elif tp.ten_bit and not observed_ten_bit:
            self._warn_once(
                "missing-10bit",
                f"10-bit target not observed (profile={profile or 'unknown'}, pix_fmt={pix_fmt or 'unknown'})",
            )
        if not tp.ten_bit and transfer in self._HDR_TRANSFERS:
            self._warn_once("unexpected-hdr", f"unexpected HDR transfer characteristic {transfer}")


def _validator_drain_timeout(settings: Config | SessionSettings) -> float:
    """Preserve the established conservative drain bound for metadata probing."""
    # Keep the established shutdown allowance; visual sampling is retired.
    # Metadata probing still floors its timeout at two seconds.
    probe_timeout = max(2.0, float(settings.validator_probe_timeout))
    return probe_timeout * 2.0 + 1.0

def _enter_slate_outage(t: TunerSession) -> None:
    if t.status != "OUTAGE":
        t.outage_count += 1
    t.status = "OUTAGE"
    t.recovery_display_streaming = False

def _status_elapsed(start: Optional[float], *, now: Optional[float] = None) -> str:
    if start is None:
        return ""
    seconds = max(0, int((time.monotonic() if now is None else now) - start))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m" if hours < 100 else f"{hours}h"
    return f"{minutes}m{seconds:02d}s" if minutes else f"{seconds}s"

def _operator_status_fields(status: str, secured: bool, session_start: float,
                            stall_since: Optional[float], slate_since: Optional[float]) -> tuple[str, str, str, str]:
    """Shared table presentation: state, elapsed, terminal color and Web class."""
    text, color, status_class = get_tuner_display_status(
        status, secured, session_start, stall_since, slate_since)
    parts = text.split()
    return " ".join(parts[:2]), " ".join(parts[2:]), color, status_class

def _terminal_progress_bar(start: float, stop: float, width: int, *, now: Optional[float] = None) -> str:
    observed = time.time() if now is None else now
    if start <= 0 or stop <= start or observed >= stop:
        return " " * width
    fraction = max(0.0, min(1.0, (observed - start) / (stop - start)))
    completed = round(fraction * width)
    return "\033[38;5;255m" + "▇" * completed + "\033[38;5;238m" + "▇" * (width - completed) + RST

def get_tuner_display_status(tstatus: str, secured: bool, session_start: float, stall_since: Optional[float], slate_since: Optional[float] = None) -> tuple[str, str, str]:
    """Returns exactly standardized strings for both Terminal HUD and Web Dashboard."""
    uptime = "↑" + _status_elapsed(session_start) if session_start > 0 else ""
    stall_dur = _status_elapsed(stall_since) if stall_since is not None else ""

    if tstatus in ("IDLE", "DEAD"):
        return "○  IDLE", DIM, "idle"
    elif tstatus == "PASS":
        return f"● VOD {uptime}".rstrip(), cG, "streaming"
    elif tstatus == "STREAMING" and secured:
        return f"● STREAMING {uptime}".rstrip(), cG, "streaming"
    elif tstatus == "STALLED":
        return f"● STALLED {stall_dur}".rstrip(), cY, "stalled"
    elif tstatus == "OUTAGE":
        elapsed = _status_elapsed(slate_since) if slate_since is not None else ""
        return f"● SLATE {elapsed}".rstrip(), cR, "outage"
    else:
        return "○ TUNING", cY, "tuning"

def _operator_tuner_status(
    status: str,
    recovery_display_streaming: bool,
    slate_since: Optional[float] = None,
) -> str:
    """Resolve HUD/Web status without changing engine-owned tuner state."""
    if slate_since is not None and status not in ("IDLE", "DEAD"):
        return "OUTAGE"
    if status == "TUNING" and recovery_display_streaming:
        return "STREAMING"
    return status

def _operator_current_program(status: str, channel_id: str, *, epg_channel_id: Optional[str] = None) -> dict:
    """Return programme metadata only for states where it should be shown."""
    if status in ("IDLE", "DEAD", "TUNING", "PASS"):
        return {}
    return get_current_program(channel_id, epg_channel_id=epg_channel_id)






# ══════════════════════════════════════════════════════════════════════════════
#  STDERR ERROR CLASSIFICATION
# ══════════════════════════════════════════════════════════════════════════════

_STDERR_FATAL: tuple = (
    "error while opening encoder",
    "encoder not found",
    "unknown encoder",
    "failed to create nvenc",
    "cannot initialize the mfx",
    "mfx session",
    "device creation failed",
    "error initializing output stream",
    "invalid option",
    "permission denied",
    "no such encoder",
    "codec not currently supported",
)

_STDERR_TRANSIENT: tuple = (
    "connection refused",
    "connection reset",
    "network is unreachable",
    "no route to host",
    "timed out",
    "reconnect",
    "end of file",
    "eof",
    "input/output error",
    "server returned",
    "moov atom not found",
    "invalid data found when processing input",
    "error reading",
    "broken pipe",
)

_STDERR_MEDIA_HEALTH: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "timestamp",
        (
            "non-monotonous dts",
            "non-monotonic dts",
            "queue input is backward in time",
            "timestamp discontinuity",
            "invalid, non monotonically increasing dts",
        ),
    ),
    (
        "decode",
        (
            "corrupt decoded frame",
            "error while decoding",
            "concealing dc, ac, mv errors",
        ),
    ),
    (
        "mux-pressure",
        (
            "too many packets buffered for output stream",
            "muxing queue",
            "buffer underflow",
        ),
    ),
)
_STDERR_MEDIA_LOG_INTERVAL = 30.0



def _classify_ffmpeg_media_health(message: str) -> str:
    lowered = str(message).lower()
    for code, patterns in _STDERR_MEDIA_HEALTH:
        if any(pattern in lowered for pattern in patterns):
            return code
    return ""

_STDERR_CLASSIFIER_DEGRADATION: dict[str, tuple[str, str]] = {
    "media-health": (
        "media-health",
        "media-health classification skipped for one record; fatal scan and "
        "drain preserved",
    ),
}


def _record_ffmpeg_stderr_degradation(name: str) -> None:
    """Rate-limit one bounded classifier diagnostic without exception text."""
    label, condition = _STDERR_CLASSIFIER_DEGRADATION.get(
        str(name),
        (
            "internal",
            "optional classification skipped for one record; drain preserved",
        ),
    )
    context = f"FFmpeg stderr {label} classifier degraded"
    now = time.monotonic()
    with _INTERNAL_DIAGNOSTIC_LOCK:
        previous = _INTERNAL_DIAGNOSTIC_LAST.get(context, 0.0)
        if now - previous < 60.0:
            return
        _INTERNAL_DIAGNOSTIC_LAST[context] = now
    message = f"{context} — {condition}"
    if _state is None:
        print(f"[WARN] {message}", file=sys.stderr)
    else:
        log(message, "WARN", hud_silent=True)

def _classify_ffmpeg_stderr_fail_open(
    name: str,
    classifier,
    message: str,
) -> str:
    """Run one stderr classifier without granting it drain/control authority."""
    try:
        result = classifier(message)
        if not isinstance(result, str):
            raise TypeError(
                f"classifier returned {type(result).__name__}, expected str"
            )
        return result
    except Exception:
        try:
            _record_ffmpeg_stderr_degradation(name)
        except Exception:
            pass
        return ""



def _handle_ffmpeg_stderr_line(
    tuner_id: str,
    t: TunerSession,
    settings: SessionSettings,
    line: str,
    gen: int,
    validator: Optional[StreamValidator],
    fallback_reported: bool,
    fatal_reported: bool,
) -> tuple[bool, bool]:
    # XCMP is a private machine record. Consume it before normal health/error
    # processing even when stale or malformed.
    if line.startswith(TELEMETRY_PREFIX):
        if (
            validator is not None
            and t.writer_gen == gen
            and t.status not in ("IDLE", "DEAD")
            and validator.mux_telemetry is not None
        ):
            validator.mux_telemetry.observe_line_nonblocking(line)
        with t.lock:
            private_observer = (
                t.ts_reentry_observer
                if t.writer_gen == gen else None
            )
        if private_observer is not None:
            private_observer.observe_telemetry(gen, line)
        return fallback_reported, fatal_reported
    if t.writer_gen != gen or t.status in ("IDLE", "DEAD"):
        return fallback_reported, fatal_reported
    ll = line.lower()
    health_code = _classify_ffmpeg_stderr_fail_open(
        "media-health",
        _classify_ffmpeg_media_health,
        ll,
    )
    if health_code:
        now = time.monotonic()
        report = False
        with t.lock:
            if t.writer_gen != gen or t.status in ("IDLE", "DEAD"):
                return fallback_reported, fatal_reported
            report = (
                health_code != t.ffmpeg_media_health
                or now - t.ffmpeg_media_health_at >= _STDERR_MEDIA_LOG_INTERVAL
            )
            t.ffmpeg_media_health = health_code
            t.ffmpeg_media_health_at = now
        if report:
            _log_validator_detail(
                tuner_id,
                t,
                f"FFmpeg media-health signal ({health_code}) — "
                f"{redact_sensitive_text(line)}",
            )
    if any(pattern in ll for pattern in _STDERR_TRANSIENT):
        return fallback_reported, fatal_reported
    if not fatal_reported and any(pattern in ll for pattern in _STDERR_FATAL):
        safe_line = redact_sensitive_text(line)
        log(f"{tuner_id}: FFmpeg encoder error — {safe_line}", "WARN",
            hud_silent=t.slate_since is not None)
        with t.lock:
            if t.writer_gen == gen:
                t.ffmpeg_stderr_fatal = True
        fatal_reported = True
    return fallback_reported, fatal_reported


class _SourceWatch:
    """Sees what FFmpeg says about a source and what comes out, and ends it when it has to be opened again.

    FFmpeg goes on for good with the streams and the settings it began with. Three things change that:
    - The source has another format than was thought, which needs other options. This is known from then on.
    - The provider numbers its streams anew. Nothing at all comes out then.
    - The picture stops and the sound goes on.
    - It looked at a known source for a second only, and has not found every sound that was there before."""
    LEVEL = re.compile(r"((?:\[[^\]]*\] )*?)\[(\w+)\] (.*)", re.S)
    NO_PICTURE, NEW_STREAMS = 8.0, 3.0  # seconds
    HELD = 1.5  # FFmpeg gives the last of a sound that ended up to a second later
    FIRST_PICTURE = 20.0  # it can only begin with a whole one, and some channels have few of those, or few pictures at all

    def __init__(self, proc, url: str, kind: str, had_picture: bool, tracks: int = 0, pause: float = 0.0, apart: float = 0.0):
        """`tracks`: how many have to be found, or 0. `pause`: the longest that this provider is known to make.
        `apart`: the longest known time between two whole pictures."""
        self.apart, self.whole_at = apart, 0.0
        self.tracks, self.mapped, self.missed, self.pause, self.data_at = tracks, 0, False, pause, 0.0
        self.refused, self.quiet = False, 0.0  # the longest time between two sounds
        self.proc, self.url, self.kind, self.why, self.found = proc, url, kind, "", ""
        self.learned, self.known = False, threading.Event()  # not as thought, and whether that is certain
        self.picture_at = time.monotonic() if had_picture else 0.0
        self.pictures, self.longest, self.has_video, self.sound_at = 0, 0.0, False, 0.0
        self.sounds: set[int] = set()  # the seconds with sound since the last picture
        self.output, self.at, proc.stdout = proc.stdout, 0, self  # to be read from here

    def __getattr__(self, name):
        return getattr(self.output, name)

    def read(self, size: int = -1) -> bytes:
        data = self.output.read(size)
        if not data: return data
        if not self.known.wait(2): self.known.set()  # it did not say it
        if self.learned: return b""  # a recording must not begin with the wrong quality
        self.packets(data)
        return data

    def packets(self, data: bytes) -> None:
        """FFmpeg gives its first stream, the picture, the PID 256, and the first sound 257."""
        now = time.monotonic()
        if self.data_at: self.pause = max(self.pause, now - self.data_at)
        self.data_at = now
        def has(*starts) -> bool:
            for start in starts:
                i = data.find(start)
                while i >= 0:
                    if (self.at + i) % 188 == 0: return True
                    i = data.find(start, i + 1)
            return False
        sound = has(b"\x47\x41\x01")
        if sound:
            if self.sound_at: self.quiet = max(self.quiet, now - self.sound_at)
            self.sound_at = now
        if has(b"\x47\x01\x00", b"\x47\x41\x00"):
            if self.pictures and len(self.sounds) > 1: self.longest = max(self.longest, now - self.picture_at)  # not in a silence
            if self.whole(data):
                if self.whole_at: self.apart = max(self.apart, now - self.whole_at)
                self.whole_at = now
            self.pictures, self.picture_at = self.pictures + 1, now
            self.sounds.clear()
        elif self.has_video and self.picture_at and sound:
            self.sounds.add(int(now))  # in several of them: after a pause of everything the sound can be the first to come
            if len(self.sounds) > 5 and now - self.picture_at > max(self.NO_PICTURE if self.pictures > 10 else max(self.FIRST_PICTURE, min(1.5 * self.apart, 32)), 4 * self.longest): self.end("there is no picture")
        self.at = (self.at + len(data)) % 188

    def whole(self, data: bytes) -> bool:
        """Whether a whole picture begins in it: the muxer marks those."""
        i = data.find(b"\x47\x41\x00")
        while i >= 0:
            if (self.at + i) % 188 == 0 and i + 5 < len(data) and data[i + 3] & 0x20 and data[i + 4] and data[i + 5] & 0x40: return True
            i = data.find(b"\x47\x41\x00", i + 1)
        return False

    def lines(self, raw):
        """Without what only this one needs, and in the form of "-v error"."""
        for line in raw:
            text = line.decode(errors="replace") if isinstance(line, (bytes, bytearray)) else str(line)
            if said := self.LEVEL.match(text):
                self.note(said[3])
                if said[2] not in ("error", "fatal", "panic") or said[3].startswith("Parsed 'usable only'"): continue
                line = said[1] + said[3]
            yield line

    def note(self, text: str) -> None:
        if text.startswith("Input #0, "):
            self.found = "hls" if text.startswith("Input #0, hls") else "ts"
        elif re.match(r"\s+Stream #0:\S+ -> #0:", text):
            self.mapped += 1
        elif re.match(r"\s+Stream #0:.* Video: ", text) and "(attached pic)" not in text:  # not the cover of a radio channel
            self.has_video = True
        elif self.found == "hls" and self.kind != "hls, several" and re.match(r"\s+Program [1-9]", text):
            self.found = "hls, several"
        elif text.startswith("HTTP error 40"):
            self.refused = True
        elif text.startswith("Stream mapping:"):
            if self.found == "hls" and self.kind == "hls, several": self.found = self.kind  # it was given the best one
            self.learn(self.found)
        elif text.startswith("Output #0"):
            if self.mapped < self.tracks and not self.learned:
                self.end("a sound was not found")
                self.learned = self.missed = True
            self.known.set()
        elif "Option http_multiple not found" in text:
            self.learn("ts")
        elif re.match(r"New \w+ stream with index", text) and self.pictures:
            timer = threading.Timer(self.NEW_STREAMS, self.look, (time.monotonic(),))
            timer.daemon = True
            timer.start()

    def learn(self, kind: str) -> None:
        if kind in ("", self.kind): return
        if len(_SOURCE_KINDS) > 1000: _SOURCE_KINDS.clear()
        _SOURCE_KINDS[self.url] = kind, time.monotonic()
        self.end({"ts": "it is MPEG-TS", "hls": "it is HLS"}.get(kind, "it is HLS with several qualities"))
        self.learned = True

    def look(self, since: float) -> None:
        if self.why: return
        wait = since + min(1.5 * max(self.pause, self.quiet, self.longest), 30.0) - time.monotonic()  # one long silence is no habit
        still = since + self.HELD
        if min(self.picture_at, self.sound_at or still) < still and wait > 0:  # it can be a pause as this provider makes them
            timer = threading.Timer(max(wait, 0.1), self.look, (since,))
            timer.daemon = True
            timer.start()
        elif self.picture_at < still or 0 < self.sound_at < still: self.end("its streams have new numbers")

    def end(self, why: str) -> None:
        if not self.why:
            self.why = why
            try: self.proc.kill()  # asked to end, it would first write what nobody reads any more
            except OSError: pass

# address -> ("ts", "hls" or "hls, several" for several qualities, when that was seen). It can change.
_SOURCE_KINDS: dict[str, tuple[str, float]] = {}
# address -> until when its best quality is not opened by itself. Some need a cookie of the list, and some are gone.
_NOT_ALONE: dict[str, float] = {}

def _source_kind(url: str) -> str:
    kind, at = _SOURCE_KINDS.get(url, ("", 0.0))
    if kind and time.monotonic() - at < 3600: return kind
    return "hls" if urlsplit(url).path.lower().endswith(".m3u8") else "ts"

def _best_quality(url: str, agent: str) -> str:
    """The address of the best of several qualities. FFmpeg would keep loading another one beside it."""
    if time.monotonic() < _NOT_ALONE.get(url, 0.0): return url
    try:
        context = ssl.create_default_context()
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE  # as FFmpeg
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": agent or "Lavf"}), timeout=8, context=context) as answer:
            text, base = answer.read(1 << 20).decode("utf-8", "replace"), answer.geturl()
    except (OSError, ValueError, http.client.HTTPException):
        return url
    if re.search(r"#EXT-X-MEDIA:[^\n]*TYPE=AUDIO[^\n]*URI=", text): return url  # its sound is a list of its own
    best = max(re.findall(r"#EXT-X-STREAM-INF:([^\n]*)\n(?:#[^\n]*\n|\s*\n)*([^#\s][^\n]*)", text), default=None, key=lambda found: (
        _pixels(re.search(r"RESOLUTION=(\d+)x(\d+)", found[0])), int((re.search(r"(?<!-)BANDWIDTH=(\d+)", found[0]) or [0, 0])[1])))
    return urljoin(base, best[1].strip()) if best else url

def _pixels(found) -> int:
    return int(found[1]) * int(found[2]) if found else 0

def _stderr_reader(
    tuner_id: str,
    proc: subprocess.Popen,
    gen: int,
    validator: Optional[StreamValidator] = None,
    watch: Optional[_SourceWatch] = None,
) -> None:
    if proc.stderr is None:
        return
    t = _state.tuners.get(tuner_id) if _state is not None else None
    if t is None:
        # Ownership may already be gone; FFmpeg's pipe still must be drained.
        try:
            for _raw in proc.stderr:
                pass
        except Exception:
            pass
        return
    settings = t.settings or SessionSettings.from_config(CFG, t.output_format)
    fallback_reported = False
    fatal_reported = False
    first_monitor_condition: Optional[str] = None
    try:
        for raw in proc.stderr if watch is None else watch.lines(proc.stderr):
            try:
                line = (
                    raw.decode(errors="replace")
                    if isinstance(raw, (bytes, bytearray)) else
                    str(raw)
                ).strip()
            except Exception:
                if first_monitor_condition is None:
                    first_monitor_condition = (
                        "stderr record could not be converted to text"
                    )
                continue
            if not line:
                continue
            try:
                fallback_reported, fatal_reported = _handle_ffmpeg_stderr_line(
                    tuner_id,
                    t,
                    settings,
                    line,
                    gen,
                    validator,
                    fallback_reported,
                    fatal_reported,
                )
            except Exception:
                # Classification/telemetry failure is inert. Keep consuming
                # raw stderr through fatal errors, teardown, and process exit.
                if first_monitor_condition is None:
                    first_monitor_condition = (
                        "mux telemetry observation failed for one record"
                        if line.startswith(TELEMETRY_PREFIX) else
                        "one stderr record could not complete classification"
                    )
    except Exception:
        if first_monitor_condition is None:
            first_monitor_condition = "stderr pipe iteration ended unexpectedly"
    if first_monitor_condition is not None:
        with t.lock:
            still_owned = t.writer_gen == gen and t.status not in ("IDLE", "DEAD")
        if still_owned:
            log(
                f"{_lp(tuner_id, t)}  FFmpeg stderr classification degraded "
                f"— {first_monitor_condition}; drain preserved",
                "WARN",
                hud_silent=True,
            )

# ══════════════════════════════════════════════════════════════════════════════
#  ENGINE  (STREAM LIFECYCLE & WATCHDOG)
# ══════════════════════════════════════════════════════════════════════════════

class Engine:
    @staticmethod
    def _ticket_current_locked(
        t: TunerSession,
        ticket: RecoveryTicket,
        *,
        allow_dead: bool = False,
    ) -> bool:
        return (
            not APP.shutdown_event.is_set()
            and t.session_gen == ticket.session_gen
            and t.writer_gen == ticket.writer_gen
            and t.active_recovery_token == ticket.token
            and t.cleanup_scheduled
            and (
                t.status not in ("IDLE", "DEAD")
                or (allow_dead and t.status == "DEAD")
            )
        )

    @staticmethod
    def _claim_recovery(
        tuner_id: str,
        *,
        expected_session_gen: Optional[int] = None,
        expected_writer_gen: Optional[int] = None,
        predicate: Optional[Callable[[TunerSession], bool]] = None,
    ) -> Optional[RecoveryTicket]:
        """Atomically reserve one recovery owner for the active tuner generation."""
        if APP.shutdown_event.is_set() or _state is None:
            return None
        t = _state.tuners[tuner_id]
        with t.lock:
            if (
                APP.shutdown_event.is_set()
                or t.cleanup_scheduled
                or t.lifecycle == StreamState.TERMINATING
                or t.status in ("IDLE", "DEAD")
                or (
                    expected_session_gen is not None
                    and t.session_gen != expected_session_gen
                )
                or (
                    expected_writer_gen is not None
                    and t.writer_gen != expected_writer_gen
                )
            ):
                return None
            if predicate is not None:
                try:
                    if not predicate(t):
                        return None
                except Exception:
                    return None
            t.recovery_sequence += 1
            token = t.recovery_sequence
            t.active_recovery_token = token
            t.cleanup_scheduled = True
            return RecoveryTicket(
                tuner_id=tuner_id,
                session_gen=t.session_gen,
                writer_gen=t.writer_gen,
                token=token,
                settings=(
                    t.settings
                    or SessionSettings.from_config(CFG, t.output_format)
                ),
            )

    @staticmethod
    def _release_recovery(
        t: TunerSession,
        ticket: RecoveryTicket,
        *,
        restore_lifecycle: bool = False,
    ) -> None:
        """Release only the recovery claim represented by ``ticket``."""
        with t.lock:
            if (
                t.session_gen != ticket.session_gen
                or t.active_recovery_token != ticket.token
            ):
                return
            if (
                restore_lifecycle
                and t.writer_gen == ticket.writer_gen
                and t.lifecycle == StreamState.TERMINATING
                and t.status not in ("IDLE", "DEAD")
                and not APP.shutdown_event.is_set()
            ):
                t.lifecycle = StreamState.STARTING
            t.cleanup_scheduled = False
            t.active_recovery_token = 0

    @staticmethod
    def _schedule_respawn(
        t: TunerSession,
        ticket: RecoveryTicket,
        delay: float,
        mode: str = "UPSTREAM",
    ) -> bool:
        """Publish one delayed respawn owned by the ticket's exact generation."""
        with t.lock:
            if not Engine._ticket_current_locked(t, ticket):
                return False
            t.respawn_after = time.monotonic() + max(0.0, float(delay))
            t.respawn_session_gen = ticket.session_gen
            t.respawn_writer_gen = ticket.writer_gen
            t.respawn_mode = mode
            return True

    @staticmethod
    def _service_respawn(tuner_id: str, t: TunerSession, now: float) -> bool:
        """Consume one due generation-bound respawn request.

        ``True`` means a pending request existed, whether it was still waiting,
        safely discarded as stale, or handed to the spawn path.
        """
        with t.lock:
            if t.respawn_after <= 0.0:
                return False
            session_gen = t.respawn_session_gen
            writer_gen = t.respawn_writer_gen
            mode = t.respawn_mode
            deadline = t.respawn_after
            valid = (
                not APP.shutdown_event.is_set()
                and session_gen == t.session_gen
                and writer_gen == t.writer_gen
                and t.status not in ("IDLE", "DEAD")
                and t.lifecycle != StreamState.TERMINATING
                and not t.cleanup_scheduled
                and t.active_recovery_token == 0
            )
            # Discard a stale owner immediately, even before its deadline.
            # A future request must never survive into a replacement session.
            if valid and now < deadline:
                return True
            t.respawn_after = 0.0
            t.respawn_session_gen = 0
            t.respawn_writer_gen = 0
            t.respawn_mode = "UPSTREAM"
        if valid and now >= deadline:
            Engine._spawn_backend(
                tuner_id,
                mode=mode,
                expected_session_gen=session_gen,
                expected_writer_gen=writer_gen,
            )
        return True

    @staticmethod
    def _dispatch_recovery(
        ticket: RecoveryTicket,
        label: str,
        after_kill: Callable[[TunerSession, RecoveryTicket], None],
        *,
        inline_fallback: bool = False,
        final: bool = False,
    ) -> bool:
        """Run one generation-owned teardown without blocking the watchdog."""
        t = _state.tuners[ticket.tuner_id]

        def worker() -> None:
            killed = False
            try:
                retry_reported = False
                exception_reported = False
                while not APP.shutdown_event.is_set():
                    try:
                        killed = Engine.kill_backend(
                            t,
                            final=final,
                            expected_session_gen=ticket.session_gen,
                            expected_writer_gen=ticket.writer_gen,
                            recovery_token=ticket.token,
                        )
                    except Exception as exc:
                        killed = False
                        if not exception_reported:
                            exception_reported = True
                            log(
                                f"{_lp(ticket.tuner_id, t)}  {label} teardown "
                                f"raised {safe_exception_summary(exc)}; "
                                "exact-generation retry retained",
                                "WARN",
                                hud_silent=True,
                            )
                    if killed:
                        break
                    with t.lock:
                        still_owned = Engine._ticket_current_locked(
                            t,
                            ticket,
                            allow_dead=final,
                        )
                    if not still_owned:
                        return
                    if not retry_reported:
                        retry_reported = True
                        log(
                            f"{_lp(ticket.tuner_id, t)}  {label} teardown "
                            "is still draining; exact-generation retry retained",
                            "NOTE",
                            hud_silent=True,
                        )
                    if APP.wait(0.5):
                        return
                if not killed:
                    return
                with t.lock:
                    current = Engine._ticket_current_locked(
                        t,
                        ticket,
                        allow_dead=final,
                    )
                if current:
                    after_kill(t, ticket)
            except Exception as exc:
                log(
                    f"{_lp(ticket.tuner_id, t)}  Asynchronous {label} "
                    f"cleanup failed: {safe_exception_summary(exc)}",
                    "WARN",
                    hud_silent=True,
                )
                if killed and not APP.shutdown_event.is_set():
                    with t.lock:
                        fallback_mode = (
                            "SLATE" if t.status == "OUTAGE" else "UPSTREAM"
                        )
                    Engine._schedule_respawn(
                        t,
                        ticket,
                        ticket.settings.drop_retry_delay,
                        mode=fallback_mode,
                    )
            finally:
                Engine._release_recovery(t, ticket)

        try:
            thread = APP.start_worker(
                f"recovery-{label}-{ticket.tuner_id}-{ticket.token}",
                worker,
            )
        except Exception as exc:
            if inline_fallback and not APP.shutdown_event.is_set():
                log(
                    f"{_lp(ticket.tuner_id, t)}  Could not start asynchronous "
                    f"{label} recovery; draining on the current worker: "
                    f"{safe_exception_summary(exc)}",
                    "WARN",
                    hud_silent=True,
                )
                worker()
                return True
            Engine._release_recovery(t, ticket)
            log(
                f"{_lp(ticket.tuner_id, t)}  Could not start asynchronous "
                f"{label} recovery: {safe_exception_summary(exc)}",
                "WARN",
                hud_silent=True,
            )
            return False
        if thread is None:
            Engine._release_recovery(t, ticket)
            return False
        return True

    @staticmethod
    def _publish_setup_failure(
        t: TunerSession,
        *,
        tuner_id: str,
        mode: str,
        failure: str,
        session_gen: int,
        writer_gen: int,
        settings: SessionSettings,
        recovery_token: Optional[int],
    ) -> bool:
        """Publish retry state only after the failed generation is quiescent."""
        now_f = time.monotonic()
        with t.lock:
            if (
                APP.shutdown_event.is_set()
                or t.session_gen != session_gen
                or t.writer_gen != writer_gen
                or t.status in ("IDLE", "DEAD")
                or (
                    recovery_token is not None
                    and (
                        not t.cleanup_scheduled
                        or t.active_recovery_token != recovery_token
                    )
                )
            ):
                return False
            next_mode = ("SLATE" if mode == "SLATE" else
                         Engine._failed_producer_mode(t, settings, now_f))
            t.secured = False
            t.source_return_after = 0.0
            if next_mode == "SLATE":
                if t.native_route is not None:
                    t.native_route.release()
                _enter_slate_outage(t)
            else:
                t.status = "TUNING"
            t.respawn_after = now_f + settings.drop_retry_delay
            t.respawn_session_gen = session_gen
            t.respawn_writer_gen = writer_gen
            t.respawn_mode = next_mode

        _record_backend_fault(
            t,
            f"{mode.lower()} setup failed",
            now_f,
            expected_session_gen=session_gen,
            expected_writer_gen=writer_gen,
            recovery_token=recovery_token,
        )
        log(
            f"{_lp(tuner_id, t, 'start')}  Failed to prepare {mode} "
            f"backend: {failure}",
            "FAIL",
        )
        return True

    @staticmethod
    def _handoff_setup_failure_cleanup(
        t: TunerSession,
        *,
        tuner_id: str,
        mode: str,
        failure: str,
        session_gen: int,
        writer_gen: int,
        settings: SessionSettings,
        recovery_token: Optional[int],
    ) -> bool:
        """Transfer a fenced failed generation to a durable cleanup owner."""
        with t.lock:
            if (
                APP.shutdown_event.is_set()
                or t.session_gen != session_gen
                or t.writer_gen != writer_gen
                or t.status in ("IDLE", "DEAD")
                or (
                    recovery_token is not None
                    and (
                        not t.cleanup_scheduled
                        or t.active_recovery_token != recovery_token
                    )
                )
                or (
                    recovery_token is None
                    and t.cleanup_scheduled
                )
            ):
                return False
            # A recovery callback may have advanced writer_gen while retaining
            # its original ticket. Move ownership to a new immutable ticket;
            # the outer worker's eventual release then cannot clear this claim.
            t.recovery_sequence += 1
            token = t.recovery_sequence
            t.active_recovery_token = token
            t.cleanup_scheduled = True
            ticket = RecoveryTicket(
                tuner_id=tuner_id,
                session_gen=session_gen,
                writer_gen=writer_gen,
                token=token,
                settings=settings,
            )

        def after_kill(
            session: TunerSession,
            owned: RecoveryTicket,
        ) -> None:
            Engine._publish_setup_failure(
                session,
                tuner_id=tuner_id,
                mode=mode,
                failure=failure,
                session_gen=owned.session_gen,
                writer_gen=owned.writer_gen,
                settings=owned.settings,
                recovery_token=owned.token,
            )

        return Engine._dispatch_recovery(
            ticket,
            "setup-failure",
            after_kill,
            inline_fallback=True,
        )

    @staticmethod
    def _segment_alignment_args(
        t: TunerSession,
        encoded_video: bool,
        *,
        settings: Optional[SessionSettings] = None,
        output_format: Optional[str] = None,
        video_accel: str = HWAccel.NONE,
    ) -> list[str]:
        if not encoded_video:
            return []
        resolved_format = output_format or t.output_format
        settings = settings or t.settings or SessionSettings.from_config(
            CFG,
            resolved_format,
        )
        # Encoder cadence is an internal two-second GOP policy, not a delivery
        # segment preference. Preserve the established MPEG-TS command recipe.
        duration = 2.0
        encoder_gop: list[str] = []
        if video_accel == HWAccel.VIDEOTOOLBOX:
            encoder_gop = [
                "-g", str(HWAccel._VIDEOTOOLBOX_GOP_MAX_FRAMES),
            ]
        return [
            *encoder_gop,
            "-force_key_frames", f"expr:gte(t,n_forced*{duration:.6f})",
            "-flags", "+cgop",
            "-fps_mode:v", "passthrough",
        ]

    @staticmethod
    def _timeline_output_args(offset_us: int) -> list[str]:
        """Rebase only a replacement generation that follows real media."""
        safe_offset = max(0, int(offset_us))
        if safe_offset <= 0:
            return []
        return ["-output_ts_offset", f"{safe_offset / 1_000_000.0:.6f}"]


    @staticmethod
    def _mux_output_args(
        t: TunerSession,
        encoded_video: bool,
        *,
        settings: Optional[SessionSettings] = None,
        output_format: Optional[str] = None,
    ) -> list[str]:
        return [
            "-f", "mpegts", "-muxpreload", "0", "-muxdelay", "0",
            "-flush_packets", "1", "pipe:1",
        ]

    @staticmethod
    def _prepare_session_storage(t: TunerSession, output_format: str = "ts") -> None:
        t.output_format = "ts"
        session_name = (
            f"{t.tuner_id}-g{time.time_ns()}"
            f"{max(1, int(t.storage_generation)):04d}"
        )
        t.buffer_file = BUFFER_DIR / f"{session_name}.ts"

    @staticmethod
    def _start_ts_public_writer(
        t: TunerSession,
        session_generation: int,
        settings: SessionSettings,
    ) -> None:
        """Admit one writer; a proven-dead owner resumes the same ring/queue."""
        with t.lock:
            previous_writer = t.ts_public_thread
            if (
                APP.shutdown_event.is_set()
                or t.output_format != "ts"
                or t.session_gen != session_generation
                or t.status in ("IDLE", "DEAD")
                or (previous_writer is not None and previous_writer.is_alive())
                or time.monotonic() < t.ts_public_retry_after
            ):
                return
            resuming = previous_writer is not None
            if resuming:
                public_stop = t.ts_public_stop
                public_queue = t.ts_public_queue
                if public_stop.is_set():
                    return
            else:
                public_stop = threading.Event()
                public_queue = queue.Queue(maxsize=128)
            writer_path = t.buffer_file

        def public_writer() -> None:
            try:
                with open(writer_path, "r+b" if resuming else "wb", buffering=0) as stream:
                    _apply_nocache(stream.fileno())
                    if resuming:
                        stream.seek(0, os.SEEK_END)
                    else:
                        t.writer_restart_event.set()
                    while not public_stop.is_set():
                        # A failed write retains its already-aligned batch on
                        # the session, not on a dead consumer's stack.
                        with t.lock:
                            timeline = t.ts_timeline
                            retry_aligned = bool(timeline is not None and timeline.remaining
                                                 and timeline.generation == t.writer_gen)
                            retry_input = (t.ts_pending_input is not None
                                           and t.ts_pending_input[1] == t.writer_gen)
                            if retry_aligned:
                                kind, generation, token, logical_start, payload = (
                                    'UPSTREAM', t.writer_gen, 0, t.writer_bytes_total, timeline.remaining)
                            elif retry_input:
                                kind, generation, token, logical_start, payload = t.ts_pending_input
                        if not retry_aligned and not retry_input:
                            try:
                                kind, generation, token, logical_start, payload = (
                                    public_queue.get(timeout=0.25)
                                )
                            except queue.Empty:
                                continue
                        if kind == "STOP":
                            break
                        with t.lock:
                            if (
                                t.session_gen != session_generation
                                or t.status in ("IDLE", "DEAD")
                            ):
                                break
                            mode = t.ts_public_mode
                            current_generation = t.writer_gen
                            current_token = t.ts_continuity_token
                            observer = t.ts_reentry_observer
                            handoff = t.ts_handoff
                            skip_until = t.ts_rejoin_skip_until

                        publish = b""
                        source = kind
                        if kind == "UPSTREAM":
                            if generation != current_generation:
                                continue
                            if mode in ("CONTINUITY", "REENTRY_PENDING"):
                                if observer is not None:
                                    observer.observe_committed_bytes(
                                        generation,
                                        logical_start,
                                        payload,
                                        retain=True,
                                    )
                                continue
                            if logical_start < skip_until:
                                overlap = skip_until - logical_start
                                if overlap >= len(payload):
                                    continue
                                payload = payload[overlap:]
                                logical_start += overlap
                            if observer is not None:
                                observer.observe_committed_bytes(
                                    generation,
                                    logical_start,
                                    payload,
                                    retain=False,
                                )
                            publish = payload
                        elif kind == "CONTINUITY":
                            if (
                                token != current_token
                                or mode not in ("CONTINUITY", "REENTRY_PENDING")
                            ):
                                continue
                            publish = payload
                        elif kind == "REJOIN":
                            if token != current_token or mode != "REENTRY_PENDING":
                                continue
                            if handoff is None:
                                continue
                            transformed = handoff.handoff(payload)
                            if transformed is None:
                                with t.lock:
                                    if t.ts_continuity_token == token:
                                        t.ts_public_mode = "CONTINUITY"
                                continue
                            publish = transformed
                        if not publish:
                            continue

                        if stream.tell() >= settings.max_buffer_bytes:
                            Engine._wait_for_reader(t, stream.tell(), public_stop)
                        # Serialize the actual commit with generation replacement
                        # and final teardown, not just the preceding queue read.
                        with t.lock:
                            if (t.session_gen != session_generation
                                    or public_stop.is_set()
                                    or t.status in ("IDLE", "DEAD")):
                                break
                            if (kind == "UPSTREAM" and generation != t.writer_gen):
                                continue
                            if (kind in ("CONTINUITY", "REJOIN")
                                    and token != t.ts_continuity_token):
                                continue
                            timeline = t.ts_timeline if kind == 'UPSTREAM' else None
                            if timeline is not None and not retry_aligned:
                                t.ts_pending_input = (kind, generation, token, logical_start, publish)
                                publish = timeline.feed(generation, publish)
                                t.ts_pending_input = None
                                if not publish:
                                    continue
                            if stream.tell() >= settings.max_buffer_bytes:
                                t.writer_wrap_event.set()
                                wrap_bytes = t.writer_bytes_total
                                wrap_generation = t.writer_gen
                                t.continuity_clock.observe_ts_wrap(wrap_generation, wrap_bytes)
                                stream.seek(0)
                                stream.truncate()
                            written = 0
                            while written < len(publish):
                                try:
                                    count = stream.write(publish[written:])
                                except OSError as write_exc:
                                    if write_exc.errno not in (
                                        getattr(_errno_mod, "ENOSPC", 28),
                                        getattr(_errno_mod, "EDQUOT", 122),
                                    ):
                                        raise
                                    t.writer_wrap_event.set()
                                    stream.seek(0)
                                    stream.truncate()
                                    count = stream.write(publish[written:])
                                if not count:
                                    raise OSError('Public TS writer made no write progress')
                                written += count
                                t.writer_bytes_total += count
                                if timeline is not None:
                                    timeline.commit_bytes(generation, count)

                            committed_at = time.monotonic()
                            t.buffer_bytes = stream.tell()
                            committed_bytes = t.writer_bytes_total
                            t.writer_last_commit = committed_at
                            t.media_heartbeat = committed_at
                            active_generation = t.writer_gen
                            validator = t.validator
                            bridge_worker = t.ts_bridge_worker
                            if kind == "CONTINUITY":
                                bridge_start = t.ts_continuity_bytes_total
                                t.ts_continuity_bytes_total += len(publish)
                                outage_display_engaged = bridge_start == 0
                            else:
                                bridge_start = 0
                                outage_display_engaged = False
                        if outage_display_engaged:
                            prefix = _lp(t.tuner_id, t)
                            log(
                                f"{prefix}  CONTINUITY — OUTAGE DISPLAY ENGAGED",
                                "INFO",
                                display_msg=(
                                    f"{prefix}  CONTINUITY — OUTAGE DISPLAY ENGAGED"
                                ),
                            )
                        t.continuity_clock.observe_ts_write(
                            active_generation,
                            committed_bytes,
                        )
                        if handoff is not None and kind != "REJOIN":
                            if not handoff.observe(publish):
                                with t.lock:
                                    if t.ts_continuity_token == token:
                                        t.ts_handoff = None
                        if kind == "CONTINUITY" and bridge_worker is not None:
                            bridge_worker.submit_bytes(
                                token,
                                bridge_start,
                                publish,
                            )
                        elif kind in ("UPSTREAM", "REJOIN"):
                            coverage_worker = (
                                validator.coverage_worker
                                if validator is not None else None
                            )
                            if coverage_worker is not None:
                                coverage_worker.submit_bytes(
                                    active_generation,
                                    committed_bytes - len(publish),
                                    publish,
                                )

                        if kind == "REJOIN":
                            with t.lock:
                                if (
                                    t.session_gen != session_generation
                                    or t.ts_continuity_token != token
                                ):
                                    continue
                                continuity_proc = t.ts_continuity_proc
                                t.ts_continuity_proc = None
                                t.ts_public_mode = "LIVE"
                                t.continuity_bridge_active = False
                                t.ts_bridge_worker = None
                                t.ts_bridge_video = None
                                t.ts_bridge_audio = None
                                rejoin_status = t.status
                                if rejoin_status == "OUTAGE":
                                    t.status = "STREAMING"
                                    t.stall_since = None
                                    t.stall_writer_gen = 0
                            if bridge_worker is not None:
                                bridge_worker.stop(1.0)
                            if continuity_proc is not None:
                                try:
                                    APP.start_worker(
                                        f"ts-continuity-retire-{t.tuner_id}-{token}",
                                        lambda proc=continuity_proc: ManagedProcess.terminate_tree(
                                            proc,
                                            graceful_timeout=0.5,
                                            force_timeout=1.0,
                                        ),
                                    )
                                except Exception:
                                    ManagedProcess.terminate_tree(
                                        continuity_proc,
                                        graceful_timeout=0.0,
                                        force_timeout=1.0,
                                    )
                            if rejoin_status == "OUTAGE":
                                with _state.lock:
                                    if _state.active_stalls > 0:
                                        _state.active_stalls -= 1
                                _record_recovery(
                                    t,
                                    "continuity-held decoder-safe TS re-entry",
                                )
                            else:
                                _record_absorbed_stall(
                                    t,
                                    "committed A/V + decoder-safe TS re-entry",
                                    committed_at,
                                )
                    try:
                        stream.flush()
                        os.fsync(stream.fileno())
                    except OSError:
                        pass
            except Exception as exc:
                if not public_stop.is_set():
                    with t.lock:
                        if t.session_gen == session_generation:
                            t.ts_public_retry_after = time.monotonic() + settings.drop_retry_delay
                    log(
                        f"{_lp(t.tuner_id, t)}  Public TS writer exception: {exc}",
                        "WARN",
                    )

        thread = threading.Thread(
            target=public_writer,
            daemon=True,
            name=f"ts-public-{t.tuner_id}-{session_generation}",
        )
        with t.lock:
            if (APP.shutdown_event.is_set()
                    or t.session_gen != session_generation
                    or t.status in ("IDLE", "DEAD")
                    or t.ts_public_thread is not previous_writer
                    or public_stop.is_set()):
                return
            if not resuming:
                t.ts_public_stop = public_stop
                t.ts_public_queue = public_queue
                t.ts_public_mode = "LIVE"
                t.ts_handoff = TSContinuityStreamAdapter()
            t.ts_public_thread = thread
            # Publication admission and Thread.start share the teardown fence.
            thread.start()

    @staticmethod
    def _detach_ts_publication_locked(
        t: TunerSession,
    ) -> TSPublicationOwnership:
        """Detach current TS controls while the caller still owns ``t.lock``."""
        ownership = TSPublicationOwnership(
            session_gen=t.session_gen,
            stop_event=t.ts_public_stop,
            public_queue=t.ts_public_queue,
            thread=t.ts_public_thread,
            continuity_proc=t.ts_continuity_proc,
            reentry_observer=t.ts_reentry_observer,
            bridge_worker=t.ts_bridge_worker,
        )
        # A replacement session receives distinct controls immediately. Slow
        # retirement below can therefore signal only the detached generation.
        t.ts_public_stop = threading.Event()
        t.ts_public_queue = queue.Queue(maxsize=128)
        t.ts_public_thread = None
        t.ts_public_retry_after = 0.0
        t.ts_continuity_proc = None
        t.ts_reentry_observer = None
        t.ts_bridge_worker = None
        t.ts_public_mode = "STOPPED"
        t.ts_timeline = None
        t.ts_pending_input = None
        return ownership

    @staticmethod
    def _retire_ts_publication(ownership: TSPublicationOwnership) -> None:
        """Stop only one detached TS publication owner without tuner lookup."""
        ownership.stop_event.set()
        try:
            ownership.public_queue.put_nowait(("STOP", 0, 0, 0, b""))
        except queue.Full:
            pass
        if ownership.continuity_proc is not None:
            ManagedProcess.terminate_tree(
                ownership.continuity_proc,
                graceful_timeout=0.5,
                force_timeout=1.0,
            )
        if ownership.reentry_observer is not None:
            ownership.reentry_observer.stop(1.0)
        if ownership.bridge_worker is not None:
            ownership.bridge_worker.stop(1.0)
        if (
            ownership.thread is not None
            and ownership.thread is not threading.current_thread()
        ):
            ownership.thread.join(timeout=2.0)

    @staticmethod
    def _stop_ts_publication(t: TunerSession) -> None:
        with t.lock:
            ownership = Engine._detach_ts_publication_locked(t)
        Engine._retire_ts_publication(ownership)

    @staticmethod
    def _rollback_start_failure(
        t: TunerSession,
        channel_id: str,
        reservation_session_gen: int,
        reservation_writer_gen: int,
    ) -> bool:
        """Release only the exact HTTP slot reservation/start that failed."""
        retired_path: Optional[Path] = None
        failed_ts_publication: Optional[TSPublicationOwnership] = None
        with t.lock:
            pre_admission = (
                t.session_gen == reservation_session_gen
                and t.writer_gen == reservation_writer_gen
                and t.channel_id in ("", channel_id)
            )
            admitted_without_producer = (
                t.session_gen == reservation_session_gen + 1
                and t.writer_gen == reservation_writer_gen
                and t.channel_id == channel_id
            )
            if (
                APP.shutdown_event.is_set()
                or t.cleanup_scheduled
                or t.active_recovery_token != 0
                or t.lifecycle != StreamState.STARTING
                or t.status != "TUNING"
                or t.ffmpeg_proc is not None
                or t.validator is not None
                or not (pre_admission or admitted_without_producer)
            ):
                return False
            retired_path = t.buffer_file
            if t.output_format == "ts":
                # Detach this failed session's control objects before IDLE is
                # published. A new claimant can reuse the tuner immediately,
                # while slow retirement below can touch only the captured
                # failed-generation owner.
                failed_ts_publication = Engine._detach_ts_publication_locked(t)
            # Invalidate any setup callback that escaped the failing request
            # before making the tuner available again.
            t.session_gen += 1
            t.continuity_clock.reset(t.session_gen)
            t.continuity_bridge_active = False
            t.continuity_bridge_announced = False
            t.continuity_fallback_rejoin = False
            t.continuity_bridge_attempted_writer_gen = 0
            t.channel_name = ""
            t.channel_id = ""
            t.upstream_url = ""
            t.direct_source = None
            t.dispatch_link = None
            if t.native_route is not None:
                t.native_route.release()
                t.native_route = None
            t.epg_channel_id = ""
            t.settings = None
            t.resolved_audio_output = None
            t.matched_slate_profile = None
            t.active_slate_profile = None
            t.slate_provenance = None
            t.profile_probe_clean = False
            t.upstream_profile_sample = None
            t.status = "IDLE"
            t.lifecycle = StreamState.IDLE
        if failed_ts_publication is not None:
            Engine._retire_ts_publication(failed_ts_publication)
        _retire_buffer_path(t.tuner_id, retired_path)
        return True

    @staticmethod
    def start_stream(tuner_id: str, channel_id: str, peer_ip: str,
                     output_format: Optional[str] = None, *,
                     source: Optional[StreamSource] = None,
                     lineup_entry: Optional[dict] = None) -> TunerSession:
        t = _state.tuners[tuner_id]
        now = time.monotonic()
        wall_now = time.time()
        if source is None:
            with _lineup_lock:
                ch_entry       = lineup_entry if lineup_entry is not None else UPSTREAM_LINEUP.get(channel_id)
                if ch_entry is None:
                    raise LookupError('CHANNEL NOT FOUND')
                ch_name        = ch_entry.get("name", "Unknown")
                upstream_url   = ch_entry.get("url",  "")
                epg_channel_id = str(ch_entry.get("tvg_id") or channel_id).strip()
        else:
            channel_id = source.source_id
            ch_name, upstream_url, epg_channel_id = source.name, source.url, source.xmltv_id

        selected_format = "ts"
        session_settings = SessionSettings.from_config(CFG, selected_format)
        lifecycle_start_program = get_lifecycle_program(
            channel_id,
            "start",
            when=wall_now,
            epg_channel_id=epg_channel_id,
        )
        lifecycle_start_title = str(
            lifecycle_start_program.get("title", "")
        )

        with t.lock:
            entry_session_gen = t.session_gen
            entry_writer_gen = t.writer_gen
            terminating = t.lifecycle == StreamState.TERMINATING
            cleanup_owned = t.cleanup_scheduled
        if APP.shutdown_event.is_set():
            raise RuntimeError("XCstream shutdown is in progress")
        if cleanup_owned:
            raise RuntimeError(
                f"{tuner_id} backend teardown is still owned by its finalizer; "
                "refusing to overlap media generations"
            )
        prior_generation_retired = False
        if terminating:
            # A new owner may arrive during a slow FFmpeg flush. Serialize the
            # old generation completely before reusing its slot and paths.
            if not Engine.kill_backend(
                t,
                final=True,
                expected_session_gen=entry_session_gen,
                expected_writer_gen=entry_writer_gen,
            ):
                raise RuntimeError(
                    f"{tuner_id} backend teardown is still in progress; "
                    "refusing to overlap media generations"
                )
            prior_generation_retired = True
            with t.lock:
                entry_session_gen = t.session_gen
                entry_writer_gen = t.writer_gen

        with t.lock:
            old_validator = t.validator
            old_settings = (
                t.settings
                or SessionSettings.from_config(CFG, t.output_format)
            )
        if old_validator is not None:
            if not old_validator.stop_monitoring(
                wait=_validator_drain_timeout(old_settings),
            ):
                raise RuntimeError(
                    f"{tuner_id} previous validator is still using its "
                    "retired media generation"
                )

        with t.lock:
            if (
                APP.shutdown_event.is_set()
                or t.cleanup_scheduled
                or t.session_gen != entry_session_gen
                or t.writer_gen != entry_writer_gen
                or t.lifecycle == StreamState.TERMINATING
                or (
                    t.status == "DEAD"
                    and not prior_generation_retired
                )
            ):
                raise RuntimeError(
                    f"{tuner_id} lifecycle changed during stream admission; "
                    "refusing to overlap media generations"
                )
            if source is None and getattr(_state, 'native_pool', None) is not None:
                t.native_route = _state.native_pool.admit(channel_id, ch_entry)
                upstream_url = t.native_route.url
            t.session_gen      += 1
            session_generation = t.session_gen
            t.ever_secured_upstream = False
            t.continuity_clock.reset(session_generation)
            t.continuity_bridge_active = False
            t.continuity_bridge_announced = False
            t.continuity_fallback_rejoin = False
            t.continuity_bridge_attempted_writer_gen = 0
            t.ts_public_mode = "LIVE"
            t.ts_continuity_proc = None
            t.ts_continuity_token = 0
            t.ts_upstream_bytes_total = 0
            t.ts_continuity_bytes_total = 0
            t.ts_rejoin_skip_until = 0
            t.ts_continuity_profile = None
            t.ts_reentry_observer = None
            t.ts_bridge_worker = None
            t.ts_bridge_video = None
            t.ts_bridge_audio = None
            t.ts_handoff = None
            admission_writer_gen = t.writer_gen
            t.lifecycle         = StreamState.STARTING
            t.settings          = session_settings
            t.channel_name      = ch_name
            t.upstream_url      = upstream_url
            t.stream_mark       = ""
            t.direct_source     = source
            t.channel_id        = channel_id
            t.status            = "TUNING"
            t.recovery_display_streaming = False
            t.secured           = False
            t.map_started_at    = now
            t.session_start     = now
            t.stall_count = t.last_size = 0
            t.stall_since = None
            t.source_return_after = 0.0
            t.return_to_slate_on_failure = False
            t.codec_strikes       = 0
            t.respawn_after       = 0.0
            t.respawn_session_gen = 0
            t.respawn_writer_gen  = 0
            t.respawn_mode        = "UPSTREAM"
            t.stream_bps          = 0.0
            t.codec_retry_at      = 0.0
            t.validator_dead_air  = False
            t.validator           = None
            t.ffmpeg_stderr_fatal = False
            t.resolved_audio_output = None
            t.matched_slate_profile = None
            t.active_slate_profile = None
            t.slate_provenance = None
            t.profile_first_writer_gen = t.writer_gen + 1
            t.validator_fault     = ""
            t.validator_commit_count = 0
            t.validator_last_commit = 0.0
            t.validator_last_progress = 0.0
            t.validator_progress_out_us = 0
            t.timeline_next_us     = 0
            t.timeline_offset_us   = 0
            t.ffmpeg_media_health  = ""
            t.ffmpeg_media_health_at = 0.0
            t.validator_fault_at  = 0.0
            t.writer_bytes_total = 0
            t.watchdog_committed_bytes = 0
            t.writer_last_commit = 0.0
            t.buffer_bytes        = 0
            t.client_heartbeat    = now
            t.media_heartbeat     = now
            t.cleanup_scheduled   = False
            t.active_recovery_token = 0
            t.backend_mode        = "UPSTREAM"
            t.recovery_pending    = False
            t.recovery_fault_at   = 0.0
            t.recovery_reason     = ""
            t.recovery_log_origin = ""
            t.last_recovery_secs  = 0.0
            t.session_recovery_seconds = 0.0
            t.session_absorbed = t.session_recoveries = 0
            t.slate_since = None
            t.slate_vcodec = t.slate_acodec = "---"
            t.slate_bps = 0.0
            t.stall_writer_gen    = 0
            t.storage_generation += 1
            session_storage_generation = t.storage_generation
            t.last_vcodec         = "---"
            t.last_acodec         = "---"
            t.quick_reopens       = 0
            t.reader_at, t.had_picture, t.watch_reopens = None, False, 0
            t.source_pause, t.source_apart, t.source_tracks, t.long_look, t.source_path = 0.0, 0.0, 0, False, ""
            t.lifecycle_start_title = lifecycle_start_title
            t.epg_channel_id = epg_channel_id
            t.lifecycle_start_title_until = (
                float(lifecycle_start_program.get("stop", wall_now))
            )
            t.downstream_drop_recorded = False
            t.writer_wrap_event.clear()
            t.writer_restart_event.clear()
            try:
                Engine._prepare_session_storage(t, selected_format)
            except Exception:
                t.channel_name = t.channel_id = t.upstream_url = ""
                t.direct_source = None
                t.dispatch_link = None
                if t.native_route is not None:
                    t.native_route.release()
                    t.native_route = None
                t.epg_channel_id = ""
                t.lifecycle = StreamState.IDLE
                t.status = "IDLE"
                raise

        with _state.lock: _state.sessions_total += 1
        log(
            f"{_lp(tuner_id, t, 'start')}  Peer {peer_ip} requested stream",
            "INFO",
            hud_silent=True,
        )
        log(
            f"{_lp(tuner_id, t, 'start')}  Resolved output → {output_mode_description(selected_format)}",
            "INFO",
            display_msg=(
                f"{_lp(tuner_id, t, 'start')}  STARTING — "
                f"{output_mode_description(selected_format)}"
            ),
            acquisition=(tuner_id, session_generation, admission_writer_gen,
                         'STARTING', _lp(tuner_id, t, 'start'),
                         output_mode_description(selected_format)),
        )
        if selected_format == "ts":
            Engine._start_ts_public_writer(
                t,
                session_generation,
                session_settings,
            )

        if not upstream_url:
            log(f"{_lp(tuner_id, t, 'start')}  CHANNEL NOT FOUND — ID '{channel_id}' not in lineup; spawning Slate", "WARN")
            with t.lock: _enter_slate_outage(t)
            Engine._spawn_backend(
                tuner_id,
                mode="SLATE",
                expected_session_gen=session_generation,
                expected_writer_gen=admission_writer_gen,
            )
            return t

        resolved_audio = resolve_session_audio_output(
            selected_format,
            upstream_url,
            settings=session_settings,
        )
        with t.lock:
            if (
                t.session_gen != session_generation or
                t.storage_generation != session_storage_generation or
                t.channel_id != channel_id or
                t.status in ("IDLE", "DEAD") or
                t.lifecycle == StreamState.TERMINATING
            ):
                return t
            t.resolved_audio_output = resolved_audio
            # Source inspection is intentionally outside the existing map
            # deadline. Only producer acquisition time counts as map time.
            t.map_started_at = time.monotonic()

        Engine._spawn_backend(
            tuner_id,
            mode="UPSTREAM",
            expected_session_gen=session_generation,
            expected_writer_gen=admission_writer_gen,
        )
        return t

    @staticmethod
    def _spawn_backend(
        tuner_id: str,
        mode: str = "UPSTREAM",
        *,
        expected_session_gen: Optional[int] = None,
        expected_writer_gen: Optional[int] = None,
        recovery_token: Optional[int] = None,
    ) -> bool:
        """Claim and launch one producer generation with a total failure funnel.

        Command construction, validator startup, and Thread.start() can all
        fail after the writer generation advances. No such exception may
        escape to an older recovery ticket: this wrapper tears down the newly
        claimed generation and publishes a retry owned by that exact current
        generation.
        """
        t = _state.tuners[tuner_id]
        spawn_context: dict[str, object] = {}
        with t.lock:
            entry_session_gen = t.session_gen
            entry_writer_gen = t.writer_gen
        try:
            return Engine._spawn_backend_owned(
                tuner_id,
                mode=mode,
                expected_session_gen=expected_session_gen,
                expected_writer_gen=expected_writer_gen,
                recovery_token=recovery_token,
                _spawn_context=spawn_context,
            )
        except Exception as exc:
            failure = safe_exception_summary(exc)
            claimed_session_gen = spawn_context.get("session_gen")
            claimed_writer_gen = spawn_context.get("writer_gen")
            claimed_writer_done = spawn_context.get("writer_done_event")
            generation_claimed = isinstance(claimed_writer_gen, int)
            if generation_claimed and isinstance(
                claimed_writer_done,
                threading.Event,
            ):
                # This exact writer either never started or failed during its
                # Thread.start boundary. Release only its captured drain fence,
                # even if stop/shutdown has already installed a successor event.
                claimed_writer_done.set()
            with t.lock:
                current_session_gen = t.session_gen
                current_writer_gen = t.writer_gen
                settings = (
                    t.settings
                    or SessionSettings.from_config(CFG, t.output_format)
                )
                still_owned = (
                    not APP.shutdown_event.is_set()
                    and current_session_gen == entry_session_gen
                    and t.status not in ("IDLE", "DEAD")
                    and (
                        (
                            claimed_session_gen is not None
                            and claimed_writer_gen is not None
                            and current_session_gen == claimed_session_gen
                            and current_writer_gen == claimed_writer_gen
                        )
                        or (
                            claimed_session_gen is None
                            and claimed_writer_gen is None
                            and current_writer_gen == entry_writer_gen
                        )
                    )
                    and (
                        expected_session_gen is None
                        or current_session_gen == expected_session_gen
                    )
                    and (
                        recovery_token is None
                        or (
                            t.cleanup_scheduled
                            and t.active_recovery_token == recovery_token
                        )
                    )
                )
                writer_done_event = (
                    claimed_writer_done
                    if isinstance(claimed_writer_done, threading.Event) else
                    t.writer_done_event
                )
                current_proc = t.ffmpeg_proc
            if not still_owned:
                log(
                    f"{tuner_id}: Discarded stale {mode} setup failure "
                    f"({failure})",
                    "NOTE",
                    hud_silent=True,
                )
                return False

            if not generation_claimed and current_proc is not None:
                # No new generation was acquired, so this call has no right to
                # disturb an already-owned process.
                log(
                    f"{_lp(tuner_id, t)}  {mode} setup failed before "
                    f"generation admission; existing producer retained: {failure}",
                    "FAIL",
                )
                return False

            teardown_ok = True
            if generation_claimed:
                # A synchronous exception after generation admission can occur
                # only before a TS writer start completes. Mark that
                # never-started writer as drained so teardown can retire a
                # process that may already have been created.
                writer_done_event.set()
                try:
                    teardown_ok = Engine.kill_backend(
                        t,
                        expected_session_gen=current_session_gen,
                        expected_writer_gen=current_writer_gen,
                        recovery_token=recovery_token,
                    )
                except Exception as teardown_exc:
                    teardown_ok = False
                    log(
                        f"{_lp(tuner_id, t)}  {mode} setup teardown raised "
                        f"{safe_exception_summary(teardown_exc)}; "
                        "exact-generation cleanup retained",
                        "WARN",
                        hud_silent=True,
                    )
            if not teardown_ok:
                log(
                    f"{_lp(tuner_id, t)}  {mode} setup failed and teardown "
                    f"is still draining; exact-generation cleanup retained: "
                    f"{failure}",
                    "NOTE",
                    hud_silent=True,
                )
                Engine._handoff_setup_failure_cleanup(
                    t,
                    tuner_id=tuner_id,
                    mode=mode,
                    failure=failure,
                    session_gen=current_session_gen,
                    writer_gen=current_writer_gen,
                    settings=settings,
                    recovery_token=recovery_token,
                )
                return False

            Engine._publish_setup_failure(
                t,
                tuner_id=tuner_id,
                mode=mode,
                failure=failure,
                session_gen=current_session_gen,
                writer_gen=current_writer_gen,
                settings=settings,
                recovery_token=recovery_token,
            )
            return False

    @staticmethod
    def _spawn_backend_owned(
        tuner_id: str,
        mode: str = "UPSTREAM",
        *,
        expected_session_gen: Optional[int] = None,
        expected_writer_gen: Optional[int] = None,
        recovery_token: Optional[int] = None,
        _spawn_context: Optional[dict[str, object]] = None,
    ) -> bool:
        t = _state.tuners[tuner_id]
        with t.lock:
            if (
                APP.shutdown_event.is_set()
                or t.lifecycle == StreamState.TERMINATING
                or t.status in ("IDLE", "DEAD")
                or (
                    t.cleanup_scheduled
                    and (
                        recovery_token is None
                        or t.active_recovery_token != recovery_token
                    )
                )
                or (
                    expected_session_gen is not None
                    and t.session_gen != expected_session_gen
                )
                or (
                    expected_writer_gen is not None
                    and t.writer_gen != expected_writer_gen
                )
                or (
                    recovery_token is not None
                    and (
                        not t.cleanup_scheduled
                        or t.active_recovery_token != recovery_token
                    )
                )
            ):
                return False
            claimed_session_gen = t.session_gen
            if t.ts_timeline is not None and t.ts_timeline.partial_commit_pending:
                # Never abandon half of a public TS packet during replacement.
                # The existing setup-failure funnel retains this generation and
                # fixed pacing while its owned writer finishes the saved batch.
                raise RuntimeError('Awaiting completion of a partially committed public write')
            settings = (
                t.settings
                or SessionSettings.from_config(CFG, t.output_format)
            )
            previous_writer_gen = t.writer_gen
            fallback_rejoin = (
                mode == "UPSTREAM" and t.continuity_fallback_rejoin
            )
            timeline_offset_us = (
                0
                if fallback_rejoin else
                max(0, int(t.timeline_next_us))
                if previous_writer_gen > 0 and t.timeline_next_us > 0 else
                0
            )
            if fallback_rejoin:
                # UNKNOWN recovered-live freshness explicitly leaves advanced
                # timeline authority. The replacement generation starts in its
                # provider/container domain and advertises a discontinuity.
                t.timeline_next_us = 0
            t.lifecycle = StreamState.STARTING
            old_validator = t.validator
            t.last_size   = 0
            t.secured = False
            t.source_return_after = 0.0
            t.stall_count = 0
            t.writer_gen += 1
            my_gen = t.writer_gen
            t.slate_provenance = None
            if t.ts_timeline is None:
                t.ts_timeline = PublicationTimeline()
            t.ts_timeline.begin_generation(my_gen, origin_us=timeline_offset_us, source=(mode == 'UPSTREAM'))
            t.ts_pending_input = None
            if _spawn_context is not None:
                _spawn_context["session_gen"] = claimed_session_gen
                _spawn_context["writer_gen"] = my_gen
            writer_done_event = threading.Event()
            stderr_done_event = threading.Event()
            if _spawn_context is not None:
                _spawn_context["writer_done_event"] = writer_done_event
            # Storage events survive producer generations, including a wrap
            # that the same downstream reader has not yet acknowledged.
            writer_wrap_event = t.writer_wrap_event
            writer_restart_event = t.writer_restart_event
            t.writer_done_event = writer_done_event
            t.stderr_done_event = stderr_done_event
            t.writer_wrap_event = writer_wrap_event
            t.writer_restart_event = writer_restart_event
            writer_session_gen = claimed_session_gen
            t.validator_commit_count = 0
            t.validator_last_commit = 0.0
            t.validator_last_progress = 0.0
            t.validator_progress_out_us = 0
            t.writer_bytes_total = 0
            t.watchdog_committed_bytes = 0
            t.writer_last_commit = 0.0
            t.timeline_offset_us = timeline_offset_us
            t.continuity_clock.begin_generation(
                claimed_session_gen,
                my_gen,
                origin=media_time(timeline_offset_us, 1_000_000),
            )
            t.ffmpeg_media_health = ""
            t.ffmpeg_media_health_at = 0.0
            t.validator_dead_air = False
            t.validator_fault = ""
            t.validator_fault_at = 0.0
            t.backend_mode = mode
            t.stall_writer_gen = (
                my_gen
                if t.continuity_bridge_active
                and t.status in ("STALLED", "OUTAGE")
                and mode == "UPSTREAM"
                else 0
            )
            # Freeze every generation-owned input used while the lock is
            # released for command construction. A disconnect/new admission
            # may replace the TunerSession fields before the final Popen gate.
            output_format = t.output_format
            writer_path = t.buffer_file
            if mode == "UPSTREAM" and t.stream_mark and t.native_route is None and _PLAYERS is not None:
                t.upstream_url = _PLAYERS.current(t.stream_mark) or t.upstream_url  # the lineup can have another one since
            upstream_url = t.upstream_url
            upstream_proxy = t.direct_source.proxy_url if t.direct_source is not None else ""
            resolved_audio_output = t.resolved_audio_output
            matched_profile = t.matched_slate_profile
            t.profile_probe_clean = mode == 'UPSTREAM' and my_gen == t.profile_first_writer_gen
            t.upstream_profile_sample = (bytearray() if mode == 'UPSTREAM'
                                         and not t.profile_probe_clean else None)
        if old_validator is not None:
            if not old_validator.stop_monitoring(
                wait=_validator_drain_timeout(settings),
            ):
                raise RuntimeError(
                    "previous validator generation did not stop before "
                    "backend replacement"
                )
            with t.lock:
                if t.validator is old_validator:
                    t.validator = None

        validator: Optional[StreamValidator] = None
        if settings.validator_enabled:
            validator = StreamValidator(
                tuner_id,
                writer_path,
                settings,
                t,
                my_gen,
                timeline_offset_us=timeline_offset_us,
            )
            with t.lock:
                if (
                    t.session_gen != claimed_session_gen
                    or t.writer_gen != my_gen
                    or t.lifecycle == StreamState.TERMINATING
                    or t.status in ("IDLE", "DEAD")
                    or (
                        t.cleanup_scheduled
                        and (
                            recovery_token is None
                            or t.active_recovery_token != recovery_token
                        )
                    )
                ):
                    validator_rejected = True
                else:
                    validator_rejected = False
                    t.validator = validator
            if validator_rejected:
                validator.stop_monitoring()
                return False
            validator.start_monitoring()
        reentry_observer: Optional[PrivateTSReentryObserver] = None
        if (
            mode == "UPSTREAM"
            and output_format == "ts"
            and validator is not None
            and validator.mux_telemetry is not None
        ):
            reentry_observer = PrivateTSReentryObserver(
                my_gen,
                timeline_origin=media_time(timeline_offset_us, 1_000_000),
            )
            with t.lock:
                if (
                    t.session_gen != claimed_session_gen
                    or t.writer_gen != my_gen
                    or t.status in ("IDLE", "DEAD")
                ):
                    reentry_rejected = True
                else:
                    reentry_rejected = False
                    previous_reentry = t.ts_reentry_observer
                    t.ts_reentry_observer = reentry_observer
                    t.ts_upstream_bytes_total = 0
                    t.ts_rejoin_skip_until = 0
            if reentry_rejected:
                reentry_observer.stop(1.0)
                return False
            if previous_reentry is not None:
                previous_reentry.stop(1.0)
        progress_args = validator.progress_args if validator is not None else []
        mux_telemetry_args = (
            validator.mux_telemetry_args
            if validator is not None and mode == "UPSTREAM" else
            []
        )
        audio_output: Optional[AudioOutput] = None
        source_watch: Optional[_SourceWatch] = None
        looked_long = False

        if mode == "UPSTREAM":
            is_http = upstream_url.lower().startswith("http")
            source_kind = _source_kind(upstream_url) if is_http else ""
            path = upstream_url.partition("?")[0]
            if t.source_path != path:
                t.source_path, t.source_pause, t.source_apart, t.source_tracks, t.long_look = path, 0.0, 0.0, 0, False
            is_hls = source_kind.startswith("hls")
            input_url = _best_quality(upstream_url, settings.upstream_user_agent) if source_kind == "hls, several" and not upstream_proxy else upstream_url
            # One connection: no second one for the end of what the provider sends as a file, or for the next piece.
            # Direct takes files too, and an MP4 cannot be read without that.
            input_args = (["-http_multiple", "0"] if is_hls else ["-seekable", "0"] if is_http and t.direct_source is None else [])
            short_look = t.had_picture and not is_hls and not t.long_look
            looked_long, t.long_look = t.long_look, False
            if short_look:
                input_args += ["-analyzeduration", "1000000"]  # it is known. FFmpeg would look at it for 5 s, and nothing would play
            ua_args = (["-user_agent", settings.upstream_user_agent] if is_http and settings.upstream_user_agent else [])
            # No -reconnect options. FFmpeg takes every answer without a length for one that broke off,
            # and opens it again at once: "stream unavailable" as text is then asked for thousands of
            # times a second, and so is an HLS list with -reconnect_at_eof. Recovery reopens a source,
            # with its waits, or at once after a while of video: see _reopen_ended().
            proxy_args = ["-http_proxy", upstream_proxy] if upstream_proxy else []

            # The beta product has one provider-video contract: pass-through/remux.
            # Legacy Config fields remain parseable but cannot affect this path.
            video_args = ["-c:v", "copy"]
            encoded_video = False

            alignment_args = Engine._segment_alignment_args(
                t,
                encoded_video,
                settings=settings,
                output_format=output_format,
                video_accel=HWAccel.NONE,
            )
            audio_output = (
                resolved_audio_output or
                resolve_audio_output(
                    output_format,
                    settings=settings,
                )
            )
            output_args = Engine._mux_output_args(
                t,
                encoded_video,
                settings=settings,
                output_format=output_format,
            )
            timeline_args = Engine._timeline_output_args(timeline_offset_us)

            cmd = [
                settings.ffmpeg_path, "-y", "-nostdin", "-hide_banner", "-nostats", "-v", "level+info",  # see _SourceWatch
                *ua_args, *proxy_args,
                # Preserve valid source DTS. Discarding it makes non-seekable
                # HEVC/B-frame input invent/clamp decode timestamps at startup.
                "-fflags",           "+genpts+discardcorrupt",
                "-avoid_negative_ts","make_non_negative",
                *input_args,
                "-i",                input_url,
                *([] if is_hls else _SOURCE_TRACKS),  # of several qualities FFmpeg takes the best by itself
                *video_args,
                *audio_output.args,
                *timeline_args,
                *alignment_args,
                "-video_track_timescale", "90000",
                "-metadata",         "comment=xcstream_engine",
                *progress_args,
                *mux_telemetry_args,
                *output_args,
            ]
            log(
                f"{_lp(tuner_id, t, 'start')}  Spawning UPSTREAM pipeline",
                "INFO",
                hud_silent=True,
            )
        else:
            with t.lock:
                slate_codec = ('hevc' if t.ts_timeline is not None
                               and t.ts_timeline.source_codec == 'hevc' else 'h264')
            selection = (MATCHED_SLATE_CACHE.select(matched_profile)
                         if MATCHED_SLATE_CACHE is not None and matched_profile is not None else None)
            matched_asset = selection.path if selection is not None else None
            slate_kind = selection.kind if selection is not None else 'FIXED_DEFAULT'
            slate_reason = (selection.reason if selection is not None else
                'no compatible matched asset available: no valid matched asset for this profile')
            if matched_asset is not None:
                slate_codec = matched_profile.video_codec
            selected_profile = matched_profile if matched_asset is not None else SlateProfile(
                slate_codec, 1280, 720, '30', 'yuv420p', 8, 'aac', 48000, 'stereo', 2)
            slate_label = (f'{selected_profile.video_codec.upper()}/{selected_profile.audio_codec.upper()} '
                           f'{SLATE_KINDS[slate_kind]}')
            output_args = Engine._mux_output_args(
                t,
                encoded_video=False,
                settings=settings,
                output_format=output_format,
            )
            timeline_args = Engine._timeline_output_args(timeline_offset_us)
            cmd = _cached_slate_remux_command(
                settings,
                codec=slate_codec,
                matched_asset=matched_asset,
                output_args=output_args,
                progress_args=progress_args,
                timeline_args=timeline_args,
            )
            log(
                f"{_lp(tuner_id, t, 'start')}  "
                f"Spawning Slate → {selected_profile.description}",
                "INFO",
                display_msg=f"{_lp(tuner_id, t, 'start')}  Spawning Slate",
                hud_silent=True,
            )

        if mode == "SLATE":
            pipeline_path = f"cached {slate_label}"
            audio_label = f'{matched_profile.audio_codec.upper()} (silent)' if matched_asset is not None else 'AAC (silent)'
        else:
            pipeline_path = "Pass-through"
            audio_label = audio_output.label
        output_path = "bounded MPEG-TS ring"
        input_scheme = (
            (urlsplit(upstream_url).scheme.upper() or "LOCAL")
            if mode == "UPSTREAM" else "LOCAL"
        )
        if audio_output is not None and audio_output.reason:
            log(
                f"{_lp(tuner_id, t, 'start')}  Audio resolution → "
                f"{audio_output.label} ({audio_output.reason})",
                "NOTE",
                hud_silent=True,
            )
        log(
            f"{_lp(tuner_id, t, 'start')}  Pipeline → {input_scheme} input | "
            f"{pipeline_path} | audio {audio_label} | {output_path}",
            "NOTE",
            hud_silent=True,
        )

        spawn_error: Optional[str] = None
        spawn_aborted = False
        with t.lock:
            if (
                APP.shutdown_event.is_set()
                or t.session_gen != claimed_session_gen
                or t.writer_gen != my_gen
                or t.lifecycle == StreamState.TERMINATING
                or t.status in ("IDLE", "DEAD")
                or (
                    t.cleanup_scheduled
                    and (
                        recovery_token is None
                        or t.active_recovery_token != recovery_token
                    )
                )
                or (
                    recovery_token is not None
                    and (
                        not t.cleanup_scheduled
                        or t.active_recovery_token != recovery_token
                    )
                )
            ):
                spawn_aborted = True
            else:
                try:
                    proc = _spawn_ffmpeg_process(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        bufsize=0,
                        **ManagedProcess.spawn_group_kwargs(),
                    )
                    t.ffmpeg_proc = proc
                    t.active_slate_profile = matched_profile if mode == 'SLATE' and matched_asset is not None else None
                    t.slate_provenance = (claimed_session_gen, my_gen, slate_kind, slate_reason) if mode == 'SLATE' else None
                    t.encoder_identity = _encoder_identity(
                        cmd,
                        HWAccel.NONE,
                        "outage" if mode == "SLATE" else "provider",
                    )
                    t.lifecycle = StreamState.RUNNING
                    t.respawn_after = 0.0
                    t.respawn_session_gen = 0
                    t.respawn_writer_gen = 0
                    t.respawn_mode = "UPSTREAM"
                    _proc_snap = proc
                    if mode == "UPSTREAM" and is_http:
                        source_watch = _SourceWatch(proc, upstream_url, source_kind, t.had_picture, t.source_tracks if short_look else 0, t.source_pause, t.source_apart)
                except Exception as exc:
                    t.ffmpeg_proc = None
                    t.lifecycle = StreamState.STARTING
                    spawn_error = f"{type(exc).__name__}: {exc}"

        if spawn_aborted:
            if validator is not None:
                validator_drained = validator.stop_monitoring(
                    wait=_validator_drain_timeout(settings),
                )
                with t.lock:
                    if validator_drained and t.validator is validator:
                        t.validator = None
                if not validator_drained:
                    raise RuntimeError(
                        "aborted validator generation did not drain"
                    )
            writer_done_event.set()
            return False

        if spawn_error:
            if validator is not None:
                validator_drained = validator.stop_monitoring(
                    wait=_validator_drain_timeout(settings),
                )
                with t.lock:
                    if validator_drained and t.validator is validator:
                        t.validator = None
                if not validator_drained:
                    raise RuntimeError(
                        "failed-spawn validator generation did not drain"
                    )
            writer_done_event.set()
            now_f = time.monotonic()
            with t.lock:
                if (
                    t.session_gen != claimed_session_gen
                    or t.writer_gen != my_gen
                    or t.status in ("IDLE", "DEAD")
                    or (
                        recovery_token is not None
                        and (
                            not t.cleanup_scheduled
                            or t.active_recovery_token != recovery_token
                        )
                    )
                ):
                    return False
            Engine._publish_setup_failure(
                t, tuner_id=tuner_id, mode=mode, failure=spawn_error,
                session_gen=claimed_session_gen, writer_gen=my_gen,
                settings=settings, recovery_token=recovery_token,
            )
            log(f"{_lp(tuner_id, t, 'start')}  Failed to spawn {mode} backend: {spawn_error}", "FAIL")
            return False

        if mode in ("UPSTREAM", "SLATE"):
            def stderr_owner() -> None:
                try:
                    if source_watch is not None: _stderr_reader(tuner_id, _proc_snap, my_gen, validator, source_watch)
                    else: _stderr_reader(tuner_id, _proc_snap, my_gen, validator)
                finally:
                    stderr_done_event.set()

            threading.Thread(
                target=stderr_owner,
                daemon=True,
                name=f"stderr-{tuner_id}",
            ).start()
        else:
            stderr_done_event.set()

        def upstream_drain() -> None:
            proc = _proc_snap
            if not proc or not proc.stdout:
                writer_done_event.set()
                return
            try:
                # Producer replacement does not recreate the session ring.
                # Only the public storage owner may request a reader reset.
                while True:
                    with t.lock:
                        if (
                            t.session_gen != writer_session_gen
                            or t.writer_gen != my_gen
                            or t.status in ("IDLE", "DEAD")
                        ):
                            break
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        return
                    with t.lock:
                        if (
                            t.session_gen != writer_session_gen
                            or t.writer_gen != my_gen
                            or t.status in ("IDLE", "DEAD")
                        ):
                            break
                        logical_start = t.ts_upstream_bytes_total
                        t.ts_upstream_bytes_total += len(chunk)
                        if t.upstream_profile_sample is not None:
                            remaining = 1024 * 1024 - len(t.upstream_profile_sample)
                            if remaining > 0:
                                t.upstream_profile_sample.extend(chunk[:remaining])
                        bridge_owned = t.ts_public_mode in (
                            "CONTINUITY",
                            "REENTRY_PENDING",
                        )
                    item = ("UPSTREAM", my_gen, 0, logical_start, chunk)
                    if bridge_owned:
                        try:
                            t.ts_public_queue.put_nowait(item)
                        except queue.Full:
                            if reentry_observer is not None:
                                reentry_observer.invalidate(
                                    my_gen,
                                    "private upstream queue capacity exceeded",
                                )
                        continue
                    while True:
                        try:
                            t.ts_public_queue.put(item, timeout=0.25)
                            break
                        except queue.Full:
                            with t.lock:
                                if (
                                    t.session_gen != writer_session_gen
                                    or t.writer_gen != my_gen
                                    or t.status in ("IDLE", "DEAD")
                                ):
                                    break

                # Final stop fenced publication. Keep the sole reader on this
                # retired pipe so FFmpeg can flush while kill_backend waits.
                # A recovery/replacement must never enter this discard path.
                with t.lock:
                    final_stop = (
                        t.status == "DEAD" and t.lifecycle == StreamState.TERMINATING
                        and t.writer_gen != my_gen and t.ffmpeg_proc is proc
                        and t.writer_done_event is writer_done_event
                    )
                if final_stop:
                    while proc.stdout.read(65536):
                        pass
            except Exception as exc:
                log(f"{_lp(tuner_id, t)}  Upstream drain exception: {exc}", "WARN")
            finally:
                writer_done_event.set()

        def drain_then_reopen() -> None:
            opened_at = time.monotonic()
            upstream_drain()
            if mode == "UPSTREAM" and _proc_snap is not None:
                stderr_done_event.wait(2)
                if source_watch is not None:
                    with t.lock:
                        if t.session_gen == writer_session_gen:
                            if input_url != upstream_url and not source_watch.found and t.writer_gen == my_gen:  # not when the player left
                                if len(_NOT_ALONE) > 1000: _NOT_ALONE.clear()
                                _NOT_ALONE[upstream_url] = time.monotonic() + (3600 if source_watch.refused else 60)
                            t.had_picture = t.had_picture or source_watch.pictures > 0
                            t.source_pause, t.source_apart = source_watch.pause, source_watch.apart
                            t.long_look = source_watch.missed or looked_long and (not source_watch.mapped or source_watch.mapped >= t.source_tracks)  # it is late each time
                            if source_watch.pictures: t.source_tracks = source_watch.mapped
                Engine._reopen_ended(tuner_id, _proc_snap, writer_session_gen, my_gen, time.monotonic() - opened_at, source_watch)

        threading.Thread(
            target=drain_then_reopen,
            daemon=True,
            name=f"writer-{tuner_id}",
        ).start()
        return True

    @staticmethod
    def kill_backend(
        t: TunerSession,
        final: bool = False,
        *,
        expected_session_gen: Optional[int] = None,
        expected_writer_gen: Optional[int] = None,
        recovery_token: Optional[int] = None,
    ) -> bool:
        """Retire one exact process/writer generation without overlap."""
        with t.termination_lock:
            with t.lock:
                if (
                    (
                        expected_session_gen is not None
                        and t.session_gen != expected_session_gen
                    )
                    or (
                        expected_writer_gen is not None
                        and t.writer_gen != expected_writer_gen
                    )
                    or (
                        recovery_token is not None
                        and (
                            not t.cleanup_scheduled
                            or t.active_recovery_token != recovery_token
                        )
                    )
                ):
                    return False
                if not final and APP.shutdown_event.is_set():
                    return False
                if not final and t.status in ("IDLE", "DEAD"):
                    return False
                settings = (
                    t.settings
                    or SessionSettings.from_config(CFG, t.output_format)
                )
                session_generation = t.session_gen
                output_format = t.output_format
                was_stalled = t.status == "STALLED"
                bridge_active = bool(t.continuity_bridge_active)
                already_final_fenced = final and t.status == "DEAD"
                t.lifecycle = StreamState.TERMINATING
                # Final teardown invalidates every generation-scoped observer
                # before any blocking process or validator wait begins. This
                # is the storage-detach fence used by disconnect and shutdown.
                # A ticketed stop already advanced writer_gen before entering;
                # unticketed shutdown performs that fence exactly once here.
                if final:
                    t.status = "DEAD"
                    if expected_writer_gen is None and not already_final_fenced:
                        t.writer_gen += 1
                    if was_stalled:
                        t.stall_since = None
                        t.stall_writer_gen = 0
                teardown_generation = t.writer_gen
                validator = t.validator
                proc = t.ffmpeg_proc
                writer_done_event = t.writer_done_event
                stderr_done_event = t.stderr_done_event
                private_observer = t.ts_reentry_observer
            # Final teardown is already committed once DEAD is published. Clear
            # its active-stall presentation exactly once even if process drain
            # needs a later retry; non-final recovery clears on success below.
            if final and was_stalled and _state is not None:
                with _state.lock:
                    if _state.active_stalls > 0:
                        _state.active_stalls -= 1

            if final and output_format == "ts":
                Engine._stop_ts_publication(t)

            if private_observer is not None:
                private_observer.stop(1.0)
                with t.lock:
                    if t.ts_reentry_observer is private_observer:
                        t.ts_reentry_observer = None

            if validator is not None:
                validator.stop_monitoring()

            termination_exited = True
            if proc is not None:
                graceful_timeout = max(
                    settings.process_terminate_timeout_secs,
                    0.0,
                )
                termination = ManagedProcess.terminate_tree(
                    proc,
                    graceful_timeout=graceful_timeout,
                    force_timeout=1.0,
                    close_pipes=False,
                )
                termination_exited = termination.exited
                if not termination_exited:
                    log(
                        f"{_lp(t.tuner_id, t)}  Process-group teardown exceeded "
                        "its forced deadline; replacement spawn is fenced",
                        "WARN",
                        hud_silent=True,
                    )

            if not termination_exited:
                # Keep both the process handle and validator attached. A new
                # stream may retry this synchronous final teardown, but no
                # recovery worker is allowed to overlap the live process tree.
                return False

            stderr_drained = True
            if proc is not None:
                stderr_done_event.wait(timeout=1.0)
                if not stderr_done_event.is_set():
                    try:
                        stderr_pipe = getattr(proc, "stderr", None)
                        if stderr_pipe is not None:
                            stderr_pipe.close()
                    except OSError:
                        pass
                    stderr_done_event.wait(timeout=0.25)
                stderr_drained = stderr_done_event.is_set()
                if not stderr_drained:
                    log(
                        f"{_lp(t.tuner_id, t)}  FFmpeg stderr drain exceeded "
                        "its deadline; publication cutover is fenced",
                        "WARN",
                        hud_silent=True,
                    )

            if not stderr_drained:
                return False

            validator_drained = True
            if validator is not None:
                validator_drained = validator.stop_monitoring(
                    wait=_validator_drain_timeout(settings),
                )
                if not validator_drained:
                    log(
                        f"{_lp(t.tuner_id, t)}  Validator drain exceeded its "
                        "diagnostic deadline; storage retirement is fenced",
                        "WARN",
                        hud_silent=True,
                    )

            if not validator_drained:
                return False

            writer_drained = True
            if proc is not None:
                # Let the TS writer consume EOF and close before a new process
                # reuses its ring. A new writer owns the next generation.
                writer_done_event.wait(timeout=1.0)
                ManagedProcess.close_pipes(proc)
                writer_done_event.wait(timeout=0.25)
                writer_drained = writer_done_event.is_set()
                if not writer_drained:
                    log(
                        f"{_lp(t.tuner_id, t)}  Writer drain exceeded its "
                        "deadline; replacement spawn is fenced",
                        "WARN",
                        hud_silent=True,
                    )

            if not writer_drained:
                return False


            clear_stall = False
            with t.lock:
                if t.validator is validator:
                    t.validator = None
                if t.ffmpeg_proc is proc:
                    t.ffmpeg_proc = None
                owns_generation = (
                    t.session_gen == session_generation
                    and t.writer_gen == teardown_generation
                    and t.lifecycle == StreamState.TERMINATING
                )
                if (
                    owns_generation
                    and was_stalled
                    and not final
                    and not bridge_active
                ):
                    t.stall_since = None
                    t.stall_writer_gen = 0
                    clear_stall = True
                if owns_generation:
                    # A final teardown must also stop long-lived TS request
                    # handlers, whose delivery loops use status as their exit
                    # fence. Recovery teardown preserves the prior semantic
                    # state, except a cleared STALLED generation returns to
                    # TUNING while its replacement is admitted.
                    if final:
                        t.status = "DEAD"
                    elif was_stalled and not bridge_active:
                        t.status = "TUNING"
                    t.lifecycle = StreamState.IDLE if final else StreamState.STARTING
            if clear_stall and _state is not None:
                with _state.lock:
                    if _state.active_stalls > 0:
                        _state.active_stalls -= 1
            return True

    @staticmethod
    def _evacuate_buffer(
        t: TunerSession,
        *,
        shutdown_owned: bool = False,
    ) -> None:
        """Retire this session ring without blocking a replacement generation."""
        path = t.buffer_file
        _retire_buffer_path(
            t.tuner_id,
            path,
            shutdown_owned=shutdown_owned,
        )

    @staticmethod
    def _complete_stream_stop(
        t: TunerSession,
        ticket: RecoveryTicket,
        retired_path: Path,
        log_prefix: str,
    ) -> bool:
        """Retire and reset only the final-stop generation owned by ticket."""
        with t.lock:
            if (
                not Engine._ticket_current_locked(
                    t,
                    ticket,
                    allow_dead=True,
                )
                or t.lifecycle != StreamState.IDLE
                or t.status != "DEAD"
            ):
                return False

        _retire_buffer_path(t.tuner_id, retired_path)

        with t.lock:
            if (
                t.session_gen != ticket.session_gen
                or t.writer_gen != ticket.writer_gen
                or t.active_recovery_token != ticket.token
                or not t.cleanup_scheduled
                or t.lifecycle != StreamState.IDLE
                or t.status != "DEAD"
            ):
                return False
            t.channel_name       = ""
            t.channel_id         = ""
            t.upstream_url       = ""
            t.direct_source      = None
            t.dispatch_link      = None
            if t.native_route is not None:
                t.native_route.release()
                t.native_route = None
            t.epg_channel_id     = ""
            t.stall_since        = None
            t.last_vcodec        = "---"
            t.last_acodec        = "---"
            t.stream_bps         = 0.0
            t.session_start      = 0.0
            t.ffmpeg_stderr_fatal = False
            t.resolved_audio_output = None
            t.matched_slate_profile = None
            t.active_slate_profile = None
            t.slate_provenance = None
            t.profile_first_writer_gen = 0
            t.profile_probe_clean = False
            t.upstream_profile_sample = None
            t.secured            = False
            t.last_size          = 0
            t.stall_count        = 0
            t.codec_strikes      = 0
            t.codec_retry_at     = 0.0
            t.respawn_after      = 0.0
            t.respawn_session_gen = 0
            t.respawn_writer_gen = 0
            t.respawn_mode       = "UPSTREAM"
            t.validator_dead_air = False
            t.validator_fault     = ""
            t.validator_commit_count = 0
            t.validator_last_commit = 0.0
            t.validator_last_progress = 0.0
            t.validator_progress_out_us = 0
            t.timeline_next_us     = 0
            t.timeline_offset_us   = 0
            t.ffmpeg_media_health  = ""
            t.ffmpeg_media_health_at = 0.0
            t.writer_bytes_total = 0
            t.watchdog_committed_bytes = 0
            t.writer_last_commit = 0.0
            t.validator_fault_at = 0.0
            t.buffer_bytes        = 0
            t.client_heartbeat    = 0.0
            t.media_heartbeat     = 0.0
            t.cleanup_scheduled   = False
            t.active_recovery_token = 0
            t.backend_mode         = "UPSTREAM"
            t.source_return_after = 0.0
            t.return_to_slate_on_failure = False
            t.recovery_pending     = False
            t.recovery_fault_at    = 0.0
            t.recovery_reason      = ""
            t.recovery_log_origin  = ""
            t.last_recovery_secs   = 0.0
            session_recovery_seconds = t.session_recovery_seconds
            absorbed, recoveries = t.session_absorbed, t.session_recoveries
            t.session_absorbed = t.session_recoveries = 0
            t.slate_since = None
            t.slate_vcodec = t.slate_acodec = "---"
            t.slate_bps = 0.0
            t.session_recovery_seconds = 0.0
            t.recovery_display_streaming = False
            t.stall_writer_gen     = 0
            t.lifecycle_start_title = ""
            t.lifecycle_start_title_until = 0.0
            t.downstream_drop_recorded = False
            t.continuity_clock.reset(t.session_gen)
            t.continuity_bridge_active = False
            t.continuity_bridge_announced = False
            t.continuity_fallback_rejoin = False
            t.continuity_bridge_attempted_writer_gen = 0
            t.writer_wrap_event.clear()
            t.writer_restart_event.clear()
            t.lifecycle = StreamState.IDLE
            t.status = "IDLE"

        stop_display = f"{log_prefix}  STREAM STOPPED — client disconnected"
        stop_disk = f"{log_prefix}  Stream stopped — client disconnected"
        operational_parts = []
        if absorbed:
            operational_parts.append(f"Absorbed {absorbed}")
        if recoveries:
            operational_parts.append(
                "Recovered " + _format_recovery_summary(recoveries, session_recovery_seconds)
            )
        if operational_parts:
            suffix = " — " + " | ".join(operational_parts)
            stop_disk += suffix
            stop_display += suffix
        log(
            stop_disk,
            "INFO",
            display_msg=stop_display,
            absorbed_end=(t.tuner_id, ticket.session_gen),
        )
        return True

    @staticmethod
    def stop_stream(tuner_id: str, *, expected_tuner=None, expected_session_gen=None) -> None:
        t = _state.tuners[tuner_id]
        with t.lock:
            # A retired HTTP handler must not stop a replacement session.
            if ((expected_tuner is not None and t is not expected_tuner)
                    or (expected_session_gen is not None and t.session_gen != expected_session_gen)):
                return
            if t.status == "IDLE" and t.lifecycle == StreamState.IDLE:
                return
            if t.status == "DEAD" and t.cleanup_scheduled:
                return
            was_stalled = t.status == "STALLED"
            already_fenced = (
                t.status == "DEAD"
                and t.lifecycle == StreamState.TERMINATING
            )
            if not already_fenced:
                # Invalidate the active session and writer exactly once. Any
                # older recovery worker loses S/W ownership immediately.
                t.session_gen += 1
                t.writer_gen += 1
            t.status = "DEAD"
            t.lifecycle = StreamState.TERMINATING
            t.recovery_sequence += 1
            token = t.recovery_sequence
            t.active_recovery_token = token
            t.cleanup_scheduled = True
            t.respawn_after = 0.0
            t.respawn_session_gen = 0
            t.respawn_writer_gen = 0
            t.respawn_mode = "UPSTREAM"
            session_gen = t.session_gen
            writer_gen = t.writer_gen
            settings = (
                t.settings
                or SessionSettings.from_config(CFG, t.output_format)
            )
            retired_path = t.buffer_file
            snap_ch_name = t.channel_name or "Unknown"
            snap_ch_id = t.channel_id
            snap_epg_channel_id = t.epg_channel_id
            snap_stop_at = time.time()
            snap_session_elapsed = max(0.0, time.monotonic() - t.session_start) if t.session_start > 0 else 0.0
            ticket = RecoveryTicket(
                tuner_id=tuner_id,
                session_gen=session_gen,
                writer_gen=writer_gen,
                token=token,
                settings=settings,
            )
        # Publish the existing generation fence/cleanup claim before doing any
        # diagnostics. Admission cannot reuse this tuner until the owned stop
        # completes. EPG/logging must never run under t.lock: admission
        # takes lineup -> state -> tuner and watchdog takes state -> tuner.
        snap_program = get_lifecycle_program(
            snap_ch_id,
            "stop",
            when=snap_stop_at,
            epg_channel_id=snap_epg_channel_id,
        ).get("title", "")
        snap_prefix = (
            f"{tuner_id}: {snap_ch_name} — {snap_program}"
            if snap_program and snap_program != snap_ch_name else
            f"{tuner_id}: {snap_ch_name}"
        )
        stop_program = _stop_event_title(snap_ch_id, snap_stop_at, snap_session_elapsed, snap_program,
                                         epg_channel_id=snap_epg_channel_id)
        stop_prefix = (
            f"{tuner_id}: {snap_ch_name} — {stop_program}"
            if stop_program and stop_program != snap_ch_name else
            f"{tuner_id}: {snap_ch_name}"
        )
        if was_stalled:
            with _state.lock:
                if _state.active_stalls > 0:
                    _state.active_stalls -= 1

        def after_kill(
            session: TunerSession,
            owned: RecoveryTicket,
        ) -> None:
            Engine._complete_stream_stop(
                session,
                owned,
                retired_path,
                stop_prefix,
            )

        try:
            stopped_now = Engine.kill_backend(
                t,
                final=True,
                expected_session_gen=session_gen,
                expected_writer_gen=writer_gen,
                recovery_token=token,
            )
        except Exception as exc:
            stopped_now = False
            log(
                f"{snap_prefix}  Immediate stream-stop teardown raised "
                f"{safe_exception_summary(exc)}; exact-generation retry retained",
                "WARN",
                hud_silent=True,
            )

        if stopped_now:
            try:
                after_kill(t, ticket)
            finally:
                Engine._release_recovery(t, ticket)
            return

        log(
            f"{snap_prefix}  Stream stop deferred — exact-generation "
            "teardown retry retained",
            "NOTE",
            hud_silent=True,
        )
        Engine._dispatch_recovery(
            ticket,
            "final-stop",
            after_kill,
            inline_fallback=True,
            final=True,
        )

    @staticmethod
    def kill_all_backends() -> bool:
        """Stop every producer before storage can be retired or detached."""
        if _state is None:
            return True
        with _state.lock: tuners = list(_state.tuners.values())
        if not tuners:
            return True
        process_snapshot = []
        teardown_bounds = []
        for t in tuners:
            with t.lock:
                process_snapshot.append(t.ffmpeg_proc)
                validator = t.validator
                settings = (
                    t.settings
                    or SessionSettings.from_config(CFG, t.output_format)
                )
                output_format = t.output_format
            process_bound = max(
                float(settings.process_terminate_timeout_secs),
                0.0,
            ) + 1.0
            teardown_bounds.append(
                process_bound + _validator_drain_timeout(settings) + 1.25
            )
            if validator is not None:
                try:
                    validator.stop_monitoring()
                except Exception as exc:
                    _record_internal_issue(
                        f"Final validator stop signal for {t.tuner_id} failed",
                        exc,
                        level="WARN",
                    )
        results = [False] * len(tuners)

        def kill_one(index: int, session: TunerSession) -> None:
            try:
                results[index] = Engine.kill_backend(session, final=True)
            except Exception as exc:
                results[index] = False
                _record_internal_issue(
                    f"Final backend teardown for {session.tuner_id} failed",
                    exc,
                    level="WARN",
                )

        threads: list[tuple[int, threading.Thread]] = []
        for index, tuner in enumerate(tuners):
            thread: Optional[threading.Thread] = None
            try:
                thread = threading.Thread(
                    target=kill_one,
                    args=(index, tuner),
                    daemon=True,
                    name=f"final-kill-{tuner.tuner_id}",
                )
                thread.start()
                threads.append((index, thread))
            except Exception as exc:
                # Thread creation is an optimization during shutdown, never a
                # prerequisite for correctness. Drain this tuner inline if no
                # worker was admitted; if a custom/runtime Thread.start both
                # started and raised, retain it for the normal join fence.
                if (
                    thread is not None
                    and bool(getattr(thread, "is_alive", lambda: False)())
                ):
                    threads.append((index, thread))
                else:
                    _record_internal_issue(
                        f"Final teardown worker for {tuner.tuner_id} failed; "
                        "using inline fallback",
                        exc,
                        level="WARN",
                    )
                    kill_one(index, tuner)
        graceful = max(teardown_bounds, default=3.0)
        deadline = time.monotonic() + graceful + 2.0
        for _, th in threads:
            th.join(timeout=max(0.0, deadline - time.monotonic()))

        retry_threads: list[threading.Thread] = []
        if any(th.is_alive() for _, th in threads) or not all(results):
            for proc in process_snapshot:
                if proc is None:
                    continue
                try:
                    alive = proc.poll() is None
                except Exception:
                    alive = True
                if alive:
                    try:
                        ManagedProcess.terminate_tree(
                            proc,
                            graceful_timeout=0.0,
                            force_timeout=1.0,
                        )
                    except Exception as exc:
                        _record_internal_issue(
                            "Forced final process-tree teardown failed",
                            exc,
                            level="WARN",
                        )
            force_deadline = time.monotonic() + 2.0
            for _, th in threads:
                if th.is_alive():
                    th.join(timeout=max(0.0, force_deadline - time.monotonic()))

            primary_threads = dict(threads)
            for index, tuner in enumerate(tuners):
                primary = primary_threads.get(index)
                if (primary is not None and primary.is_alive()) or results[index]:
                    continue
                retry: Optional[threading.Thread] = None
                try:
                    retry = threading.Thread(
                        target=kill_one,
                        args=(index, tuner),
                        daemon=True,
                        name=f"final-kill-retry-{tuner.tuner_id}",
                    )
                    retry.start()
                    retry_threads.append(retry)
                except Exception as exc:
                    if (
                        retry is not None
                        and bool(getattr(retry, "is_alive", lambda: False)())
                    ):
                        retry_threads.append(retry)
                    else:
                        _record_internal_issue(
                            f"Final teardown retry worker for {tuner.tuner_id} "
                            "failed; using inline fallback",
                            exc,
                            level="WARN",
                        )
                        kill_one(index, tuner)
            retry_deadline = time.monotonic() + 2.0
            for retry in retry_threads:
                retry.join(timeout=max(0.0, retry_deadline - time.monotonic()))

        processes_exited = True
        for proc in process_snapshot:
            if proc is None:
                continue
            try:
                processes_exited = processes_exited and proc.poll() is not None
            except Exception:
                processes_exited = False
        stopped = (
            not any(th.is_alive() for _, th in threads)
            and not any(th.is_alive() for th in retry_threads)
            and all(results)
            and processes_exited
        )
        return stopped

    @staticmethod
    def _schedule_stall_recycle(tuner_id: str, stall_age: float,
                                expected_session_gen: int, expected_writer_gen: int) -> None:
        ticket = Engine._claim_recovery(
            tuner_id, expected_session_gen=expected_session_gen,
            expected_writer_gen=expected_writer_gen,
            predicate=lambda session: (
                session.status == "STALLED" and session.stall_since is not None
                and time.monotonic() - session.stall_since >= (
                    session.settings or SessionSettings.from_config(CFG, session.output_format)
                ).stall_active_restart),
        )
        if ticket is None:
            return
        t = _state.tuners[tuner_id]
        log(f"{_lp(tuner_id, t)}  STALL PANIC — {stall_age:.0f}s without a "
            "committed media heartbeat; initiating restart", "WARN",
            hud_silent=True)
        def after_kill(session: TunerSession, owned: RecoveryTicket) -> None:
            Engine._queue_failed_producer(session, owned, "committed media heartbeat stalled", sustained=True)
        Engine._dispatch_recovery(ticket, "stall", after_kill)

    @staticmethod
    def _failed_producer_mode(t: TunerSession, settings: SessionSettings,
                              now: float, *, sustained: bool = False) -> str:
        """Mode-correct containment, without attempt counters or outage age."""
        if t.backend_mode == "SLATE" or t.return_to_slate_on_failure or sustained:
            return "SLATE"
        if not t.secured and now - t.map_started_at >= settings.stream_map_timeout:
            return "SLATE"
        if t.secured:
            t.map_started_at = now
        return "UPSTREAM"

    @staticmethod
    def _queue_failed_producer(t: TunerSession, owned: RecoveryTicket,
                               reason: str, *, sustained: bool = False) -> None:
        now = time.monotonic()
        with t.lock:
            if not Engine._ticket_current_locked(t, owned):
                return
            mode = Engine._failed_producer_mode(t, owned.settings, now, sustained=sustained)
            t.secured = False
            t.source_return_after = 0.0
            t.ffmpeg_stderr_fatal = False
            t.codec_strikes = 0
            t.codec_retry_at = 0.0
            if mode == "SLATE":
                if t.native_route is not None:
                    t.native_route.release()
                _enter_slate_outage(t)
            else:
                t.status = "TUNING"
        _record_backend_fault(t, reason, now, expected_session_gen=owned.session_gen,
                              expected_writer_gen=owned.writer_gen, recovery_token=owned.token)
        log(f"{_lp(owned.tuner_id, t)}  " + (
            "UPSTREAM OUTAGE — Spawning Slate" if mode == "SLATE" and t.backend_mode == "UPSTREAM"
            else f"{t.backend_mode} ENDED — Initiating restart"), "WARN",
            hud_silent=True)
        Engine._schedule_respawn(t, owned, owned.settings.drop_retry_delay, mode=mode)

    @staticmethod
    def _activate_sustained_ts_continuity(
        tuner_id: str,
        expected_session_gen: int,
        expected_writer_gen: int,
    ) -> bool:
        """Give only downstream TS publication to the existing slate path."""
        # Beta deliberately abstains here.  The former path was qualified only
        # through the provider TranscodeProfile; no independent pass-through
        # decoder-config seam proof exists yet.  This explicit product fence
        # preserves the conservative behavior without making it an accidental
        # consequence of a retired ``transcode_enabled`` setting.
        if not _PASS_THROUGH_SUSTAINED_REENTRY:
            return False
        t = _state.tuners[tuner_id]
        with t.lock:
            if (
                t.session_gen != expected_session_gen
                or t.writer_gen != expected_writer_gen
                or t.status != "STALLED"
                or t.output_format != "ts"
                or t.backend_mode != "UPSTREAM"
                or t.continuity_bridge_active
                or t.ts_public_mode != "LIVE"
                or t.ts_reentry_observer is None
                or t.ts_handoff is None
            ):
                return False
            settings = t.settings or SessionSettings.from_config(CFG, "ts")
            snapshot = t.continuity_clock.snapshot()
            observer = t.ts_reentry_observer
            profile = snapshot.profile
            token = t.ts_continuity_token + 1
        tp = TRANSCODE_PROFILE
        if (
            tp is None
            or not tp.enabled
            or profile is None
            or not profile.activation_ready
            or profile.has_b_frames != 0
            or profile.video_codec.lower() not in {"h264", "avc", "hevc", "h265"}
            or profile.audio_codec.lower() not in {"aac", "ac3", "eac3"}
            or profile.sample_rate != 48_000
            or profile.frame_rate is None
            or tp.accel != SLATE_HW_ACCEL
        ):
            return False
        if (
            snapshot.exact_audio is None
            or snapshot.exact_audio.generation != expected_writer_gen
        ):
            return False
        audio_start = snapshot.exact_audio.end
        if (
            snapshot.exact_video is not None
            and snapshot.exact_video.generation == expected_writer_gen
        ):
            video_start = snapshot.exact_video.end
        else:
            video = snapshot.video_estimate
            if (
                not video.known
                or video.cadence is None
                or video.uncertainty is None
                or video.uncertainty > video.cadence + Fraction(1, 90_000)
            ):
                return False
            # Latest plausible committed end: bounded remains bounded and may
            # only authorize this explicitly qualified one-frame TS hold.
            video_start = video.estimated_end + video.uncertainty
        if not observer.arm(
            expected_writer_gen,
            video_end=video_start,
            audio_end=audio_start,
        ):
            return False

        def publish_bridge_frontiers(
            generation: int,
            video: FrontierEstimate,
            audio: FrontierEstimate,
        ) -> None:
            with t.lock:
                if (
                    t.session_gen != expected_session_gen
                    or t.ts_continuity_token != generation
                    or t.ts_public_mode not in ("CONTINUITY", "REENTRY_PENDING")
                ):
                    return
                t.ts_bridge_video = video
                t.ts_bridge_audio = audio
                current_writer = t.writer_gen
                if video.known and audio.known:
                    common_end = min(video.estimated_end, audio.estimated_end)
                    t.timeline_next_us = max(
                        t.timeline_next_us,
                        int(common_end * 1_000_000) + 1,
                    )
            t.continuity_clock.observe_frontier_estimates(
                current_writer,
                video,
                audio,
            )

        bridge_worker = TSCoverageWorker(
            token,
            publish_bridge_frontiers,
            timeline_origin=min(video_start, audio_start),
            frame_rate=profile.frame_rate,
        )
        bridge_worker.start()
        try:
            audio_output = resolve_audio_output(
                "ts",
                for_slate=True,
                observed_codec=profile.audio_codec,
                validate_encoder=True,
                settings=settings,
            )
            output_args = [
                *Engine._segment_alignment_args(
                    t,
                    True,
                    settings=settings,
                    output_format="ts",
                    video_accel=tp.accel,
                ),
                *Engine._mux_output_args(
                    t,
                    True,
                    settings=settings,
                    output_format="ts",
                ),
            ]
            command = HWAccel.slate_cmd(
                tp,
                tp.accel,
                ffmpeg=settings.ffmpeg_path,
                output_args=output_args,
                audio_args=audio_output.args,
                continuity_profile=profile,
                video_start=video_start,
                audio_start=audio_start,
                strict_profile=True,
            )
            proc = _spawn_ffmpeg_process(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                **ManagedProcess.spawn_group_kwargs(),
            )
        except Exception:
            bridge_worker.stop(1.0)
            return False

        with t.lock:
            bridge_rejected = (
                t.session_gen != expected_session_gen
                or t.writer_gen != expected_writer_gen
                or t.status != "STALLED"
                or t.ts_public_mode != "LIVE"
            )
            if not bridge_rejected:
                t.ts_continuity_token = token
                t.ts_continuity_proc = proc
                t.bridge_encoder_identity = _encoder_identity(command, tp.accel, "strict bridge")
                t.ts_bridge_worker = bridge_worker
                t.ts_bridge_video = None
                t.ts_bridge_audio = None
                t.ts_continuity_bytes_total = 0
                t.ts_continuity_profile = profile
                t.ts_public_mode = "CONTINUITY"
                t.continuity_bridge_active = True
        if bridge_rejected:
            ManagedProcess.terminate_tree(
                proc, graceful_timeout=0.0, force_timeout=1.0,
            )
            bridge_worker.stop(1.0)
            return False

        def drain_continuity_stdout() -> None:
            if proc.stdout is None:
                return
            try:
                while True:
                    payload = proc.stdout.read(65536)
                    if not payload:
                        break
                    with t.lock:
                        current = (
                            t.session_gen == expected_session_gen
                            and t.ts_continuity_token == token
                            and t.ts_public_mode in (
                                "CONTINUITY",
                                "REENTRY_PENDING",
                            )
                        )
                    if not current:
                        break
                    while current:
                        try:
                            t.ts_public_queue.put(
                                ("CONTINUITY", expected_writer_gen, token, 0, payload),
                                timeout=0.25,
                            )
                            break
                        except queue.Full:
                            with t.lock:
                                current = (
                                    t.session_gen == expected_session_gen
                                    and t.ts_continuity_token == token
                                    and t.ts_public_mode in (
                                        "CONTINUITY",
                                        "REENTRY_PENDING",
                                    )
                                )
            finally:
                try:
                    if proc.stdout is not None:
                        proc.stdout.close()
                except OSError:
                    pass

        def drain_continuity_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for _line in proc.stderr:
                    pass
            except Exception:
                pass

        threading.Thread(
            target=drain_continuity_stdout,
            daemon=True,
            name=f"ts-continuity-{tuner_id}-{token}",
        ).start()
        threading.Thread(
            target=drain_continuity_stderr,
            daemon=True,
            name=f"ts-continuity-stderr-{tuner_id}-{token}",
        ).start()
        return True

    @staticmethod
    def _try_sustained_ts_reentry(
        tuner_id: str,
        expected_session_gen: int,
        expected_writer_gen: int,
    ) -> bool:
        t = _state.tuners[tuner_id]
        with t.lock:
            if (
                t.session_gen != expected_session_gen
                or t.writer_gen != expected_writer_gen
                or t.status not in ("STALLED", "OUTAGE")
                or t.validator_dead_air
                or not t.continuity_bridge_active
                or t.ts_public_mode != "CONTINUITY"
                or t.ts_reentry_observer is None
                or t.ts_continuity_profile is None
                or t.ts_bridge_video is None
                or t.ts_bridge_audio is None
                or not t.ts_bridge_video.known
                or not t.ts_bridge_audio.known
            ):
                return False
            observer = t.ts_reentry_observer
            profile = t.ts_continuity_profile
            video_end = t.ts_bridge_video.estimated_end
            audio_end = t.ts_bridge_audio.estimated_end
            token = t.ts_continuity_token
        decision = observer.evaluate(
            expected_writer_gen,
            profile=profile,
            public_video_end=video_end,
            public_audio_end=audio_end,
        )
        if decision.state is not ReentryState.READY or decision.access_point is None:
            return False
        item = (
            "REJOIN",
            expected_writer_gen,
            token,
            decision.access_point.logical_start,
            decision.payload,
        )
        with t.lock:
            if (
                t.session_gen != expected_session_gen
                or t.writer_gen != expected_writer_gen
                or t.ts_continuity_token != token
                or t.ts_public_mode != "CONTINUITY"
            ):
                return False
            t.ts_rejoin_skip_until = (
                decision.access_point.logical_start + len(decision.payload)
            )
            t.ts_public_mode = "REENTRY_PENDING"
        try:
            t.ts_public_queue.put_nowait(item)
        except queue.Full:
            with t.lock:
                if (
                    t.session_gen == expected_session_gen
                    and t.writer_gen == expected_writer_gen
                    and t.ts_continuity_token == token
                    and t.ts_public_mode == "REENTRY_PENDING"
                ):
                    t.ts_public_mode = "CONTINUITY"
                    t.ts_rejoin_skip_until = 0
            return False
        return True

    @staticmethod
    def _check_sustained_ts_continuity(tuner_id: str) -> bool:
        """Fail back to the original pipe if the optional continuity process dies."""
        t = _state.tuners[tuner_id]
        with t.lock:
            proc = t.ts_continuity_proc
            if not t.continuity_bridge_active or proc is None:
                return True
            try:
                alive = proc.poll() is None
            except Exception:
                alive = False
            if alive:
                return True
            bridge_worker = t.ts_bridge_worker
            t.ts_bridge_worker = None
            t.ts_continuity_proc = None
            t.ts_public_mode = "LIVE"
            t.continuity_bridge_active = False
            t.ts_bridge_video = None
            t.ts_bridge_audio = None
        if bridge_worker is not None:
            bridge_worker.stop(1.0)
        log(
            f"{_lp(tuner_id, t)}  CONTINUITY FAILED — existing watchdog/fallback retained",
            "FAIL",
        )
        return False



    @staticmethod
    def _schedule_source_return(tuner_id: str, expected_session_gen: int,
                                expected_writer_gen: int) -> None:
        """Return using the existing owned ordinary producer replacement."""
        ticket = Engine._claim_recovery(
            tuner_id, expected_session_gen=expected_session_gen,
            expected_writer_gen=expected_writer_gen,
            predicate=lambda t: (t.backend_mode == "SLATE" and t.secured
                and t.status == "OUTAGE" and not t.validator_dead_air
                and t.source_return_after > 0 and time.monotonic() >= t.source_return_after),
        )
        if ticket is None:
            return
        t = _state.tuners[tuner_id]
        with t.lock:
            if Engine._ticket_current_locked(t, ticket) and t.native_route is not None:
                # Keep delivering the secured Slate if every slot is busy.
                if not t.native_route.take_next():
                    t.source_return_after = time.monotonic() + max(1, ticket.settings.drop_retry_delay)
                    Engine._release_recovery(t, ticket)
                    return
        def after_kill(session: TunerSession, owned: RecoveryTicket) -> None:
            with session.lock:
                if not Engine._ticket_current_locked(session, owned):
                    return
                if session.native_route is not None and session.upstream_url != session.native_route.url:
                    session.upstream_url = session.native_route.url
                    session.matched_slate_profile = None
                    session.last_vcodec = session.last_acodec = "---"
                session.status = "TUNING"
                session.secured = False
                session.source_return_after = 0.0
                session.return_to_slate_on_failure = True
                session.map_started_at = time.monotonic()
            Engine._spawn_backend(tuner_id, mode="UPSTREAM",
                expected_session_gen=owned.session_gen, expected_writer_gen=owned.writer_gen,
                recovery_token=owned.token)
        Engine._dispatch_recovery(ticket, "source-return", after_kill)

    @staticmethod
    def _wait_for_reader(t: TunerSession, end: int, stop: threading.Event) -> None:
        """Before the ring starts over. What the reader has not read by then is gone, and that is some of the last
        moments also of one that keeps up. One that is far behind is not waited for: the provider would have to wait too."""
        until = time.monotonic() + WRAP_WAIT
        while t.reader_at is not None and t.reader_at < end and time.monotonic() < until and not stop.is_set():
            time.sleep(0.005)

    @staticmethod
    def _reopen_ended(tuner_id: str, proc, session_gen: int, writer_gen: int, lasted: float,
                      watch: Optional[_SourceWatch] = None) -> None:
        """Open a source again at once when it ended or broke off after a while of video.

        Channels that play one file after another end after each, and a provider that drops a connection
        often needs a second or two. So three more tries follow, one second apart. Then it is left to the Watchdog
        and its waits, until it has played for a while again: no provider is ever asked in a loop."""
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return
        t = _state.tuners[tuner_id]
        with t.lock:
            if t.session_gen != session_gen or t.writer_gen != writer_gen: return
            why = watch.why if watch is not None else ""
            no_picture = why == "there is no picture" and not watch.pictures  # and there was none this time either
            played = (lasted >= PLAYED_OUT_AFTER and t.secured) or no_picture
            if played: t.watch_reopens = 0
            elif why and t.watch_reopens < QUICK_REOPENS:  # not for good, if it is another way each time
                t.watch_reopens += 1
                t.quick_reopens = max(1, t.quick_reopens)
            if played: t.quick_reopens = QUICK_REOPENS
            elif t.quick_reopens <= 0: return
            else: t.quick_reopens -= 1
        ticket = Engine._claim_recovery(tuner_id, expected_session_gen=session_gen, expected_writer_gen=writer_gen,
                                        predicate=lambda t: t.ffmpeg_proc is proc and t.backend_mode == "UPSTREAM"
                                        and not t.continuity_bridge_active)
        if ticket is None: return
        def after_kill(session: TunerSession, owned: RecoveryTicket) -> None:
            if no_picture:
                Engine._queue_failed_producer(session, owned, "the source has no picture", sustained=True)
                return
            if not played and not why and APP.wait(1.0): return
            now = time.monotonic()
            with session.lock:
                if not Engine._ticket_current_locked(session, owned): return
                session.status, session.secured, session.map_started_at = "TUNING", False, now
                session.source_return_after, session.ffmpeg_stderr_fatal = 0.0, False
                session.codec_strikes, session.codec_retry_at = 0, 0.0
            _record_backend_fault(session, "source ended", now, expected_session_gen=owned.session_gen,
                                  expected_writer_gen=owned.writer_gen, recovery_token=owned.token)
            log(f"{_lp(tuner_id, session)}  Source {'opened again: ' + why if why else 'ended — opening it again'}", "INFO", hud_silent=True)
            Engine._spawn_backend(tuner_id, mode="UPSTREAM", expected_session_gen=owned.session_gen,
                                  expected_writer_gen=owned.writer_gen, recovery_token=owned.token)
        Engine._dispatch_recovery(ticket, "source-ended", after_kill)

    @staticmethod
    def _schedule_process_ended_recycle(tuner_id: str, expected_session_gen: int,
                                        expected_writer_gen: int) -> None:
        ticket = Engine._claim_recovery(tuner_id,
            expected_session_gen=expected_session_gen, expected_writer_gen=expected_writer_gen,
            predicate=lambda t: t.ffmpeg_proc is not None and t.ffmpeg_proc.poll() is not None)
        if ticket is None:
            return
        def after_kill(session: TunerSession, owned: RecoveryTicket) -> None:
            # Preserve the dormant strict bridge's existing failure exit;
            # ordinary producer replacement does not activate that experiment.
            with session.lock:
                if not Engine._ticket_current_locked(session, owned):
                    return
                bridge_failed = session.continuity_bridge_active
            if bridge_failed:
                with session.lock:
                    if not Engine._ticket_current_locked(session, owned):
                        return
                    session.continuity_bridge_active = False
                    session.continuity_bridge_announced = False
                    session.continuity_fallback_rejoin = True
                    session.timeline_next_us = 0
                    session.status = "TUNING"
                    session.secured = False
                    session.map_started_at = time.monotonic()
                log(
                    f"{_lp(tuner_id, session)}  CONTINUITY FAILED — returning "
                    "through the existing recovery generation",
                    "FAIL",
                )
                Engine._spawn_backend(
                    tuner_id, mode="UPSTREAM",
                    expected_session_gen=owned.session_gen,
                    expected_writer_gen=owned.writer_gen,
                    recovery_token=owned.token,
                )
                return
            Engine._queue_failed_producer(session, owned, "producer process ended")
        Engine._dispatch_recovery(ticket, "process-ended", after_kill)

    @staticmethod
    def _schedule_stderr_fatal_recycle(tuner_id: str, expected_session_gen: int,
                                      expected_writer_gen: int) -> None:
        ticket = Engine._claim_recovery(tuner_id,
            expected_session_gen=expected_session_gen, expected_writer_gen=expected_writer_gen,
            predicate=lambda t: t.ffmpeg_stderr_fatal)
        if ticket is None:
            return
        t = _state.tuners[tuner_id]
        log(f"{_lp(tuner_id, t)}  Fatal media error (stderr) — Initiating restart", "WARN",
            hud_silent=True)
        def after_kill(session: TunerSession, owned: RecoveryTicket) -> None:
            Engine._queue_failed_producer(session, owned, "fatal media error")
        Engine._dispatch_recovery(ticket, "stderr-fatal", after_kill)

    @staticmethod
    def _publish_ts_stall(tuner_id: str, t: TunerSession) -> bool:
        """Publish one sustained MPEG-TS stall transition."""
        now = time.monotonic()
        with t.lock:
            if t.status in ("IDLE", "DEAD", "STALLED"):
                return False
            t.status = "STALLED"
            qualified_at = t.validator_fault_at
            t.stall_since = (
                qualified_at
                if qualified_at > 0.0 and qualified_at <= now else
                now
            )
            t.stall_writer_gen = t.writer_gen
            fault = t.validator_fault or "committed MPEG-TS media stopped advancing"
        with _state.lock:
            _state.active_stalls += 1
        prefix = _lp(tuner_id, t)
        log(
            f"{prefix}  STALLED — sustained {fault}; "
            "holding downstream continuity while the watchdog observes",
            "INFO",
            display_msg=(
                f"{prefix}  STALLED — continuity held; observing"
            ),
            hud_silent=True,
        )
        return True


    @staticmethod
    def watchdog_loop() -> None:
        # Snapshot membership under the registry lock, then inspect sessions one at
        # a time. Never hold the registry lock across a potentially slow restart.
        last_janitor_run = time.monotonic()
        while not APP.shutdown_event.is_set():
            with _state.lock: tuner_snapshot = list(_state.tuners.items())
            for tid, t in tuner_snapshot:
                try:
                    # The public consumer is session-owned, not producer-owned.
                    # Restore a confirmed dead consumer even while an owned
                    # producer retirement is draining a full bounded queue.
                    with t.lock:
                        public_failed = (
                            t.status not in ("IDLE", "DEAD", "PASS")
                            and t.ts_public_thread is not None
                            and not t.ts_public_thread.is_alive()
                            and not t.ts_public_stop.is_set()
                        )
                        public_session = t.session_gen
                        public_settings = t.settings
                    if public_failed and public_settings is not None:
                        Engine._start_ts_public_writer(t, public_session, public_settings)
                    with t.lock:
                        if (
                            t.status in ("IDLE", "DEAD", "PASS")
                            or t.lifecycle == StreamState.TERMINATING
                            or t.cleanup_scheduled
                        ):
                            continue
                        settings = t.settings or SessionSettings.from_config(CFG, t.output_format)
                        observed_session_gen = t.session_gen
                        observed_writer_gen = t.writer_gen
                        observed_lifecycle = t.lifecycle
                        # The established-stream stall policy needs a first
                        # upstream secure. Slate is always supervised normally.
                        supervise_stalls = t.ever_secured_upstream or t.backend_mode == "SLATE"

                    now_tick = time.monotonic()
                    if Engine._service_respawn(tid, t, now_tick):
                        continue

                    if (
                        supervise_stalls and
                        t.output_format == "ts" and
                        t.validator_dead_air and
                        t.status not in ("IDLE", "DEAD", "STALLED")
                    ):
                        Engine._publish_ts_stall(tid, t)

                    if supervise_stalls and t.status == "STALLED" and t.stall_since:
                        if t.output_format == "ts":
                            if t.continuity_bridge_active:
                                if Engine._check_sustained_ts_continuity(tid):
                                    Engine._try_sustained_ts_reentry(
                                        tid,
                                        observed_session_gen,
                                        observed_writer_gen,
                                    )
                            else:
                                Engine._activate_sustained_ts_continuity(
                                    tid,
                                    observed_session_gen,
                                    observed_writer_gen,
                                )

                        # stall_since is the first qualified internal fault,
                        # deliberately earlier than the debounced HUD state.
                        # Never slide the restart window forward on later
                        # producer activity that is not a complete recovery.
                        stall_age = time.monotonic() - t.stall_since
                        if stall_age >= settings.stall_active_restart:
                            Engine._schedule_stall_recycle(
                                tid,
                                stall_age,
                                observed_session_gen,
                                observed_writer_gen,
                            )
                            continue

                    with t.lock: proc_dead = t.ffmpeg_proc is not None and t.ffmpeg_proc.poll() is not None
                    if proc_dead:
                        Engine._schedule_process_ended_recycle(
                            tid,
                            observed_session_gen,
                            observed_writer_gen,
                        )
                        continue

                    if t.ffmpeg_stderr_fatal:
                        Engine._schedule_stderr_fatal_recycle(
                            tid,
                            observed_session_gen,
                            observed_writer_gen,
                        )
                        continue

                    if (t.backend_mode == "SLATE" and t.secured and t.status == "OUTAGE"
                            and not t.validator_dead_air and t.source_return_after > 0
                            and time.monotonic() >= t.source_return_after):
                        with t.lock:
                            if (t.session_gen, t.writer_gen) != (observed_session_gen, observed_writer_gen):
                                continue
                            link = getattr(t, 'dispatch_link', None)
                        if link is None or not link.hold_slate((observed_session_gen, observed_writer_gen)):
                            Engine._schedule_source_return(tid, observed_session_gen, observed_writer_gen)
                            continue

                    if not t.buffer_file.exists(): continue
                    try: sz = t.buffer_file.stat().st_size
                    except Exception as exc:
                        log(f"{_lp(tid, t)}  Buffer stat failed: {exc}", "WARN")
                        sz = t.last_size

                    with t.lock:
                        if (
                            t.session_gen != observed_session_gen
                            or t.writer_gen != observed_writer_gen
                            or t.lifecycle != observed_lifecycle
                            or t.cleanup_scheduled
                            or t.status in ("IDLE", "DEAD")
                        ):
                            continue
                        committed = t.writer_bytes_total
                        previous_committed = t.watchdog_committed_bytes
                        t.watchdog_committed_bytes = committed

                    if committed > previous_committed:
                        if t.secured and previous_committed > 0:
                            bd = committed - previous_committed
                            inst = bd / settings.check_interval
                            t.stream_bps = t.stream_bps * 0.75 + inst * 0.25
                            if t.backend_mode == "SLATE":
                                t.slate_bps = t.stream_bps

                        t.last_size   = sz
                        t.stall_count = 0

                        if not t.secured and not t.continuity_bridge_active:
                            if committed < settings.min_serve_bytes:
                                pass
                            else:
                                with t.lock:
                                    if (t.session_gen != observed_session_gen
                                            or t.writer_gen != observed_writer_gen
                                            or t.cleanup_scheduled or t.status in ("IDLE", "DEAD")):
                                        continue
                                    t.secured = True
                                    slate_ready = t.backend_mode == "SLATE"
                                    first_slate = slate_ready and t.slate_since is None
                                    if slate_ready:
                                        t.status = "OUTAGE"
                                        t.source_return_after = time.monotonic() + settings.drop_retry_delay
                                        if first_slate:
                                            t.slate_since = time.monotonic()
                                        t.slate_vcodec = ('HEVC' if t.ts_timeline is not None
                                                          and t.ts_timeline.source_codec == 'hevc' else 'H264')
                                        t.slate_acodec = "AAC"
                                        if t.active_slate_profile is not None:
                                            t.slate_vcodec = t.active_slate_profile.video_codec.upper()
                                            t.slate_acodec = t.active_slate_profile.audio_codec.upper()
                                        t.slate_bps = t.stream_bps
                                    else:
                                        t.ever_secured_upstream = True
                                        t.return_to_slate_on_failure = False
                                        t.status = "STREAMING"
                                        t.codec_strikes = 0
                                        t.codec_retry_at = 0.0
                                if slate_ready:
                                    if first_slate:
                                        _log_slate_activation(tid, t, observed_session_gen, observed_writer_gen)
                                    continue
                                log(
                                    f"{_lp(tid, t, 'start')}  Upstream secured "
                                    f"({sz // 1024} KB buffered) — serving payload",
                                    "INFO",
                                    display_msg=(
                                        f"{_lp(tid, t, 'start')}  UPSTREAM READY — "
                                        f"{sz // 1024} KB buffered"
                                    ),
                                    hud_silent=t.recovery_pending,
                                    acquisition=(tid, observed_session_gen, observed_writer_gen,
                                                 'BUFFERED', '', sz // 1024),
                                )
                                _record_recovery(t, "bounded MPEG-TS ring refilled",
                                    expected_session_gen=observed_session_gen,
                                    expected_writer_gen=observed_writer_gen)

                                _start_codec_probe(tid, t, observed_session_gen, observed_writer_gen, settings)
                        elif (t.codec_retry_at and t.codec_retry_at <= now_tick
                              and t.status == "STREAMING" and t.backend_mode == "UPSTREAM"):
                            _start_codec_probe(tid, t, observed_session_gen, observed_writer_gen, settings)

                        if (
                            t.status == "STALLED"
                            and not t.validator_dead_air
                            and not t.continuity_bridge_active
                        ):
                            if t.backend_mode == "SLATE":
                                with _state.lock:
                                    with t.lock:
                                        if (t.session_gen == observed_session_gen
                                                and t.writer_gen == observed_writer_gen
                                                and t.status == "STALLED" and not t.cleanup_scheduled):
                                            t.status = "OUTAGE"
                                            t.stall_since = None
                                            t.stall_writer_gen = 0
                                            t.source_return_after = time.monotonic() + settings.drop_retry_delay
                                            _state.active_stalls = max(0, _state.active_stalls - 1)
                                continue
                            _record_absorbed_stall(
                                t,
                                "bounded MPEG-TS ring resumed",
                            )


                    else:
                        with t.lock:
                            watchdog_owner_current = (
                                not APP.shutdown_event.is_set()
                                and t.session_gen == observed_session_gen
                                and t.writer_gen == observed_writer_gen
                                and t.lifecycle == observed_lifecycle
                                and t.lifecycle != StreamState.TERMINATING
                                and not t.cleanup_scheduled
                                and t.output_format == "ts"
                                and t.status not in ("IDLE", "DEAD")
                            )
                            if not watchdog_owner_current:
                                continue
                            if not (t.ever_secured_upstream or t.backend_mode == "SLATE"):
                                continue
                            t.stall_count += 1
                            stall_candidate = (
                                t.stall_count == settings.stall_detect_ticks
                                and t.status != "STALLED"
                            )

                        stall_committed = False
                        if stall_candidate:
                            stall_started = time.monotonic()
                            # State counters and tuner state commit together in
                            # the established global->tuner lock order. A final
                            # generation/ownership check makes the earlier file
                            # observation powerless after teardown or reuse.
                            with _state.lock:
                                with t.lock:
                                    watchdog_owner_current = (
                                        not APP.shutdown_event.is_set()
                                        and t.session_gen == observed_session_gen
                                        and t.writer_gen == observed_writer_gen
                                        and t.lifecycle == observed_lifecycle
                                        and t.lifecycle != StreamState.TERMINATING
                                        and not t.cleanup_scheduled
                                        and t.output_format == "ts"
                                        and t.status not in ("IDLE", "DEAD", "STALLED")
                                        and t.stall_count
                                        == settings.stall_detect_ticks
                                    )
                                    if watchdog_owner_current:
                                        t.status = "STALLED"
                                        t.stall_since = stall_started
                                        t.stall_writer_gen = t.writer_gen
                                        _state.active_stalls += 1
                                        stall_committed = True
                            if stall_committed:
                                prefix = _lp(tid, t)
                                log(
                                    f"{prefix}  STALLED — committed media paused; "
                                    "holding downstream pipe while the bounded ring absorbs jitter",
                                    "INFO",
                                    display_msg=(
                                        f"{prefix}  STALLED — continuity held; observing"
                                    ),
                                    hud_silent=True,
                                )

                except Exception as exc:
                    log(f"{tid}: Watchdog error — {type(exc).__name__}: {exc}", "WARN")

            now_j = time.monotonic()
            if now_j - last_janitor_run > CFG.janitor_interval_secs:
                last_janitor_run = now_j
                try:
                    cleanup_zombie_ffmpeg(known_pids=_tracked_ffmpeg_pids())
                    _queue_stale_buffer_paths()
                except Exception as exc:
                    log(
                        f"Janitor scheduling error — {type(exc).__name__}: {exc}",
                        "WARN",
                        hud_silent=True,
                    )

            if APP.wait(CFG.check_interval):
                break

# ══════════════════════════════════════════════════════════════════════════════
#  HTTP DISCONNECT DETECTION
# ══════════════════════════════════════════════════════════════════════════════

_CLIENT_DISCONNECT_TYPES = (
    ConnectionResetError, BrokenPipeError, ConnectionAbortedError, EOFError,
)

_CLIENT_DISCONNECT_ERRNOS = frozenset(filter(None, [
    getattr(_errno_mod, "ECONNRESET",   None),
    getattr(_errno_mod, "EPIPE",        None),
    getattr(_errno_mod, "ECONNABORTED", None),
    getattr(_errno_mod, "ENOTSOCK",     None),
    getattr(_errno_mod, "EBADF",        None),
    getattr(_errno_mod, "ETIMEDOUT",    None),
]))

_SERVER_ERROR_LOCK = threading.Lock()
_SERVER_LAST_ERROR_AT = 0.0

class _QuietServer(ThreadingHTTPServer):
    # Request handlers are drained through the existing media reader leases.
    # server_close must not join them before final generation teardown.
    daemon_threads = True
    block_on_close = False

    def __init__(self, address, handler) -> None:
        if ":" in address[0]: self.address_family = socket.AF_INET6
        super().__init__(address, handler)

    def get_request(self):
        request, address = super().get_request()
        return request, (address[0].removeprefix("::ffff:"), *address[1:])  # IPv4 on a port for both

    def server_bind(self) -> None:
        # HTTPServer asks DNS for the name of this computer here, which nothing uses. Where that is
        # slow, as on some Macs, the start waited a minute for each of the two ports.
        if self.address_family == socket.AF_INET6 and self.server_address[0] == "::":
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)  # Windows would leave IPv4 out
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address) -> None:
        global _SERVER_LAST_ERROR_AT
        now = time.monotonic()
        with _SERVER_ERROR_LOCK:
            if now - _SERVER_LAST_ERROR_AT < 30.0:
                return
            _SERVER_LAST_ERROR_AT = now
        error_type = sys.exc_info()[0]
        error_name = getattr(error_type, "__name__", "unknown error")
        print(
            f"[WARN] HTTP request handler failed ({error_name}); "
            "details were withheld from the console.",
            file=sys.stderr,
        )




# ══════════════════════════════════════════════════════════════════════════════
#  HTTP PROXY CORE
# ══════════════════════════════════════════════════════════════════════════════

def _answer_posted_login(handler) -> bool:
    """Some Xtream players send their login with POST. Nothing else is posted here."""
    if _PLAYERS is None or urlsplit(handler.path).path not in ("/player_api.php", "/panel_api.php"):
        return False
    size = handler.headers.get("Content-Length") or "0"
    if not size.isdigit() or int(size) > 65536:
        return False
    return _PLAYERS.handle(handler, handler.rfile.read(int(size)).decode("utf-8", "replace"))


class XCstreamProxyHandler(BaseHTTPRequestHandler):
    timeout = 15

    def send_response_only(self, code, message=None) -> None:
        # Direct's long-lived response contract is HTTP/1.1. Keep the legacy
        # listener's response version unchanged for every other resource.
        previous = self.protocol_version
        if getattr(self, "path", "").partition("?")[0] == "/direct":
            self.protocol_version = "HTTP/1.1"
        try:
            super().send_response_only(code, message)
        finally:
            self.protocol_version = previous

    def end_headers(self) -> None:
        if getattr(self, "path", "").partition("?")[0] == "/direct":
            self.send_header("XCstream-Tuner-Capacity", str(CFG.available_tuners))
            reason = getattr(self, "_direct_reason", "")
            if reason:
                self.send_header("XCstream-Reason", reason)
                if reason == "tuner-releasing":
                    self.send_header("Retry-After", "2")
                self._direct_reason = ""
        super().end_headers()
    
    def log_message(self, format, *args) -> None:
        _http_log_write("INFO", format % args, self.client_address[0])
        
    def log_error(self, format, *args) -> None:
        _http_log_write("ERROR", format % args, self.client_address[0])
        
    def log_request(self, code="-", size="-") -> None:
        if _private_request(getattr(self, "path", "")):
            # Credential-bearing routes are redacted, even on 404.
            _http_log_write("REQ", f"Xtream request {code} {size}", self.client_address[0])
            return
        _http_log_write("REQ", f'"{self.requestline}" {code} {size}', self.client_address[0])

    def do_GET(self) -> None:
        try:
            request_path = urlsplit(self.path).path
            if request_path == "/direct":
                self._handle_direct()
            elif self._is_hdhomerun_path(request_path):
                self._handle_hdhomerun(request_path)
            elif request_path in ("/playlist.m3u", "/"): self._serve_playlist()
            elif request_path == "/health":            self._serve_health()
            elif request_path.startswith("/watch/"):
                if not CFG.standard_m3u_enabled:self._send_plain(404,b"")
                elif _PLAYERS is None:self._handle_stream(request_path)
                else:self._watch_shared(request_path)
            elif _PLAYERS is not None and request_path.startswith("/engine/"):
                # Shared live asks here once for each channel, whoever watches it.
                raw = _PLAYERS.engine_channel(self, request_path)
                if raw is None:self._send_plain(404,b"")
                else:
                    self.stream_mark = urlsplit(self.path).query  # _PLAYERS made it
                    with _PLAYERS.engine(_PLAYERS.engine_address(self.path)):
                        self._handle_stream("/watch/" + raw)
            elif _PLAYERS is not None and _PLAYERS.handle(self):
                pass
            else:
                self.send_response(404)
                self.end_headers()
        except _CLIENT_DISCONNECT_TYPES: pass
        except socket.timeout: pass
        except OSError as exc:
            if exc.errno not in _CLIENT_DISCONNECT_ERRNOS:
                _http_log_write("ERROR", f"Stream OSError: {exc}", self.client_address[0])

    def do_HEAD(self) -> None:
        request_path = urlsplit(self.path).path
        if request_path == "/direct":
            self._send_plain(405 if CFG.direct_enabled else 404, b"")
            return
        if self._is_hdhomerun_path(request_path):
            self._handle_hdhomerun(request_path)
            return
        if request_path.startswith("/watch/"):
            if not CFG.standard_m3u_enabled:
                self._send_plain(404,b"");return
            raw = request_path.split("/watch/", 1)[-1].strip("/")
            channel_id = self._decode_channel_id(raw)
            with _lineup_lock:
                known = channel_id in UPSTREAM_LINEUP
            if not channel_id or not known:
                self._reject_missing_channel(channel_id or raw)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            return
        # Playlist, health, and stream resources share GET dispatch; their
        # writers suppress bodies when the command is HEAD.
        self.do_GET()

    def do_POST(self) -> None:
        if not _answer_posted_login(self):
            self.send_error(501)  # as without this method

    def _watch_shared(self, request_path: str) -> None:
        channel_id = self._decode_channel_id(request_path.split("/watch/", 1)[-1].strip("/"))
        with _lineup_lock:
            known = channel_id in UPSTREAM_LINEUP
        if not channel_id or not known:
            self._reject_missing_channel(channel_id or request_path)
            return
        _PLAYERS.watch(self, channel_id)

    def do_OPTIONS(self) -> None:
        request_path = urlsplit(self.path).path
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_plain(self, code: int, body: bytes) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type",   "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if getattr(self, "command", "GET") != "HEAD":
                self.wfile.write(body)
        except _CLIENT_DISCONNECT_TYPES:
            pass
        except socket.timeout:
            pass
        except OSError as exc:
            if exc.errno not in _CLIENT_DISCONNECT_ERRNOS:
                _record_internal_issue("HTTP plain response failed", exc)
        except Exception as exc:
            _record_internal_issue("HTTP plain response failed", exc)

    def _reject_missing_channel(self, channel_id: str) -> None:
        log(f"CHANNEL NOT FOUND — ID '{channel_id}' not in lineup", "WARN")
        self._send_plain(404, b"CHANNEL NOT FOUND")

    @staticmethod
    def _is_hdhomerun_path(path: str) -> bool:
        return path in {
            "/discover.json",
            "/lineup_status.json",
            "/lineup.json",
            "/device.xml",
        } or re.fullmatch(r"/auto/v[^/]+", path) is not None

    def _send_hdhomerun_payload(
        self,
        code: int,
        payload: object,
        content_type: str,
    ) -> None:
        body = (
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if content_type.startswith("application/json") else
            str(payload).encode("utf-8")
        )
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if getattr(self, "command", "GET") != "HEAD":
            self.wfile.write(body)

    @staticmethod
    def _hdhomerun_base_url() -> str:
        host = get_public_host()
        if ":" in host and not host.startswith("["): host = f"[{host}]"
        return f"http://{host}:{int(CFG.proxy_port)}"

    def _handle_hdhomerun(self, request_path: str) -> None:
        """Serve the optional projection without bypassing normal admission."""
        if not CFG.hdhomerun_enabled:
            self._send_plain(404, b"Not found")
            return
        device_id = _HDHOMERUN_PROJECTION.device_id()
        if not device_id:
            self._send_plain(503, b"HDHOMERUN LINEUP UNAVAILABLE")
            return
        base_url = self._hdhomerun_base_url()
        if request_path == "/discover.json":
            self._send_hdhomerun_payload(
                200,
                {
                    "FriendlyName": "XCstream",
                    "Manufacturer": "XCstream",
                    "ModelNumber": "XCstream",
                    "FirmwareName": "XCstream",
                    "FirmwareVersion": VERSION,
                    "DeviceID": device_id,
                    "DeviceAuth": "",
                    "BaseURL": base_url,
                    "LineupURL": f"{base_url}/lineup.json",
                    "TunerCount": int(CFG.available_tuners),
                },
                "application/json; charset=utf-8",
            )
            return
        if request_path == "/lineup_status.json":
            self._send_hdhomerun_payload(
                200,
                {
                    "ScanInProgress": 0,
                    "ScanPossible": 0,
                    "Source": "Cable",
                    "SourceList": ["Cable"],
                },
                "application/json; charset=utf-8",
            )
            return
        if request_path == "/lineup.json":
            self._send_hdhomerun_payload(
                200,
                _HDHOMERUN_PROJECTION.lineup_payload(base_url),
                "application/json; charset=utf-8",
            )
            return
        if request_path == "/device.xml":
            escaped_base = html.escape(base_url, quote=True)
            escaped_device = html.escape(device_id, quote=True)
            payload = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<root xmlns="urn:schemas-upnp-org:device-1-0">'
                "<specVersion><major>1</major><minor>0</minor></specVersion>"
                f"<URLBase>{escaped_base}/</URLBase><device>"
                "<deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>"
                "<friendlyName>XCstream</friendlyName>"
                "<manufacturer>XCstream</manufacturer>"
                "<modelName>XCstream HDHomeRun compatibility</modelName>"
                f"<modelNumber>{html.escape(VERSION)}</modelNumber>"
                f"<serialNumber>{escaped_device}</serialNumber>"
                f"<UDN>uuid:{escaped_device}</UDN>"
                "</device></root>"
            )
            self._send_hdhomerun_payload(
                200,
                payload,
                "application/xml; charset=utf-8",
            )
            return

        match = re.fullmatch(r"/auto/v([^/]+)", request_path)
        try:
            guide_number = unquote(match.group(1)) if match is not None else ""
        except Exception:
            guide_number = ""
        channel = _HDHOMERUN_PROJECTION.resolve(guide_number)
        if channel is None:
            self._send_plain(404, b"CHANNEL NOT FOUND")
            return
        with _lineup_lock:
            current = UPSTREAM_LINEUP.get(channel.channel_id)
            still_current = (
                current is not None
                and _HDHOMERUN_PROJECTION.resolve(guide_number) == channel
            )
        if not still_current:
            self._send_plain(404, b"CHANNEL NOT FOUND")
            return
        if getattr(self, "command", "GET") == "HEAD":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if _PLAYERS is not None:  # shares the tuner with everyone on the channel
            _PLAYERS.watch(self, channel.channel_id)
            return
        self._handle_stream(
            f"/watch/{quote(channel.channel_id, safe='')}",
            expected_hdhr_guide=guide_number,
        )

    def _serve_playlist(self) -> None:
        if not CFG.standard_m3u_enabled:
            self._send_plain(404,b"");return
        p = APP_DATA_DIR / "XCstream.m3u"
        if p.exists():
            try:
                with _buffer_reader(p) as admitted:
                    if not admitted:
                        self._send_plain(503, b"SERVER SHUTTING DOWN")
                        return
                    body = p.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type",   "audio/x-mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if getattr(self, "command", "GET") != "HEAD":
                    self.wfile.write(body)
            except _CLIENT_DISCONNECT_TYPES:
                pass
            except socket.timeout:
                pass
            except OSError as exc:
                if exc.errno not in _CLIENT_DISCONNECT_ERRNOS:
                    _record_internal_issue("Playlist response failed", exc)
            except Exception as exc:
                _record_internal_issue("Playlist response failed", exc)
        else:
            self.send_response(404)
            self.end_headers()

    def _serve_health(self) -> None:
        try:
            body = json.dumps({"status": "ok", "version": VERSION}).encode()
            self.send_response(200)
            self.send_header("Content-Type",   "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if getattr(self, "command", "GET") != "HEAD":
                self.wfile.write(body)
        except _CLIENT_DISCONNECT_TYPES:
            pass
        except socket.timeout:
            pass
        except OSError as exc:
            if exc.errno not in _CLIENT_DISCONNECT_ERRNOS:
                _record_internal_issue("Health response failed", exc)
        except Exception as exc:
            _record_internal_issue("Health response failed", exc)

    @staticmethod
    def _decode_channel_id(raw: str) -> str:
        try: channel_id = unquote(raw)
        except Exception: return ""
        if not channel_id or "/" in channel_id or "\\" in channel_id or ".." in channel_id:
            return ""
        return channel_id

    def _handle_direct(self) -> None:
        if not CFG.direct_enabled:
            self._send_plain(404, b"NOT FOUND")
            return
        try:
            source = source_from_headers(self.headers)
        except ValueError:
            self._send_plain(400, b"INVALID DIRECT REQUEST")
            return
        registry = getattr(_state, 'dispatcharr', None)
        numbers = self.headers.get_all('XCstream-Dispatcharr', []) if registry else []
        if not numbers:
            self._handle_stream("/direct", source=source)
            return
        try:
            if len(numbers) != 1 or source.proxy_url:
                raise ValueError()
            link, first = registry.register(numbers[0], self, source)
        except (ValueError, OSError):
            self._send_plain(400, b"INVALID DISPATCHARR REQUEST")
            return
        if not first:
            if not link.attach(self, source):
                self._send_plain(409, b"NO MATCHING SWITCH")
            self.close_connection = True
            return
        self._dispatch_link = link
        try:
            self._handle_stream("/direct", source=source)
        finally:
            registry.close(link)
            self._dispatch_link = None

    def _stop_when_client_leaves(self, tuner_id: str, session: TunerSession, session_gen: int, delivered: threading.Event) -> None:
        """While there is no video to send, no write shows that the player is gone. Without this the tuner
        stays in use, and the provider is asked on, for a channel nobody watches."""
        while not delivered.wait(0.5):
            try:
                gone = bool(select.select([self.connection], [], [], 0)[0]) and not self.connection.recv(1, socket.MSG_PEEK)
            except (ValueError, OSError):
                gone = True
            if gone:
                Engine.stop_stream(tuner_id, expected_tuner=session, expected_session_gen=session_gen)
                return

    def _handle_stream(
        self,
        request_path: Optional[str] = None,
        *,
        expected_hdhr_guide: Optional[str] = None,
        source: Optional[StreamSource] = None,
    ) -> None:
        path = request_path or urlsplit(self.path).path
        raw = path.split("/watch/", 1)[-1].strip("/")
        channel_id = source.source_id if source is not None else self._decode_channel_id(raw)
        if not channel_id:
            self.send_response(400); self.end_headers()
            return
        peer_ip = self.client_address[0]

        if APP.shutdown_event.is_set():
            self._send_plain(503, b"SERVER SHUTTING DOWN")
            return

        lineup_entry = None
        if source is None:
            # Freeze the normal source resolution at admission. A subsequent
            # lineup reload must not erase or replace this admitted source.
            with _lineup_lock:
                entry = UPSTREAM_LINEUP.get(channel_id)
                lineup_entry = dict(entry) if entry is not None else None
            if lineup_entry is None:
                self._reject_missing_channel(channel_id)
                return

        if not PROXY_SEMAPHORE.acquire(blocking=False):
            self._send_plain(503, b"503 Service Unavailable: Maximum Concurrency Reached")
            return

        try:
            assigned_tuner: Optional[str] = None
            reservation_session_gen = 0
            reservation_writer_gen = 0
            occupied_tuners = 0
            final_release_pending = False
            direct_owner_reason = ""
            tuner_capacity = CFG.available_tuners
            with _CONFIG_STATE_LOCK:
                with _lineup_lock:
                    if expected_hdhr_guide is not None:
                        current_projection = _HDHOMERUN_PROJECTION.resolve(
                            expected_hdhr_guide
                        )
                        if (
                            current_projection is None
                            or current_projection.channel_id != channel_id
                            or channel_id not in UPSTREAM_LINEUP
                        ):
                            self._send_plain(404, b"CHANNEL NOT FOUND")
                            return
                    with _state.lock:
                        # Direct identity is owned from reservation through the
                        # existing final reset. Scan all slots before selecting
                        # an idle one, using the same admission/state lock.
                        if source is not None:
                            for tuner in _state.tuners.values():
                                with tuner.lock:
                                    if (tuner.direct_source is not None
                                            and tuner.direct_source.source_id == source.source_id
                                            and not (tuner.status == "IDLE" and tuner.lifecycle == StreamState.IDLE)):
                                        releasing = (
                                            tuner.status == "DEAD" and tuner.cleanup_scheduled
                                            and tuner.active_recovery_token
                                            and tuner.lifecycle in (StreamState.TERMINATING, StreamState.IDLE)
                                        )
                                        direct_owner_reason = "tuner-releasing" if releasing else "source-active"
                                        break
                        for i in range(1, tuner_capacity + 1):
                            if direct_owner_reason:
                                break
                            tid = f"T{i}"
                            tuner = _state.tuners[tid]
                            with tuner.lock:
                                if tuner.status == "IDLE" and tuner.lifecycle == StreamState.IDLE:
                                    reservation_session_gen = tuner.session_gen
                                    reservation_writer_gen = tuner.writer_gen
                                    tuner.status = "TUNING"
                                    tuner.lifecycle = StreamState.STARTING
                                    if source is not None:
                                        tuner.direct_source = source
                                        tuner.dispatch_link = getattr(self, '_dispatch_link', None)
                                    assigned_tuner = tid
                                    break
                                occupied_tuners += 1
                                if (tuner.status == "DEAD" and tuner.cleanup_scheduled
                                        and tuner.active_recovery_token
                                        and tuner.lifecycle in (StreamState.TERMINATING, StreamState.IDLE)):
                                    final_release_pending = True

            if not assigned_tuner:
                if source is not None:
                    self._direct_reason = direct_owner_reason or ("tuner-releasing" if final_release_pending else "tuner-capacity")
                    if direct_owner_reason == "source-active":
                        self._send_plain(409, b"DIRECT SOURCE ALREADY ACTIVE")
                    else:
                        self._send_plain(503, b"ALL SLOTS BUSY")
                    return
                with _lineup_lock: ch_name = UPSTREAM_LINEUP.get(channel_id, {}).get("name", channel_id)
                event_message = _no_tuner_log_message(
                    channel_id,
                    ch_name,
                    occupied_tuners,
                    tuner_capacity,
                    peer_ip,
                )
                log(event_message, "WARN", recent_key=(
                    channel_id, event_message.rsplit(" refused: ", 1)[0], peer_ip))
                self._send_plain(503, b"ALL SLOTS BUSY")
                return

            try:
                t_sess = Engine.start_stream(
                    assigned_tuner,
                    channel_id,
                    peer_ip,
                    output_format="ts",
                    **({"source": source} if source is not None else {"lineup_entry": lineup_entry}),
                )
                t_sess.stream_mark = getattr(self, "stream_mark", "")
            except Exception as exc:
                tuner = _state.tuners[assigned_tuner]
                Engine._rollback_start_failure(
                    tuner,
                    channel_id,
                    reservation_session_gen,
                    reservation_writer_gen,
                )
                detail = safe_exception_summary(exc) if source is not None else str(exc)
                log(f"{assigned_tuner}: Stream start failed: {detail}", "FAIL")
                self._send_plain(503, b"STREAM START FAILED")
                return
            reader_path: Optional[Path] = None
            reader_acquired = False
            downstream_established = False
            relay = None
            downstream_drop_reason = ""
            with t_sess.lock:
                delivery_session_gen = t_sess.session_gen
            delivered = threading.Event()
            client_watch = threading.Thread(target=self._stop_when_client_leaves, daemon=True, name=f"client-{assigned_tuner}",
                                            args=(assigned_tuner, t_sess, delivery_session_gen, delivered))
            client_watch.start()
            try:
                gate_deadline = time.monotonic() + CFG.buffer_gate_timeout
                while not t_sess.buffer_file.exists() and t_sess.status not in ("IDLE", "DEAD"):
                    if time.monotonic() >= gate_deadline:
                        log(
                            f"{_lp(assigned_tuner, t_sess)}  GATE TIMEOUT — "
                            f"buffer file was not created after {CFG.buffer_gate_timeout:.0f}s",
                            "FAIL",
                        )
                        self._send_plain(504, b"STREAM BUFFER COMMIT TIMEOUT")
                        return
                    time.sleep(0.1)

                if not t_sess.buffer_file.exists():
                    self._send_plain(503, b"STREAM ENDED BEFORE BUFFER COMMIT")
                    return

                while t_sess.status not in ("IDLE", "DEAD"):
                    try: buf_sz = t_sess.buffer_file.stat().st_size
                    except Exception: buf_sz = 0
                    if buf_sz >= CFG.min_serve_bytes: break
                    if time.monotonic() >= gate_deadline:
                        log(f"{_lp(assigned_tuner, t_sess)}  GATE TIMEOUT — buffer stalled at {buf_sz // 1024} KB after {CFG.buffer_gate_timeout:.0f}s", "WARN")
                        self._send_plain(504, b"STREAM BUFFER COMMIT TIMEOUT")
                        return
                    time.sleep(0.05)

                if t_sess.status in ("IDLE", "DEAD"):
                    self._send_plain(503, b"STREAM ENDED BEFORE BUFFER COMMIT")
                    return
                reader_path = t_sess.buffer_file
                reader_acquired = _buffer_reader_acquire(reader_path)
                if not reader_acquired:
                    self._send_plain(503, b"SERVER SHUTTING DOWN")
                    return

                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Connection",   "keep-alive")
                self.end_headers()
                downstream_established = True
                relay = getattr(self, '_dispatch_link', None)
                if relay is not None:
                    relay.bind(_state, t_sess, delivery_session_gen,
                               lambda msg: log(f'{assigned_tuner}: {msg}', 'WARN'))
                    self.wfile = relay

                with open(reader_path, "rb") as f:
                    _apply_nocache(f.fileno())
                    while t_sess.status not in ("IDLE", "DEAD"):
                        if t_sess.writer_wrap_event.is_set():
                            deadline = time.monotonic() + 0.05
                            while time.monotonic() < deadline:
                                try:
                                    if t_sess.buffer_file.stat().st_size >= 65536: break
                                except Exception: pass
                                time.sleep(0.001)
                            f.seek(0)
                            t_sess.reader_at = 0
                            t_sess.writer_wrap_event.clear()

                        if t_sess.writer_restart_event.is_set():
                            t_sess.writer_restart_event.clear()
                            f.seek(0)
                            t_sess.reader_at = 0
                            restart_deadline = time.monotonic() + CFG.buffer_gate_timeout
                            while t_sess.status not in ("IDLE", "DEAD"):
                                try:
                                    if (t_sess.buffer_file.exists() and t_sess.buffer_file.stat().st_size >= CFG.min_serve_bytes): break
                                except Exception: pass
                                if time.monotonic() >= restart_deadline:
                                    log(f"{_lp(assigned_tuner, t_sess)}  RESTART GATE TIMEOUT — buffer failed to populate within deadline", "WARN")
                                    break
                                time.sleep(0.05)
                            continue

                        try:
                            chunk = f.read(65536)
                            t_sess.reader_at = f.tell()
                            if chunk: 
                                self.wfile.write(chunk)
                            else: 
                                time.sleep(0.1)
                        except PermissionError:
                            time.sleep(0.05)
                            continue

            except _CLIENT_DISCONNECT_TYPES: pass
            except socket.timeout: pass
            except OSError as exc:
                if exc.errno not in _CLIENT_DISCONNECT_ERRNOS:
                    downstream_drop_reason = (
                        f"server-side stream write failed ({type(exc).__name__})"
                    )
                    _http_log_write("ERROR", f"Stream OSError: {exc}", self.client_address[0])
            except Exception as exc:
                downstream_drop_reason = (
                    f"server-side stream delivery failed ({type(exc).__name__})"
                )
                raise
            finally:
                delivered.set()
                client_watch.join(10)  # if it stops the tuner, this is over only when FFmpeg is
                if downstream_established and relay is not None:
                    self.wfile = relay.original
                if downstream_established and downstream_drop_reason:
                    try:
                        _record_downstream_drop(
                            t_sess,
                            downstream_drop_reason,
                            expected_session_gen=delivery_session_gen,
                        )
                    except Exception:
                        pass
                if reader_acquired and reader_path is not None:
                    _buffer_reader_release(reader_path)
                Engine.stop_stream(assigned_tuner, expected_tuner=t_sess,
                                   expected_session_gen=delivery_session_gen)
                # BaseHTTPRequestHandler owns wfile/socket finalization. Mark
                # this long-lived stream complete and let the framework flush
                # and close it exactly once after do_GET returns.
                self.close_connection = True
        finally:
            PROXY_SEMAPHORE.release()




# ══════════════════════════════════════════════════════════════════════════════
#  TERMINAL HUD
# ══════════════════════════════════════════════════════════════════════════════

def _terminal_tokens(text: str) -> list[str]:
    # Keep SGR styling but never allow user text to move the cursor or add rows.
    tokens = re.findall(r"\x1b\[[0-?]*[ -/]*[@-~]|.", str(text), re.DOTALL)
    clean = [token if token.startswith("\033[") else
            (" " if unicodedata.category(token) == "Cc" else token)
            for token in tokens if not token.startswith("\033[") or token.endswith("m")]
    clusters = []
    for token in clean:
        if (clusters and not token.startswith('\033[') and not clusters[-1].startswith('\033[')
                and (unicodedata.category(token).startswith('M') or token == '\u200d'
                     or clusters[-1].endswith('\u200d')
                     or unicodedata.combining(clusters[-1][-1]) == 9
                     or '\U0001f3fb' <= token <= '\U0001f3ff'
                     or ('\U0001f1e6' <= token <= '\U0001f1ff'
                         and len(clusters[-1]) == 1 and '\U0001f1e6' <= clusters[-1] <= '\U0001f1ff'))):
            clusters[-1] += token
        else:
            clusters.append(token)
    return clusters

def _terminal_cell_width(token: str) -> int:
    if token.startswith("\033["):
        return 0
    return max(0, wcswidth(token))

def _display_text(text: str) -> str:
    """Provider direction controls must not escape their presentation field."""
    return ''.join(c for c in strip_ansi(str(text))
                   if unicodedata.bidirectional(c) not in
                   ('LRE', 'RLE', 'LRO', 'RLO', 'PDF', 'LRI', 'RLI', 'FSI', 'PDI')
                   and c not in ('\u061c', '\u200e', '\u200f'))

def _terminal_isolate(text: str) -> str:
    # Isolates are zero-width; LTR columns/bars remain outside the text run.
    if not any(unicodedata.bidirectional(c) in ('R', 'AL') for c in text):
        return text
    # Keep field padding outside the RTL run so all text retains its left edge.
    content = text.rstrip(' ')
    return '\u2068' + content + '\u2069' + text[len(content):]

def _terminal_width(text: str) -> int:
    return sum(_terminal_cell_width(token) for token in _terminal_tokens(text))

def _terminal_fit(text: str, width: int, *, right: bool = False) -> str:
    """Fit terminal cells, not ANSI bytes or Unicode code-point counts."""
    if width <= 0:
        return ""
    tokens = _terminal_tokens(text)
    visible = sum(_terminal_cell_width(token) for token in tokens)
    if visible <= width:
        padding = " " * (width - visible)
        value = "".join(tokens)
        return padding + value if right else value + padding
    used, out = 0, []
    for token in tokens:
        cells = _terminal_cell_width(token)
        if used + cells > width - 1:
            break
        out.append(token)
        used += cells
    value = "".join(out)
    depth = sum(value.count(c) for c in ('\u2066', '\u2067', '\u2068')) - value.count('\u2069')
    return value + "…" + '\u2069' * max(0, depth) + RST + " " * (width - used - 1)

def _terminal_metric_row(parts: list[str], columns: int) -> str:
    """Space-between the existing blocks inside the HUD's two-column margins."""
    available = max(0, columns - 4)
    widths = [_terminal_width(part) for part in parts]
    gaps = max(0, len(parts) - 1)
    minimum_gap = 3  # one space on each side of the separator
    if available < gaps * minimum_gap:
        return "  " + _terminal_fit(f" {DIM}│{RST} ".join(parts), available)
    while sum(widths) + gaps * minimum_gap > available:
        widest = max(range(len(widths)), key=widths.__getitem__)
        widths[widest] -= 1
    remaining = available - sum(widths)
    result = []
    for i, (part, width) in enumerate(zip(parts, widths)):
        result.append(_terminal_fit(part, width))
        if i < gaps:
            gap = remaining // gaps + (i < remaining % gaps)
            left = (gap - 1) // 2
            result.append(" " * left + DIM + "│" + RST + " " * (gap - 1 - left))
    return "  " + "".join(result)

def _terminal_metrics_that_fit(parts: list[str], columns: int) -> list[str]:
    """Leave out whole items where there is no room, so that no number is cut."""
    for name in ("Sessions:", "Buffer:", "Absorbed:", "Recovered:"):
        if sum(map(_terminal_width, parts)) + 3 * (len(parts) - 1) <= columns - 4: break
        parts = [part for part in parts if name not in part]
    return parts

def _terminal_table_layout(columns: int) -> tuple[list[int], int]:
    """Reserve fixed fields, including the 16-cell progress gauge."""
    available = max(0, columns - 4)
    gap = 1 if available >= 18 else 0
    remaining = max(0, available - 9 * gap)
    widths = [0] * 10
    for index, wanted in ((0, 4), (9, 5), (1, 11), (2, 7), (3, 3), (4, 3), (8, 10), (7, 16)):
        widths[index] = min(wanted, remaining)
        remaining -= widths[index]
    # Only CHANNEL/NOW AIRING share the remaining responsive space.
    channel = min(24, int(remaining * .4375))
    widths[5], widths[6] = channel, remaining - channel
    # Keep all later columns fixed; reclaim counter padding as a gutter after ↻.
    widths[3], widths[4] = min(2, widths[3]), min(1, widths[4])
    return widths, gap

def _session_count_text(count: int, limit: int, symbol: str) -> str:
    """Compact row presentation only; never change the underlying counter."""
    return symbol if count > limit else str(count) if count > 0 else ""

def _terminal_title_row(columns: int, uptime: str = "") -> str:
    available = max(0, columns - 4)
    title = f"XCstream v{VERSION}"
    right = f"↑ {uptime}" if uptime else ""
    right = _terminal_fit(right, min(available, _terminal_width(right)))
    title_budget = max(0, available - _terminal_width(right) - bool(right))
    left = _terminal_fit(title, min(title_budget, _terminal_width(title)))
    gap = available - _terminal_width(left) - _terminal_width(right)
    middle = (" " + "═" * (gap - 2) + " " if right and gap >= 2 else
              " " + "═" * (gap - 1) if gap else "")
    return f"  {B}{W}{left}{RST}{DIM}{middle}{RST}{B}{W}{right}{RST}"

def _terminal_table_lines(snaps: list[dict], columns: int) -> list[str]:
    widths, gap = _terminal_table_layout(columns)
    counter_gutter = max(0, columns - 4 - sum(widths) - 9 * gap)
    def row(values: list[str]) -> str:
        # A blank, single-cell strong-L boundary survives native Terminal's
        # bidi rendering where zero-width isolates do not. Reuse existing gaps;
        # leave the logical text, fonts, colours and column widths unchanged.
        rtl = any(unicodedata.bidirectional(c) in ("R", "AL") for value in values[5:7] for c in value)
        separator = "\u2800" + " " * (gap - 1) if rtl and gap else " " * gap
        return "  " + separator.join(
            _terminal_fit(value, width, right=i in (3, 4, 9)) + (" " * counter_gutter if i == 4 else "")
            for i, (value, width) in enumerate(zip(values, widths)))
    rule = "  " + DIM + "─" * max(0, columns - 4) + RST
    header = row([DIM + name + RST for name in
                  ("ID", "STATUS", "", "◉", "↻", "CHANNEL", "NOW AIRING", "PROGRESS", "CODEC", "MBPS")])
    lines = [rule, header, rule]
    for s in snaps:
        status, elapsed, color, _ = _operator_status_fields(
            s["status"], s["secured"], s["sess"], s["stall_s"], s["slate_s"])
        absorbed = _session_count_text(s["absorbed"], 99, "◉")
        recoveries = _session_count_text(s["recoveries"], 9, "↻")
        values = [DIM + s["tid"] + RST, color + status + RST, color + elapsed + RST,
                  DIM + absorbed + RST, DIM + recoveries + RST, "", "", "", "", ""]
        playing = s.get("playing")
        if playing is not None:   # it has a page of its own
            color = _PAGE_COLOR[playing.page]
            values[1:3] = [f"{color}● {playing.page}{RST}", color + elapsed + RST]
        elif s["status"] not in ("IDLE", "DEAD"):
            title = s["title"] if s["status"] in ("STREAMING", "STALLED", "OUTAGE") else ""
            codec = f'{s["vcodec"]}/{s["acodec"]}' if s["status"] not in ("TUNING", "PASS") or (s["vcodec"], s["acodec"]) != ("---", "---") else ""
            mbps = s["bps"] * 8 / 1_000_000.0
            rate = (f"{int(mbps)}" if mbps >= 10 else f"{mbps:.1f}") if mbps > 0 else ""
            values[5:] = [cC + _display_text(s["channel"] or "") + RST, W + _display_text(title) + RST,
                          _terminal_progress_bar(s["prog_s"], s["prog_e"], widths[7]),
                          cC + codec + RST, cG + rate + RST]
        lines.append(row(values))
    lines.append(rule)
    return lines

# The pages of the terminal and the keys that open them. A tuner is one line at the
# provider, whichever page shows it, so the count of them is above every page.
_PAGES = (("L", "LIVE", "Live"), ("V", "VOD", "VOD"), ("C", "CATCH-UP", "Catch-up"))
_PAGE_COLOR = {"LIVE": cG, "VOD": "\033[95m", "CATCH-UP": "\033[94m"}
_hud_page = "LIVE"


def _terminal_tabs(counts: dict, page: str) -> str:
    tabs = [(f"\033[7m{_PAGE_COLOR[name]}" if name == page else _PAGE_COLOR[name] if counts.get(name) else DIM)
            + f" {key}  {label}{'' if page == 'INFO' else ' ' + str(counts.get(name, 0))} " + RST for key, name, label in _PAGES]
    tabs.append(("\033[7m" if page == "INFO" else "") + f"{cC} I  Login Info {RST}")
    return "  " + "  ".join(tabs)

def _terminal_page_lines(rows: list[dict], page: str, columns: int, height: int) -> list[str]:
    """The table of VOD or catch-up. Titles get all the room the other columns leave."""
    available = max(0, columns - 4)
    bar = 16 if available >= 110 else 0
    if page == "VOD":
        head = ("ID", "TIME", "TYPE", "TITLE", "PLAYER", "POSITION", "", "MBPS")
        fixed, flexible = [4, 7, 8, 0, 15, bar or 8, 4 if bar else 0, 5], {3: 1.0}
    else:
        head = ("ID", "TIME", "SHOW", "CHANNEL", "AIRED", "PLAYER", "POSITION", "", "MBPS")
        fixed, flexible = [4, 7, 0, 0, 17, 15, bar or 8, 4 if bar else 0, 5], {2: 0.62, 3: 0.38}
    # In a narrow terminal the title is worth more than the player, and that more than when it aired.
    for name in ("PLAYER", "AIRED", "TYPE"):
        if available - sum(fixed) - len(fixed) < 30 and name in head:
            fixed[head.index(name)] = 0
    room = max(0, available - sum(fixed) - (len(fixed) - 1))
    widths = [int(room * flexible[i]) if i in flexible else w for i, w in enumerate(fixed)]
    widths[min(flexible)] += room - sum(widths[i] for i in flexible)
    def row(values):
        return "  " + " ".join(_terminal_fit(v, w, right=i == len(widths) - 1) for i, (v, w) in enumerate(zip(values, widths)))
    rule = "  " + DIM + "─" * available + RST
    lines = [rule, row([DIM + h + RST for h in head]), rule]
    color = _PAGE_COLOR[page]
    for r in rows:
        part = r["part"]
        percent = "" if part is None else f"{part * 100:.0f}%"
        gauge = "" if part is None or not bar else "\033[38;5;255m" + "▇" * round(part * bar) + "\033[38;5;238m" + "▇" * (bar - round(part * bar)) + RST
        mbps = r["speed"] * 8 / 1e6
        position = [gauge, DIM + percent + RST] if bar else [DIM + percent + RST, ""]
        end = [DIM + r["player"] + RST, *position, cG + (f"{mbps:.0f}" if mbps >= 10 else f"{mbps:.1f}" if mbps > 0.05 else "") + RST]
        begin = [DIM + r["tid"] + RST, color + _status_elapsed(r["since"]) + RST]
        if page == "VOD":
            lines.append(row([*begin, DIM + r["kind"].capitalize() + RST, W + _display_text(r["title"]) + RST, *end]))
        else:
            lines.append(row([*begin, W + _display_text(r["show"] or r["title"]) + RST, cC + _display_text(r["channel"]) + RST, DIM + r["aired"] + RST, *end]))
    if not rows:
        lines.append(f"  {DIM}" + ("No movie or episode is playing." if page == "VOD" else "No catch-up is playing.") + RST)
    lines += [""] * (height + 3 - len(lines))
    return lines + [rule]

_login_info: dict[int, tuple[float, list[tuple[str, str]]]] = {}   # of each provider, and when it was read
_login_info_reader: Optional[threading.Thread] = None

def _read_login_info(number: int) -> None:
    """What a player needs for one provider, and what the provider says about the account."""
    rows = []
    try:
        first = _media_server_urls(CFG)
        here = first[-1][1].removesuffix("/dashboard")
        if number == 1:
            config, name, word = CFG, frontdoor.first_user(CFG), _player_word(_ACTIVE_CONFIG_PATH, CFG)
            if has_lineup(config) and config.standard_m3u_enabled:
                rows = [("Xtream server", here), ("User name", name), ("Password", word or login.ANY)]
            rows += first
            provider = CFG.provider_name or "Provider 1"
        else:
            folder, provider = (CFG.providers[number - 2][k] for k in ("folder", "name"))
            config = Config.load(str(providers.settings(_ACTIVE_CONFIG_PATH, folder)), strict=True)
            rows = _urls_of_other(_ACTIVE_CONFIG_PATH, folder, config)
            said = dict(rows)
            name, word = said.get("User name", ""), said.get("Password", "")
        rows = [("Provider", provider)] + rows
        _login_info[number] = (time.monotonic(), rows)
        if config.live_source == "xtream" and name:
            host = CFG.server_host if CFG.server_host not in ("", "0.0.0.0", "::") else "127.0.0.1"
            ask = http.client.HTTPConnection(host, CFG.dashboard_port, timeout=15)
            try:
                ask.request("GET", "/player_api.php?" + urllib.parse.urlencode({"username": name, "password": word or login.ANY}))
                rows = rows + login.account(json.loads(ask.getresponse().read(1 << 20)))
            finally:
                ask.close()
    except Exception:   # the page is only for looking; it says what it has
        rows = rows + [("Account", login.NO_ANSWER)]
    _login_info[number] = (time.monotonic(), rows)

def _terminal_info_lines(number: int, columns: int) -> list[str]:
    global _login_info_reader
    read, rows = _login_info.get(number, (-1e9, []))
    if time.monotonic() - read > 60 and (_login_info_reader is None or not _login_info_reader.is_alive()):
        _login_info_reader = threading.Thread(target=_read_login_info, args=(number,), daemon=True, name="login-info")
        _login_info_reader.start()
    width, lines, labels = max(10, columns - 4), [""], max([14, *(len(label) for label, _ in rows)]) + 2
    for label, text in rows or [("", "One moment…")]:
        text = _display_text(text)
        if labels + len(text) <= width:
            lines.append(f"  {DIM}{label:<{labels}}{RST}{W}{text}{RST}")
        else:   # a link is never cut off: it gets lines of its own
            lines.append(f"  {DIM}{label}{RST}")
            lines += [f"  {W}{text[i:i + width]}{RST}" for i in range(0, len(text), width)]
    return lines + ["", f"  {DIM}For your player. L goes back.{RST}"]

def _terminal_keys_line(columns: int, pages: bool) -> str:
    """The keys of this screen, or nothing where there is no room for them."""
    keys = [*(["1-9 or ←→ provider"] if _hud_keys and _PROVIDERS is not None else []), *(["Tab next page"] if _hud_keys and pages else []), "Ctrl+C stop"]
    text = "  " + " · ".join(keys)
    return DIM + text + RST if len(text) <= columns else ""

def _hud_key(pressed: str) -> bool:
    global _hud_page, _hud_provider
    names = [name for _, name, _ in _PAGES]
    if pressed == "I" or pressed == "\x1b" and _hud_page == "INFO":   # not with Tab, so that a password is not shown by accident
        _hud_page = "LIVE" if _hud_page == "INFO" else "INFO"
        return True
    for key, name, _ in _PAGES:
        if pressed == key:
            _hud_page = name
            return True
    if pressed == "\t":
        _hud_page = names[(names.index(_hud_page) + 1) % len(names)] if _hud_page in names else "LIVE"
        return True
    if _PROVIDERS is None: return False
    last = _PROVIDERS.all[-1].number
    step = {"\x1b[C": 1, "\x1bOC": 1, "\x1b[D": -1, "\x1bOD": -1}.get(pressed, 0)   # right and left
    number = int(pressed) if pressed in tuple("123456789") else (_hud_provider - 1 + step) % last + 1 if step else 0
    if not 1 <= number <= last: return False
    _hud_provider = number
    return True

def _hud_wait(seconds: float) -> bool:
    """As APP.wait(), but a key that opens a page ends it."""
    protection = globals().get("_terminal_protection")
    if not _hud_keys or protection is None:
        return APP.wait(seconds)
    until = time.monotonic() + seconds
    while not APP.shutdown_event.is_set():
        left = until - time.monotonic()
        if left <= 0: return False
        changed = False
        for pressed in re.findall(r"\x1b[\[O][A-Z]|\x1b|.|\t", protection.key(min(left, 0.25)).upper()):   # several, when they come quickly
            changed = _hud_key(pressed) or changed
        if changed: return False
    return True

_hud_keys = False
_hud_provider = 1

class _Screen:
    """Takes one picture of the terminal for another XCstream, which shows it."""
    def __init__(self, columns: int, page: str):
        self.columns, self.page, self.parts = max(10, min(columns, 500)), page if page in _PAGE_COLOR else "LIVE", []
        self.write = self.parts.append

def _lines_in_use() -> str:
    if _COAXIAL_GONE: return coaxial.GONE
    with _state.lock:
        return f"{sum(1 for t in _state.tuners.values() if t.status not in ('IDLE', 'DEAD'))}/{CFG.available_tuners}"

def _provider_tabs(columns: int) -> str:
    tabs = [(1, CFG.provider_name or "Provider 1", _lines_in_use(), True)]
    tabs += [(p.number, p.name, p.lines or p.state, p.state == "Running") for p in _PROVIDERS.all]
    tabs = [(number, _display_text(name), lines, well) for number, name, lines, well in tabs]
    # In a narrow terminal names get shorter, and those of the others go first.
    room = columns - 2 - sum(len(lines) + 7 for _, _, lines, _ in tabs)
    if room < 0:
        tabs = [(number, name, "Gone" if lines == coaxial.GONE else lines, well) for number, name, lines, well in tabs]
        # Without any names, and with a short one for the one on the screen. Those far from it are left out.
        while len(tabs) > 1 and sum(len(f"{number}{lines}") + 4 for number, _, lines, _ in tabs) + 7 > columns:
            tabs.remove(max(tabs, key=lambda tab: abs(tab[0] - _hud_provider)))
        room = columns - 2 - sum(len(lines) + 7 for _, _, lines, _ in tabs)
    widths = {number: _terminal_width(name) for number, name, _, _ in tabs}
    if sum(widths.values()) > room:
        own = min(widths[_hud_provider], max(4, room))
        others = max(0, room - own) // max(1, len(tabs) - 1)
        widths = {number: own if number == _hud_provider else min(w, others) if others > 2 else 0 for number, w in widths.items()}
    return " " + " ".join(
        ("\033[7m" if number == _hud_provider else "") + (W if well else cY) + f" {number} "
        + (_terminal_fit(name, widths[number]) + "  " if widths[number] else "") + ("" if not widths[number] and not well else lines) + " " + RST
        for number, name, lines, well in tabs)

def terminal_hud_loop(screen: Optional[_Screen] = None) -> None:
    """Draws the terminal until the end, or one picture of it for `screen`."""
    global _hud_keys
    out = sys.stdout if screen is None else screen
    if screen is None and not sys.stdout.isatty():
        if not os.environ.get(providers.CHILD): log("Non-TTY environment detected — disabling terminal HUD", "NOTE")
        return

    used = 0   # lines of the terminal

    def print_keys(columns: int, pages: bool) -> None:
        if used < shutil.get_terminal_size()[1]:
            out.write("\r\033[2K" + _terminal_keys_line(columns, pages))

    def print_safe(line: str, max_w: int) -> None:
        nonlocal used
        used += 1
        text = _terminal_fit(line, min(max_w, _terminal_width(line)))
        out.write(f"\r\033[2K{text}{RST}\n")

    if screen is None and (_PLAYERS is not None or CFG.providers) and globals().get("_terminal_protection") is not None:
        _hud_keys = _terminal_protection.read_keys()
    if screen is None: out.write("\033[?25l\033[?7l\033[r\033[2J\033[H")
    _last_hud_exc = ""

    while not APP.shutdown_event.is_set():
        try:
            phys_cols = shutil.get_terminal_size()[0] if screen is None else screen.columns
            actual_cols  = max(10, phys_cols)
            layout_cols  = actual_cols

            used = 0
            if screen is None:
                out.write("\033[H")
                if _PROVIDERS is not None:
                    print_safe(_provider_tabs(actual_cols), actual_cols)
                if _hud_page == "INFO":
                    print_safe(_terminal_title_row(actual_cols, _format_uptime() if DAEMON_START_TIME else ""), actual_cols)
                    for line in ["", _terminal_tabs({}, "INFO"), *_terminal_info_lines(_hud_provider, actual_cols)]:
                        print_safe(line, actual_cols)
                    out.write("\033[J")
                    out.flush()
                    if _hud_wait(CFG.hud_refresh_secs): break
                    continue
                if _PROVIDERS is not None:
                    if _hud_provider > 1:
                        text = _PROVIDERS.screen(_hud_provider, actual_cols, _hud_page)
                        used += text.count("\n")
                        out.write(text)
                        print_keys(actual_cols, "Login Info" in text)
                        out.write("\033[J")
                        out.flush()
                        if _hud_wait(CFG.hud_refresh_secs): break
                        continue

            print_safe(_terminal_title_row(actual_cols, _format_uptime() if DAEMON_START_TIME else ""), actual_cols)

            health  = system_health()
            disk_mb = get_buffer_dir_mb()
            max_mb  = (CFG.available_tuners * CFG.max_buffer_bytes) / 1_048_576
            warn_mb = int(max_mb * 0.80)
            crit_mb = int(max_mb * 0.95)

            h_dot, h_lbl = (
                (f"{cG}●{RST}", f"{cG}{'NOMINAL':<{HEALTH_LABEL_WIDTH}}{RST}")   if health == "GREEN"  else
                (f"{cY}●{RST}", f"{cY}{'DEGRADED':<{HEALTH_LABEL_WIDTH}}{RST}") if health == "YELLOW" else
                (f"{cR}●{RST}", f"{cR}{'OUTAGE':<{HEALTH_LABEL_WIDTH}}{RST}")
            )
            
            buf_col = cG
            if disk_mb >= warn_mb: buf_col = cY
            if disk_mb >= crit_mb: buf_col = cR
            is_ram  = is_buffer_on_ram()
            buf_lbl = "Buffer"

            with _state.lock:
                active_n          = sum(1 for t in _state.tuners.values() if t.status not in ("IDLE", "DEAD"))
                total_absorbed    = _state.total_absorbed
                total_recoveries  = _state.total_recoveries
                sessions_n        = _state.sessions_total
            recovery_seconds = _total_recovery_seconds()
            with _lineup_lock:
                lineup_n = len(UPSTREAM_LINEUP)
            if health == "GREEN" and has_lineup(CFG) and not lineup_n:
                h_dot, h_lbl = f"{cY}●{RST}", f"{cY}NO CHANNELS{RST}"

            absorbed_str = f"{W}{total_absorbed}{RST}"
            recovery_summary = _format_recovery_summary(
                total_recoveries,
                recovery_seconds,
            )
            recovery_str = f"{W}{recovery_summary}{RST}"
            buffer_display = f"{disk_mb:4.0f} MB"
            sysbar_parts = [
                f"{h_dot} {h_lbl}",
                *([f"{DIM}Lineup:{RST} {W}{lineup_n}{RST}"] if has_lineup(CFG) else []),
                f"{DIM}Tuners in use:{RST} {W}{active_n}/{CFG.available_tuners}{RST}",
                f"{DIM}◉ Absorbed:{RST} {absorbed_str}",
                f"{DIM}↻ Recovered:{RST} {recovery_str}",
            ]
            sysbar_parts.append(
                f"{DIM}Sessions:{RST} {W}{sessions_n}{RST}"
            )
            sysbar_parts.append(
                f"{DIM}{buf_lbl}:{RST}  {buf_col}{buffer_display}{RST}"
            )
            page = "LIVE" if _PLAYERS is None else _hud_page if screen is None else screen.page
            if page != "LIVE":   # the others are about the live engine, which has no part in these
                sysbar_parts = [f"{DIM}Tuners in use:{RST} {W}{active_n}/{CFG.available_tuners}{RST}"]
            print_safe(_terminal_metric_row(_terminal_metrics_that_fit(sysbar_parts, actual_cols), actual_cols), actual_cols)

            with _state.lock:
                _raw_hud = []
                for i in range(1, CFG.available_tuners + 1):
                    tid = f"T{i}"
                    t   = _state.tuners[tid]
                    _raw_hud.append({
                        "tid":       tid,
                        "status":    _operator_tuner_status(
                            t.status,
                            t.recovery_display_streaming,
                            t.slate_since,
                        ),
                        "secured":   t.secured,
                        "channel":   t.channel_name,
                        "ch_id":     t.channel_id,
                        "epg_id":    t.epg_channel_id,
                        "sess":      t.session_start,
                        "stall_s":   t.stall_since,
                        "slate_s":   t.slate_since,
                        "recoveries": t.session_recoveries,
                        "absorbed": t.session_absorbed,
                        "vcodec":    t.slate_vcodec if t.slate_since is not None else t.last_vcodec,
                        "acodec":    t.slate_acodec if t.slate_since is not None else _audio_label(t),
                        "bps":       t.slate_bps if t.slate_since is not None else t.stream_bps,
                        "playing":   t.playing if t.status == PASS_THROUGH else None,
                    })

            snaps = []
            for raw in _raw_hud:
                programme = _operator_current_program(
                    raw["status"],
                    raw["ch_id"],
                    epg_channel_id=raw["epg_id"],
                )
                snaps.append({
                    **raw,
                    "title":  programme.get("title", ""),
                    "prog_s": programme.get("start", 0.0),
                    "prog_e": programme.get("stop", 0.0),
                })

            if _PLAYERS is not None:
                counts = {}
                for raw in _raw_hud:
                    if raw["status"] not in ("IDLE", "DEAD"):
                        name = raw["playing"].page if raw["playing"] else "LIVE"
                        counts[name] = counts.get(name, 0) + 1
                print_safe(_terminal_tabs(counts, page), actual_cols)
            table = _terminal_table_lines(snaps, actual_cols) if page == "LIVE" else _terminal_page_lines(
                [dict(tid=raw["tid"], since=raw["sess"], kind=p.kind, title=p.title, show=p.show, channel=p.channel,
                      aired=p.aired, player=p.player, part=p.part(), speed=p.speed())
                 for raw in _raw_hud if (p := raw["playing"]) and p.page == page], page, actual_cols, len(snaps))
            for line in table:
                print_safe(line, actual_cols)
            print_safe(f"  {DIM}RECENT EVENTS{RST}", actual_cols)

            with _state.lock:
                recent = list(_state.log_history)[-CFG.hud_recent_events_rows:]
            if recent:
                for entry in recent:
                    lvl    = entry["level"]
                    lv_col = RECENT_EVENT_COLOR.get(lvl, DIM)
                    display_msg = _terminal_isolate(_display_text(entry.get("display_msg", entry["msg"])))
                    print_safe(
                        f"  {DIM}{entry['ts']}{RST}  "
                        f"{lv_col}{lvl.ljust(4)}{RST}  "
                        f"{W}{display_msg}{RST}",
                        actual_cols - 2,
                    )
            else:
                print_safe(f"  {DIM}Awaiting events…{RST}", actual_cols)

            if screen is not None: return
            print_keys(actual_cols, _PLAYERS is not None)
            out.write("\033[J")
            out.flush()
            if _hud_wait(CFG.hud_refresh_secs):
                break
        except Exception as exc:
            err_str = f"{type(exc).__name__}: {exc}"
            if err_str != _last_hud_exc:
                _last_hud_exc = err_str
                try: log(f"HUD render error — {err_str}", "WARN", hud_silent=True)
                except Exception: pass
            if screen is not None: raise
            if _hud_wait(CFG.hud_refresh_secs):
                break

# ══════════════════════════════════════════════════════════════════════════════
#  WEB DASHBOARD  (port: dashboard_port)
# ══════════════════════════════════════════════════════════════════════════════

def _build_status_dict() -> dict:
    if _state is None: return {}
    with _state.lock:
        _raw_tuners = []
        for i in range(1, CFG.available_tuners + 1):
            tid  = f"T{i}"
            t    = _state.tuners[tid]
            _raw_tuners.append({
                "id":             tid,
                "status":         _operator_tuner_status(
                    t.status,
                    t.recovery_display_streaming,
                    t.slate_since,
                ),
                "secured":        t.secured,
                "channel":        t.channel_name or "",
                "ch_id":          t.channel_id,
                "epg_id":         t.epg_channel_id,
                "sess":           t.session_start,
                "stall_s":        t.stall_since,
                "slate_s":        t.slate_since,
                "video_codec":    t.slate_vcodec if t.slate_since is not None else t.last_vcodec,
                "audio_codec":    t.slate_acodec if t.slate_since is not None else _audio_label(t),
                "bps":            t.slate_bps if t.slate_since is not None else t.stream_bps,
                "outage_count":   t.outage_count,
                "session_recoveries": t.session_recoveries,
                "session_absorbed": t.session_absorbed,
                "tuner":          t,
                "playing":        t.playing if t.status == PASS_THROUGH else None,
            })
        backend_faults    = _state.total_backend_faults
        total_drops       = _state.total_downstream_drops
        total_absorbed    = _state.total_absorbed
        total_recoveries  = _state.total_recoveries
        active_stalls     = _state.active_stalls
        sessions_n        = _state.sessions_total
        recent_log        = list(_state.log_history)[-CFG.web_recent_events_rows:]
    recovery_seconds = _total_recovery_seconds()

    with _lineup_lock: lineup_n = len(UPSTREAM_LINEUP)

    tuner_snaps = []
    for r in _raw_tuners:
        # Do not acquire a tuner lock while holding the global state lock.
        programme = _operator_current_program(r["status"], r["ch_id"], epg_channel_id=r["epg_id"])

        # Centralized explicit state calculation
        hud_text, elapsed, _, status_class = _operator_status_fields(r["status"], r["secured"], r["sess"], r["stall_s"], r["slate_s"])

        playing = r["playing"]
        if playing is not None:
            hud_text = f"● {playing.page}"
            r["channel"] = playing.channel if playing.page == "CATCH-UP" else playing.kind.capitalize()
            programme = {"title": f"{playing.show}, {playing.aired}" if playing.show else playing.title}
            r["bps"] = playing.speed()

        tuner_snaps.append({
            "id":             r["id"],
            "status":         r["status"],
            "display_status": hud_text,
            "elapsed":        elapsed,
            "status_class":   status_class,
            "secured":        r["secured"],
            "channel":        r["channel"] if r["status"] not in ("IDLE", "DEAD") else "",
            "title":          programme.get("title", ""),
            "progress_start": programme.get("start", 0.0),
            "progress_end":   programme.get("stop", 0.0),
            "video_codec":    r["video_codec"],
            "audio_codec":    r["audio_codec"],
            "bps":            r["bps"],
            "outage_count":   r["outage_count"],
            "session_recoveries": r["session_recoveries"] if r["status"] not in ("IDLE", "DEAD") else 0,
            "session_absorbed": r["session_absorbed"] if r["status"] not in ("IDLE", "DEAD") else 0,
        })

    health   = system_health()
    active_n = sum(1 for s in tuner_snaps if s["status"] not in ("IDLE", "DEAD"))
    max_mb   = (CFG.available_tuners * CFG.max_buffer_bytes) / 1_048_576
    is_ram   = is_buffer_on_ram()

    return {
        "version":        VERSION,
        "provider":       os.environ.get(providers.CHILD) or (CFG.provider_name or "Provider 1" if CFG.providers else ""),
        "update_available": _UPDATE_SERVICE.notification() if _UPDATE_SERVICE else None,
        "health":         health,
        "uptime":         _format_uptime(),
        "lineup_count":   lineup_n,
        "active_tuners":  active_n,
        "total_tuners":   CFG.available_tuners,
        "backend_faults": backend_faults,
        "total_absorbed": total_absorbed,
        "total_recoveries": total_recoveries,
        "recovery_time_seconds": recovery_seconds,
        "recovery_time":  _format_hhmmss(recovery_seconds),
        "total_drops":    total_drops,
        "active_stalls":  active_stalls,
        "sessions_total": sessions_n,
        "buffer_mb":      get_buffer_dir_mb(),
        "buffer_backend": "RAM" if is_ram else "Disk",
        "disk_warn_mb":   int(max_mb * 0.80),
        "disk_crit_mb":   int(max_mb * 0.95),
        "tuners":         tuner_snaps,
        "recent_events":  [
            {
                "ts": e["ts"],
                "level": e["level"],
                "msg": e.get("display_msg", e["msg"]),
                "display_parts": _web_event_parts(e.get("display_msg", e["msg"])),
            }
            for e in reversed(recent_log)
        ],
    }

def _web_event_parts(message: str) -> list[str]:
    """Split established event labels for HTML isolation only; retain all text."""
    if not any(unicodedata.bidirectional(c) in ("R", "AL") for c in message):
        return [message]
    match = (re.match(r"^()(.+)( refused: (?:all \d+ tuners are|the only tuner is) in use.*)$", message)
             or re.match(r"^(T\d+: )(.+?)(  \S.*)$", message))
    if not match:
        return [message]
    prefix, label, operation = match.groups()
    channel, separator, programme = label.partition(" — ")
    return [prefix, channel, separator, programme, operation]


def _web_event_html(message: str) -> str:
    parts = _web_event_parts(message)
    return ''.join(
        f'<bdi dir="auto">{html.escape(_display_text(part))}</bdi>'
        if len(parts) == 5 and i in (1, 3) and part else html.escape(_display_text(part))
        for i, part in enumerate(parts))


def _render_web_status_line(status: dict) -> str:
    """Render the runtime status metrics."""
    if not status:
        return (
            '<div class="sysbar" id="sysbar">'
            '<span><span id="health-dot" style="color:#d29922">●</span>'
            '<span id="health-lbl" style="color:#d29922">STARTING</span></span>'
            f'{"<span class=\"sep\">│</span><span class=\"compact-metric\"><span class=\"dim\">Lineup:</span> <span id=\"sb-lineup\">0</span></span>" if has_lineup(CFG) else ""}'
            '<span class="sep">│</span><span class="compact-metric"><span class="dim">Active:</span> <span id="sb-active">0/0</span></span>'
            '<span class="sep">│</span><span class="compact-metric"><span class="dim">◉ Absorbed:</span> <span style="gap:0"><span id="sb-absorbed">0</span></span></span>'
            '<span class="sep">│</span><span class="compact-metric"><span class="dim">↻ Recovered:</span> <span style="gap:0"><span id="sb-recoveries">0</span></span></span>'
            '<span class="sep">│</span><span class="compact-metric"><span class="dim">Sessions:</span> <span id="sb-sessions">0</span></span>'
            '<span class="sep">│</span><span class="compact-metric"><span class="dim" id="sb-buf-lbl">Buffer:</span> <span id="sb-buf">0 MB</span></span>'
            '</div>'
        )
    health_color = {
        "GREEN": "#3fb950", "YELLOW": "#d29922", "RED": "#f85149",
    }.get(status["health"], "#8b949e")
    health_label = {
        "GREEN": "NOMINAL", "YELLOW": "DEGRADED", "RED": "OUTAGE",
    }.get(status["health"], status["health"])
    if status["health"] == "GREEN" and has_lineup(CFG) and not status["lineup_count"]:
        health_color, health_label = "#d29922", "NO CHANNELS"
    absorbed_color = "#c9d1d9"
    lineup_markup = (
        f'<span class="sep">│</span><span class="compact-metric"><span class="dim">Lineup:</span> '
        f'<span id="sb-lineup">{status["lineup_count"]}</span></span>'
        if has_lineup(CFG) else ""
    )
    recoveries_color = "#c9d1d9"
    buffer_color = (
        "#f85149" if status["buffer_mb"] >= status["disk_crit_mb"] else
        "#d29922" if status["buffer_mb"] >= status["disk_warn_mb"] else
        "#3fb950"
    )
    return f"""
  <div class="sysbar" id="sysbar">
    <span><span id="health-dot" style="color:{health_color}">●</span><span id="health-lbl" style="color:{health_color}">{health_label:<{HEALTH_LABEL_WIDTH}}</span></span>
    {lineup_markup}
    <span class="sep">│</span>
    <span class="compact-metric"><span class="dim">Active:</span> <span id="sb-active">{status["active_tuners"]}/{status["total_tuners"]}</span></span>
    <span class="sep">│</span>
    <span class="compact-metric"><span class="dim">◉ Absorbed:</span> <span style="gap:0"><span id="sb-absorbed" style="color:{absorbed_color}">{status["total_absorbed"]}</span></span></span>
    <span class="sep">│</span>
    <span class="compact-metric"><span class="dim">↻ Recovered:</span> <span style="gap:0"><span id="sb-recoveries" style="color:{recoveries_color}">{_format_recovery_summary(status["total_recoveries"], status["recovery_time_seconds"])}</span></span></span>
    <span class="sep">│</span>
    <span class="compact-metric"><span class="dim">Sessions:</span> <span id="sb-sessions">{status["sessions_total"]}</span></span>
    <span class="sep">│</span>
    <span class="compact-metric"><span class="dim" id="sb-buf-lbl">Buffer:</span> <span id="sb-buf" style="color:{buffer_color}">{status["buffer_mb"]:.0f} MB</span></span>
  </div>"""

_WEB_CHROME_CSS = f"""
    h1{{color:#58a6ff;font-size:18px;font-weight:600;letter-spacing:.5px;margin-bottom:4px}}
    .titlebar{{display:flex;align-items:center;justify-content:space-between;gap:16px}}
    .uptime{{color:#c9d1d9;font-size:12px;white-space:nowrap;font-weight:400}}
    .fetch-state{{color:#d29922;font-size:12px;margin-bottom:12px}}
    .sysbar{{color:#c9d1d9;font-size:12px;margin-bottom:20px;display:flex;gap:20px;flex-wrap:wrap;align-items:center}}
    .sysbar span{{display:inline-flex;align-items:center;gap:6px}}
    .sep{{color:#30363d}}
    .dim{{color:#8b949e}}
    #health-lbl{{min-width:{HEALTH_LABEL_WIDTH}ch;white-space:pre}}
    .sysbar .compact-metric{{gap:1ch}}

"""

def _web_title(status: dict) -> str:
    """With the name of the provider when there are several."""
    return f"XCstream v{VERSION}" + (f" · {status['provider']}" if status.get("provider") else "")

def _render_web_header(status: dict) -> str:
    """Render the standalone title, top-right uptime and runtime metrics."""
    notice = status.get('update_available') or {}
    update_url = str(notice.get('url', ''))
    update_version = str(notice.get('version', ''))
    visible = bool(update_version and update_url == 'https://github.com/Xboxilla/XCstream/releases/tag/' + update_version)
    update_link = (f'<a id="update-notice" style="color:#d29922;font-size:13px" '
                   f'href="{html.escape(update_url if visible else "", quote=True)}" '
                   f'target="_blank" rel="noopener noreferrer"{ "" if visible else " hidden"}>'
                   f'{html.escape("Update available: " + update_version + " ↗") if visible else ""}</a>')
    return (
        f'<div class="titlebar"><div style="display:flex;align-items:baseline;gap:12px;flex-wrap:wrap"><h1 id="product-title">{html.escape(_web_title(status))}</h1>{update_link}</div>'
        f'<span class="uptime" id="header-uptime">↑ {html.escape(status.get("uptime", ""))}</span></div>{_render_web_status_line(status)}'
    )


def _web_status_script() -> str:
    """Update runtime metrics; no configuration or liveness animation."""
    return f"""
function applyWebStatus(d,titleSuffix){{
  if(!d||!d.version)return;
  const productTitle='XCstream v'+d.version+(d.provider?' · '+d.provider:'');
  document.title=productTitle+(titleSuffix||'');
  document.getElementById('product-title').textContent=productTitle;
  const notice=document.getElementById('update-notice');
  if(notice){{
    const u=d.update_available;
    const valid=u&&typeof u.version==='string'&&/^v[0-9A-Za-z.+-]+$/.test(u.version)&&
      u.url==='https://github.com/Xboxilla/XCstream/releases/tag/'+u.version;
    notice.hidden=!valid;
    notice.textContent=valid?'Update available: '+u.version+' ↗':'';
    notice.href=valid?u.url:'';
  }}
  const lineup=document.getElementById('sb-lineup');
  const empty=d.health==='GREEN'&&lineup&&!d.lineup_count;
  const hc=empty?'#d29922':{{GREEN:'#3fb950',YELLOW:'#d29922',RED:'#f85149'}}[d.health]||'#8b949e';
  const hl=empty?'NO CHANNELS':{{GREEN:'NOMINAL',YELLOW:'DEGRADED',RED:'OUTAGE'}}[d.health]||d.health;
  document.getElementById('health-dot').style.color=hc;
  document.getElementById('health-lbl').style.color=hc;
  document.getElementById('health-lbl').textContent=hl.padEnd({HEALTH_LABEL_WIDTH},' ');
  if(lineup)lineup.textContent=String(d.lineup_count);
  document.getElementById('sb-active').textContent=d.active_tuners+'/'+d.total_tuners;
  const absorbed=document.getElementById('sb-absorbed');
  absorbed.textContent=d.total_absorbed;absorbed.style.color='#c9d1d9';
  const recoveries=document.getElementById('sb-recoveries');
  const recoverySeconds=Math.max(0,Math.trunc(Number(d.recovery_time_seconds)||0));
  const recoveryHours=Math.trunc(recoverySeconds/3600);
  const recoveryMinutes=Math.trunc((recoverySeconds%3600)/60);
  const recoveryRemainder=recoverySeconds%60;
  const recoveryDuration=recoveryHours
    ?recoveryHours+'h '+recoveryMinutes+'m '+recoveryRemainder+'s'
    :recoveryMinutes?recoveryMinutes+'m '+recoveryRemainder+'s':recoveryRemainder+'s';
  recoveries.textContent=d.total_recoveries>0
    ?d.total_recoveries+' ('+recoveryDuration+')':'0';
  recoveries.style.color='#c9d1d9';
  document.getElementById('sb-sessions').textContent=d.sessions_total;
  document.getElementById('sb-buf-lbl').textContent='Buffer:';
  const buffer=document.getElementById('sb-buf');
  buffer.textContent=String(Math.round(d.buffer_mb))+' MB';
  buffer.style.color=d.buffer_mb>=d.disk_crit_mb?'#f85149':d.buffer_mb>=d.disk_warn_mb?'#d29922':'#3fb950';
  document.getElementById('header-uptime').textContent=d.uptime?('↑ '+d.uptime):'';
}}

"""

def _render_dashboard() -> str:
    d = _build_status_dict()
    if not d: return "<html><body>Starting up…</body></html>"

    def fmt_bps_html(bps: float) -> str:
        if bps <= 0: return ""
        mbps = (bps * 8) / 1_000_000.0
        return f"{mbps:.0f}" if mbps >= 10 else f"{mbps:.1f}"

    def prog_bar_html(t_start: float, t_end: float) -> str:
        now = time.time()
        if (
            t_end <= 0
            or t_start <= 0
            or t_end <= t_start
            or now >= t_end
        ):
            return ""
        pct = max(0.0, min(1.0, (now - t_start) / (t_end - t_start)))
        width = round(pct * 110)
        return (
            '<div style="background:#21262d;border-radius:3px;height:6px;'
            'width:110px;display:inline-block;vertical-align:middle">'
            f'<div style="background:#3fb950;height:6px;border-radius:3px;'
            f'width:{width}px"></div></div>&nbsp;'
            f'<span style="color:#8b949e;font-size:11px;vertical-align:middle">'
            f'{round(pct * 100)}%</span>'
        )

    def _h(v) -> str:
        # Mirrors the esc() helper the client-side poller already applies.
        # Channel names originate from the upstream M3U and are untrusted text.
        return html.escape(_display_text(v))

    tuner_rows = ""
    for s in d["tuners"]:
        # Apply strict display colors mapping from status_class
        sc = {
            "idle": "#8b949e",
            "streaming": "#3fb950",
            "stalled": "#d29922",
            "outage": "#f85149",
            "tuning": "#d29922"
        }.get(s["status_class"], "#8b949e")

        codec = (f"{_h(s['video_codec'])}/{_h(s['audio_codec'])}" if s["status"] not in ("IDLE", "DEAD")
                 and (s["status"] not in ("TUNING", "PASS") or s["video_codec"] != "---" or s["audio_codec"] != "---") else "")
        bps_s = fmt_bps_html(s["bps"]) if s["status"] not in ("IDLE", "DEAD") else ""
        bar = (
            prog_bar_html(s["progress_start"], s["progress_end"])
            if s["status"] not in ("IDLE", "DEAD", "TUNING")
            else ""
        )

        tuner_rows += (
            f"<tr data-tuner='{_h(s['id'])}'>"
            f"<td style='color:#8b949e'>{_h(s['id'])}</td>"
            f"<td class='status-col' style='color:{sc};font-weight:500'><span class='status-label'>{_h(s['display_status'])}</span><span>{_h(s['elapsed'])}</span></td>"
            f"<td class='count-col'>{_h(_session_count_text(s['session_absorbed'], 99, '◉'))}</td>"
            f"<td class='count-col'>{_h(_session_count_text(s['session_recoveries'], 9, '↻'))}</td>"
            f"<td class='channel-col' style='color:#58a6ff'>{_h(s['channel'])}</td>"
            f"<td class='airing-col'>{_h(s['title'])}</td>"
            f"<td class='prog-col'>{bar}</td>"
            f"<td style='color:#58a6ff;font-family:monospace'>{codec}</td>"
            f"<td style='color:#3fb950;text-align:right;font-family:monospace'>{_h(bps_s)}</td>"
            f"</tr>\n"
        )

    level_colors = {"INFO": "#8b949e", "WARN": "#d29922", "FAIL": "#f85149", "NOTE": "#8b949e"}
    event_rows = ""
    # The status payload is newest-first; the Dashboard flows chronologically
    # like the terminal HUD, with the latest event on the bottom row.
    for e in reversed(d["recent_events"]):
        lc = level_colors.get(e["level"], "#8b949e")
        event_rows += (
            f"<tr><td style='color:#484f58;white-space:nowrap'>{_h(e['ts'])}</td>"
            f"<td style='color:{lc};font-weight:500'>{_h(e['level'])}</td>"
            f"<td class='event-message'>{_web_event_html(e['msg'])}</td></tr>\n"
        )
    if not event_rows: event_rows = "<tr><td colspan='3' style='color:#484f58'>Awaiting events…</td></tr>"

    # Build the bootstrap payload before entering the HTML f-string. Python
    # rejects backslashes inside f-string expressions on older macOS runtimes.
    boot_json = json.dumps(d).replace("</", "<\\/")
    web_header = _render_web_header(d)
    status_script = _web_status_script()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{html.escape(_web_title(d))}</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{background:#0d1117;color:#c9d1d9;font-family:'JetBrains Mono','Consolas','Courier New',monospace;font-size:13px;padding:20px 24px;min-height:100vh;display:flex;flex-direction:column}}
    {_WEB_CHROME_CSS}
    table{{border-collapse:collapse;width:100%;margin-bottom:28px}}
    th{{background:#161b22;color:#8b949e;text-transform:uppercase;font-size:10px;letter-spacing:.8px;padding:7px 12px;text-align:left;border-bottom:1px solid #30363d;white-space:nowrap}}
    td{{padding:7px 12px;border-bottom:1px solid #21262d;vertical-align:middle}}
    tr:last-child td{{border-bottom:none}}
    tr:hover td{{background:#161b22}}
    .section-title{{color:#8b949e;font-size:10px;text-transform:uppercase;letter-spacing:.8px;margin-bottom:8px}}
    .prog-col{{width:160px;min-width:160px;max-width:160px;white-space:nowrap}}
    .tuner-table-wrap{{overflow-x:auto}}
    .tuner-table{{table-layout:fixed;min-width:1040px}}
    .tuner-table col.id-col{{width:48px}}
    .tuner-table col.status-col{{width:180px}}
    .tuner-table col.count-col{{width:28px}}
    .tuner-table col.count-col:nth-child(4){{width:56px}}
    .tuner-table col.channel-col{{width:clamp(210px,18vw,230px)}}
    .tuner-table col.codec-col{{width:110px}}
    .tuner-table col.mbps-col{{width:72px}}
    .tuner-table .status-col{{white-space:nowrap}}
    .tuner-table .status-label{{display:inline-block;width:12ch}}
    .tuner-table .count-col{{color:#8b949e;text-align:right;white-space:nowrap;padding-left:4px;padding-right:4px}}
    .tuner-table td.count-col:nth-child(4),.tuner-table th.count-col:nth-child(4){{padding-right:32px}}
    .tuner-table .channel-col,.tuner-table .airing-col{{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    table{{direction:ltr}}
    td{{unicode-bidi:isolate;direction:ltr}}
    .channel-col,.airing-col,.event-message{{unicode-bidi:plaintext;text-align:left}}
    .prog-col{{direction:ltr;unicode-bidi:isolate}}
    .event-message{{unicode-bidi:isolate;direction:ltr;color:#c9d1d9!important}}
    .events-table{{table-layout:fixed}}
    .events-table col.event-time{{width:calc(8ch + 24px)}}
    .events-table col.event-level{{width:calc(5ch + 24px)}}
  </style>
</head>
<body>
  {web_header}

  <div class="fetch-state" id="fetch-state" role="status" hidden></div>
  <div class="section-title">TUNERS</div>
  <div class="tuner-table-wrap">
  <table class="tuner-table">
    <colgroup>
      <col class="id-col"><col class="status-col"><col class="count-col"><col class="count-col">
      <col class="channel-col"><col class="airing-col"><col class="prog-col"><col class="codec-col"><col class="mbps-col">
    </colgroup>
    <thead><tr>
      <th>ID</th><th class="status-col">STATUS</th><th class="count-col">◉</th><th class="count-col">↻</th><th>CHANNEL</th><th>NOW AIRING</th>
      <th class="prog-col">PROGRESS</th><th>CODEC</th>
      <th style="text-align:right">MBPS</th>
    </tr></thead>
    <tbody id="tuner-tbody">{tuner_rows}</tbody>
  </table>
  </div>

  <div class="section-title">Recent Events</div>
  <table class="events-table">
    <colgroup><col class="event-time"><col class="event-level"><col></colgroup>
    <thead><tr><th>Time</th><th>Level</th><th>Message</th></tr></thead>
    <tbody id="event-tbody">{event_rows}</tbody>
  </table>


<script>
{status_script}
function esc(s){{return String(s).replace(/[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g,'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}}
function sessionCount(n,limit,symbol){{return n>limit?symbol:n>0?String(n):'';}}
function eventMessage(e){{
  const parts=e.display_parts;
  if(!Array.isArray(parts)||parts.length!==5||parts.join('')!==e.msg)return esc(e.msg);
  return parts.map((part,i)=>(i===1||i===3)&&part?'<bdi dir="auto">'+esc(part)+'</bdi>':esc(part)).join('');
}}
function fmtMbps(bps){{if(bps<=0)return'';const m=(bps*8)/1e6;return m>=10?Math.round(m).toString():m.toFixed(1);}}
function progBar(s,e){{
  const now=Date.now()/1000;
  if(e<=0||s<=0||e<=s||now>=e)return'';
  const pct=Math.max(0,Math.min(1,(now-s)/(e-s)));
  const w=Math.round(pct*110),plab=Math.round(pct*100);
  return'<div style="background:#21262d;border-radius:3px;height:6px;width:110px;display:inline-block;vertical-align:middle">'
    +'<div style="background:#3fb950;height:6px;border-radius:3px;width:'+w+'px"></div></div>'
    +'&nbsp;<span style="color:#8b949e;font-size:11px;vertical-align:middle">'+plab+'%</span>';
}}
const LEVEL_COLORS={{INFO:'#8b949e',WARN:'#d29922',FAIL:'#f85149',NOTE:'#8b949e'}};
const STATUS_COLORS={{'idle':'#8b949e','streaming':'#3fb950','stalled':'#d29922','outage':'#f85149','tuning':'#d29922'}};

function applyData(d){{
  applyWebStatus(d,'');

  const rows=d.tuners.map(t=>{{
    const sc = STATUS_COLORS[t.status_class] || '#8b949e';
    const codec=(!['IDLE','DEAD'].includes(t.status)&&(!['TUNING','PASS'].includes(t.status)||t.video_codec!=='---'||t.audio_codec!=='---'))
      ?esc(t.video_codec)+'/'+esc(t.audio_codec):'';
    const bps=!['IDLE','DEAD'].includes(t.status)?fmtMbps(t.bps):'';
    const bar=['IDLE','DEAD','TUNING'].includes(t.status)
      ?'':progBar(t.progress_start,t.progress_end);
    
    return'<tr>'
      +'<td style="color:#8b949e">'+esc(t.id)+'</td>'
      +'<td class="status-col" style="color:'+sc+';font-weight:500"><span class="status-label">'+esc(t.display_status)+'</span><span>'+esc(t.elapsed)+'</span></td>'
      +'<td class="count-col">'+esc(sessionCount(t.session_absorbed,99,'◉'))+'</td>'
      +'<td class="count-col">'+esc(sessionCount(t.session_recoveries,9,'↻'))+'</td>'
      +'<td class="channel-col" style="color:#58a6ff">'+esc(t.channel)+'</td>'
      +'<td class="airing-col">'+esc(t.title)+'</td>'
      +'<td class="prog-col">'+bar+'</td>'
      +'<td style="color:#58a6ff;font-family:monospace">'+codec+'</td>'
      +'<td style="color:#3fb950;text-align:right;font-family:monospace">'+esc(bps)+'</td>'
      +'</tr>';
  }});
  document.getElementById('tuner-tbody').innerHTML=rows.join('');
  
  const evRows=d.recent_events.length
    ?[...d.recent_events].reverse().map(e=>{{
        const lc=LEVEL_COLORS[e.level]||'#8b949e';
        return'<tr>'
          +'<td style="color:#484f58;white-space:nowrap">'+esc(e.ts)+'</td>'
          +'<td style="color:'+lc+';font-weight:500">'+esc(e.level)+'</td>'
          +'<td class="event-message">'+eventMessage(e)+'</td>'
          +'</tr>';
      }}).join('')
    :'<tr><td colspan="3" style="color:#484f58">Awaiting events\u2026</td></tr>';
  document.getElementById('event-tbody').innerHTML=evRows;
  
}}
const _boot={boot_json};
setTimeout(()=>applyData(_boot),0);
let pollPending=false;
async function poll(){{
  if(pollPending)return;
  pollPending=true;
  const timeout=new AbortController();
  const timer=setTimeout(()=>timeout.abort(),5000);
  try{{
    const response=await fetch('api/status.json',{{cache:'no-store',signal:timeout.signal}});
    if(!response.ok)throw new Error('status unavailable');
    applyData(await response.json());
    document.getElementById('fetch-state').hidden=true;
  }}catch(_error){{
    const state=document.getElementById('fetch-state');
    state.textContent='Status is stale — connection unavailable; retrying…';state.hidden=false;
  }}finally{{clearTimeout(timer);pollPending=false;}}
}}
setInterval(poll,{int(CFG.web_refresh_secs * 1000)});
</script>
</body>
</html>"""





class DashboardHandler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, format, *args) -> None:
        _http_log_write("INFO", format % args, self.client_address[0])
        
    def log_error(self, format, *args) -> None:
        _http_log_write("ERROR", format % args, self.client_address[0])
        
    def log_request(self, code="-", size="-") -> None:
        if _private_request(getattr(self, "path", "")):
            _http_log_write("REQ", f"Xtream request {code} {size}", self.client_address[0])
            return
        safe_request = re.sub(
            r"([?&]access=)[^&\s]+",
            r"\1<redacted>",
            self.requestline,
            flags=re.IGNORECASE,
        )
        _http_log_write("REQ", f'"{safe_request}" {code} {size}', self.client_address[0])

    def _security_headers(self, *, no_store: bool = True) -> None:
        if no_store:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )

    def _send_bytes(
        self,
        code: int,
        body: bytes,
        content_type: str,
        *,
        no_store: bool = True,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._security_headers(no_store=no_store)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, code: int, payload: dict) -> None:
        self._send_bytes(
            code,
            json.dumps(payload, indent=2, default=str).encode("utf-8"),
            "application/json; charset=utf-8",
        )





    def do_GET(self) -> None:
        try:
            parsed_request = urlsplit(self.path)
            path = parsed_request.path
            if path in ("/", "/dashboard"):
                self._send_bytes(200, _render_dashboard().encode("utf-8"),
                                 "text/html; charset=utf-8")
            elif (path == "/api/screen" and os.environ.get(providers.KEY)
                  and hmac.compare_digest(parse_qs(parsed_request.query).get("key", [""])[0].encode(), os.environ[providers.KEY].encode())):
                if "lines" in parse_qs(parsed_request.query):
                    self._send_bytes(200, _lines_in_use().encode(), "text/plain; charset=utf-8")
                else:
                    asked = parse_qs(parsed_request.query)
                    columns = asked.get("columns", ["120"])[0]
                    screen = _Screen(int(columns) if columns.isdecimal() else 120, asked.get("page", ["LIVE"])[0])
                    terminal_hud_loop(screen)
                    self._send_bytes(200, "".join(screen.parts).encode("utf-8", "replace"), "text/plain; charset=utf-8")
            elif path == "/api/status.json":
                self._send_json(200, _build_status_dict())
            elif path == "/epg.xml":
                if not has_guide(CFG):
                    self._send_bytes(404,b"Not found","text/plain");return
                with _lineup_lock:
                    xml_payload = _PUBLISHED_XMLTV
                if xml_payload:
                    self._send_bytes(
                        200,
                        xml_payload,
                        "application/xml; charset=utf-8",
                        no_store=False,
                        extra_headers={"Cache-Control": "public, max-age=300"},
                    )
                else:
                    self._send_bytes(
                        503,
                        b"EPG XML not yet generated",
                        "text/plain; charset=utf-8",
                    )
            elif path in ("/playlist.m3u", "/m3u"):
                if not CFG.standard_m3u_enabled:
                    self._send_bytes(404,b"Not found","text/plain");return
                m3u_p = APP_DATA_DIR / "XCstream.m3u"
                if m3u_p.exists():
                    with _buffer_reader(m3u_p) as admitted:
                        if not admitted:
                            self._send_bytes(
                                503,
                                b"Server shutting down",
                                "text/plain; charset=utf-8",
                            )
                            return
                        m3u_payload = m3u_p.read_bytes()
                    self._send_bytes(
                        200,
                        m3u_payload,
                        "application/x-mpegurl; charset=utf-8",
                        no_store=False,
                        extra_headers={
                            "Content-Disposition": 'attachment; filename="XCstream.m3u"',
                            "Cache-Control": "public, max-age=60",
                        },
                    )
                else:
                    self._send_bytes(
                        503,
                        b"Playlist not yet generated",
                        "text/plain; charset=utf-8",
                    )
            elif path == "/health":
                self._send_json(
                    200,
                    {
                        "status": "starting" if _state is None else "ok",
                        "version": VERSION,
                    },
                )
            elif _PLAYERS is not None and _PLAYERS.handle(self):
                pass
            else:
                self._send_bytes(404, b"Not found", "text/plain; charset=utf-8")
        except _CLIENT_DISCONNECT_TYPES: pass
        except socket.timeout: pass
        except OSError as exc:
            if exc.errno not in _CLIENT_DISCONNECT_ERRNOS:
                _http_log_write("ERROR", f"Dashboard OSError: {exc}", self.client_address[0])

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        if not _answer_posted_login(self):
            self._send_bytes(404, b"Not found", "text/plain; charset=utf-8")

# ══════════════════════════════════════════════════════════════════════════════
#  SHUTDOWN
# ══════════════════════════════════════════════════════════════════════════════

def _effective_exit_signal(signum: object) -> Optional[int]:
    if isinstance(signum, int):
        return int(signum)
    return int(_PENDING_SIGNAL_EXIT) if _PENDING_SIGNAL_EXIT else None

def ironclad_exit(signum=None, _frame=None) -> None:
    global _EXITING
    # A deferred signal may interrupt startup before main reaches either of
    # its normal APP.wait() exits. Preserve the conventional 128+signal status
    # when atexit subsequently invokes this function without arguments.
    effective_signum = _effective_exit_signal(signum)
    with _EXIT_LOCK:
        if _EXITING:
            return
        _EXITING = True
    APP.request_shutdown()
    others = None
    if _PROVIDERS is not None:   # at the same time as this one's own streams
        others = threading.Thread(target=_PROVIDERS.stop, name="providers-stop")
        others.start()

    # Stop synthetic work immediately, but retain assets until their public
    # Slate processes retire. Windows cannot unlink a still-open media file.
    if MATCHED_SLATE_CACHE is not None:
        MATCHED_SLATE_CACHE.stop.set()

    for server in (_PROXY_HTTPD, _WEB_HTTPD):
        if server is None:
            continue
        shutdown_thread = threading.Thread(
            target=server.shutdown,
            daemon=True,
            name="http-shutdown",
        )
        try:
            shutdown_thread.start()
            shutdown_thread.join(timeout=1.0)
        except Exception as exc:
            _record_internal_issue("HTTP server shutdown failed", exc, level="WARN")
        try:
            server.server_close()
        except Exception as exc:
            _record_internal_issue("HTTP server close failed", exc, level="WARN")

    # Invalidate and stop media generations first. The shutdown event already
    # prevents every application worker from admitting replacement work; final
    # teardown now stops and positively joins each validator before its storage
    # can be retired. Control/probe workers are drained immediately afterward.
    backends_stopped = Engine.kill_all_backends()

    worker_bounds = [_validator_drain_timeout(CFG)]
    if _state is not None:
        with _state.lock:
            worker_tuners = list(_state.tuners.values())
        for worker_tuner in worker_tuners:
            with worker_tuner.lock:
                worker_settings = worker_tuner.settings
                worker_format = worker_tuner.output_format
            if worker_settings is not None:
                worker_bounds.append(
                    _validator_drain_timeout(worker_settings)
                    + max(
                        float(worker_settings.process_terminate_timeout_secs),
                        0.0,
                    )
                )
    workers_drained = APP.join_workers(max(worker_bounds) + 3.0)
    if not workers_drained:
        print(
            "[WARN] Application workers exceeded the shutdown drain deadline; "
            "owned buffer storage will remain attached for safety.",
            file=sys.stderr,
        )

    # ThreadingHTTPServer request threads are framework-owned. Media handlers
    # carry explicit reader leases, so storage detach additionally requires
    # proof that those finite reads or TS delivery loops observed the final
    # DEAD fence and released their paths.
    readers_drained = _close_buffer_reader_admission_and_wait(
        max(2.0, float(XCstreamProxyHandler.timeout) + 1.0)
    )
    if not readers_drained:
        print(
            "[WARN] HTTP/media readers exceeded the shutdown drain deadline; "
            "owned buffer storage will remain attached for safety.",
            file=sys.stderr,
        )

    matched_cache_drained = MATCHED_SLATE_CACHE is None
    if MATCHED_SLATE_CACHE is not None and backends_stopped and workers_drained:
        try:
            matched_cache_drained = MATCHED_SLATE_CACHE.shutdown()
        except Exception:
            print('[WARN] Match Slate cleanup incomplete; owned storage retained for safety.', file=sys.stderr)

    if workers_drained and backends_stopped and readers_drained and matched_cache_drained:
        if _state is not None:
            with _state.lock:
                shutdown_tuners = list(_state.tuners.values())
            for shutdown_tuner in shutdown_tuners:
                Engine._evacuate_buffer(
                    shutdown_tuner,
                    shutdown_owned=True,
                )
        if Platform.IS_MACOS and _RAMDISK_MOUNT:
            _detach_ramdisk_macos(_RAMDISK_MOUNT)
        if Platform.IS_LINUX and _LINUX_RAMDISK_DIR:
            _cleanup_ramdisk_linux(_LINUX_RAMDISK_DIR)
    else:
        print(
            "[WARN] Recovery, backend, or reader teardown exceeded its forced "
            "deadline; owned buffer storage was left attached for safety.",
            file=sys.stderr,
        )

    if others is not None:
        others.join(45)
    # Give the asynchronous disk logger a bounded chance to commit its tail.
    LOG_STOP_EVENT.set()
    log_deadline = time.monotonic() + 1.5
    while getattr(LOG_QUEUE, "unfinished_tasks", 0) and time.monotonic() < log_deadline:
        time.sleep(0.02)
    _release_instance_lock()
    try:
        sys.stdout.write("\033[?25h\033[?7h\033[r\033[2J\033[H")
        sys.stdout.flush()
    except Exception:
        pass
    # atexit must return normally so Python preserves the real exit status
    # (including an unhandled startup exception). Signal handlers terminate
    # explicitly with the conventional 128+signal status.
    protection = globals().get('_terminal_protection')
    if protection is not None:
        protection.restore()  # os._exit bypasses the remaining atexit callbacks.
    if effective_signum is not None:
        os._exit(128 + effective_signum)

def _deferred_signal_handler(signum, _frame) -> None:
    """Record the signal, then unwind before the atexit cleanup owner runs."""
    global _PENDING_SIGNAL_EXIT
    if _EXITING or _PENDING_SIGNAL_EXIT:
        return
    if not _PENDING_SIGNAL_EXIT:
        _PENDING_SIGNAL_EXIT = int(signum)
    # threading.Event.set() owns an internal non-reentrant Condition and is not
    # safe against same-thread signal reentry. SystemExit unwinds any
    # interrupted with-block first; atexit then invokes ironclad_exit(), which
    # raises the application fence and performs cleanup exactly once.
    raise SystemExit(128 + int(signum))


# ══════════════════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

def _validate_service_config(candidate: Config, *, check_input_files=True) -> None:
    validate_sources(candidate)
    failover.validate(candidate)
    if candidate.tuner_limit is not True:
        raise ValueError('Tuner Limit OFF is not available; use ON until managed additional sessions are qualified.')
    if not _valid_host_token(candidate.server_host):
        raise ValueError('Listener address is invalid')
    if candidate.m3u_host and not _valid_advertised_host(candidate.m3u_host):
        raise ValueError('Advertised host is invalid')
    if candidate.proxy_port == candidate.dashboard_port:
        raise ValueError("Proxy and dashboard ports must be different")
    from xcstream.input_sources import live_source
    for label, value in (("M3U lineup", candidate.m3u_path if has_lineup(candidate) and live_source(candidate)=='m3u' else ''), ("XMLTV guide", candidate.xmltv_path if has_guide(candidate) and candidate.epg_source != 'xtream' else '')):
        if value:
            if is_url(value):
                checked_url(value)
                continue
            # An unavailable playlist is retried by the lineup refresh loop.
            if not check_input_files or label == "M3U lineup": continue
            try:
                with Path(value).open("rb") as handle: handle.read(1)
            except OSError:
                raise ValueError(f"{label} file is not readable") from None
    _qualify_setup_media_tools(candidate)


def _media_server_urls(config: Config) -> list[tuple[str, str]]:
    """One endpoint mapping for Setup completion and ordinary terminal output."""
    host = config.m3u_host or (config.server_host if config.server_host not in ('', '0.0.0.0', '::') else get_public_host())
    if ":" in host and not host.startswith("["): host = "[" + host + "]"
    urls = []
    if has_lineup(config) and config.standard_m3u_enabled:
        urls.append(('M3U', f'http://{host}:{config.dashboard_port}/playlist.m3u'))
    if has_guide(config):
        urls.append(('EPG', f'http://{host}:{config.dashboard_port}/epg.xml'))
    if config.direct_enabled:
        urls.append(('Direct', f'http://{host}:{config.proxy_port}/direct'))
    if config.hdhomerun_enabled:
        urls.append(('HDHomeRun', f'http://{host}:{config.proxy_port}'))
    urls.append(('Dashboard', f'http://{host}:{config.dashboard_port}/dashboard'))
    return urls


def _print_media_server_urls(config: Config) -> None:
    heading = setup_text("Media Server URLs" if has_lineup(config) else "Service URLs", cC, reset=RST)
    print(heading, flush=True)
    for label, url in _media_server_urls(config):
        print(f'{label}: {url}', flush=True)


def _qualify_setup_tool(command: str, name: str) -> str:
    """Field-local setup feedback using the same executable/identity rules as startup."""
    path = setup_path(command)
    if (not path.is_file() or not os.access(path, os.X_OK)
            or _get_cmd_version(str(path), name) in ("NOT FOUND", "ERROR", "OK")):
        raise ValueError(f"That file is not an executable {name} binary.")
    return str(path)


def _qualify_setup_media_tools(candidate: Config) -> tuple[str, str]:
    """Preview the existing CLI > ENV > JSON/default media pair without saving overrides."""
    if _PROCESS_MEDIA_TOOLS:
        pair = _PROCESS_MEDIA_TOOLS
    elif 'XC_FFMPEG_PATH' in os.environ or 'XC_FFPROBE_PATH' in os.environ:
        pair = (os.environ.get('XC_FFMPEG_PATH', ''), os.environ.get('XC_FFPROBE_PATH', ''))
    else:
        pair = (candidate.ffmpeg_path, candidate.ffprobe_path) if candidate.ffmpeg_path or candidate.ffprobe_path else None
    return discover_compatible_pair(_SCRIPT_DIR, pair, _fixed_slate_overlays())


def _verify_setup_source(candidate: Config, *, backup=False) -> int | CatalogCheck:
    """Fresh, disposable verification using the actual runtime lineup parser."""
    with tempfile.TemporaryDirectory(prefix="xcstream-verify-") as directory:
        notice = ''
        check_primary = not backup and failover.active(candidate) == 'XCstream'
        def validate(path):
            nonlocal notice, check_primary
            if backup:
                _, issues = failover.read_backup(path, load_m3u)
                notice = failover.issue_summary(issues)
                return
            lineup = load_m3u(str(path))
            if not _has_address(lineup):
                # Explain already-rejected File/URL content using the existing
                # Setup check; never fetch again or change parser acceptance.
                from xcstream.input_sources import live_source
                from xcstream.setup import validate_input_file
                if live_source(candidate) != 'xtream':
                    validate_input_file(str(path), 'm3u_path')
                raise ValueError("The selected source contains no usable Live TV channels.")
            if check_primary:
                # The original lineup, not the failover index, determines verification.
                _, issues = failover._primary_index(lineup)
                notice = failover.issue_summary(issues)
                check_primary = False
        diagnostics = {}
        try:
            path = resolve_input(candidate, "m3u", directory, validate, verification=True, diagnostics=diagnostics)
        except (ValueError, OSError, TypeError, KeyError):
            check_input_cancelled()
            if backup or not diagnostics.get('authenticated'): raise
            return CatalogCheck(diagnostics.get('catalog_bytes', 0), diagnostics['catalog_error'])
        if diagnostics.get('authenticated'):
            # resolve_input already validated the generated playlist before publishing it.
            size = diagnostics['catalog_bytes']
            advisory = catalog_advisory(diagnostics['catalog_counts'])
        else:
            if path is None or not path.is_file():
                raise ValueError("The selected Live TV input is unavailable.")
            # resolve_input validates downloads before publication but returns local files directly.
            if not is_url(candidate.m3u_path):
                validate(path)
            size = path.stat().st_size
            advisory = ''
        if backup and notice:
            advisory = '; '.join(filter(None, (advisory, notice)))
        if notice and not backup:
            return CatalogCheck(size, advisory, primary_notice=notice)
        return CatalogCheck(size, advisory) if advisory else size


def _verify_setup_guide(candidate: Config) -> int:
    """Disposable availability check; reuse the actual XMLTV publication validator."""
    with tempfile.TemporaryDirectory(prefix="xcstream-guide-verify-") as directory:
        try:
            validated = False
            def validate(path):
                nonlocal validated
                if path.stat().st_size == 0: raise GuideVerificationError('empty')
                EPGEngine._canonical_guide(path)
                validated = True
            path = resolve_input(candidate, "xml", directory, validate, verification=True)
            if path is None or not path.is_file(): raise GuideVerificationError('transport')
            if not validated:  # Local files bypass the download validation callback.
                validate(path)
            return path.stat().st_size
        except GuideVerificationError:
            raise
        except InputDownloadError as exc:
            kind = 'auth' if exc.status in (401, 403) else exc.kind
            raise GuideVerificationError(kind, exc.status) from None
        except TimeoutError:
            raise GuideVerificationError('timeout') from None
        except OSError:
            raise GuideVerificationError('transport') from None
        except (ValueError, ET.ParseError) as exc:
            kind = 'empty' if str(exc) == 'XMLTV snapshot has no usable programmes' else 'data'
            raise GuideVerificationError(kind) from None


def _validate_setup_config(candidate: Config) -> None:
    # Validate the effective media pair, but keep launch-only overrides out of
    # the candidate that will be saved. All other service validation is reused.
    if candidate.ffmpeg_path or candidate.ffprobe_path:
        discover_compatible_pair(_SCRIPT_DIR, (candidate.ffmpeg_path, candidate.ffprobe_path), _fixed_slate_overlays())
    pair = _qualify_setup_media_tools(candidate)
    checked = replace(candidate, ffmpeg_path=pair[0], ffprobe_path=pair[1])
    # Setup explicitly verifies sources; saving an unverified input is permitted.
    _validate_service_config(checked, check_input_files=False)


def _urls_of_first(config: Config, path: Path) -> list[tuple[str, str]]:
    """The usual ones, and how to sign in to each provider when there are several."""
    urls = _media_server_urls(config)
    if not (has_lineup(config) and config.standard_m3u_enabled): return urls
    specs = providers.with_users(path, config.providers)
    people = [(config.provider_name or "Provider 1", frontdoor.first_user(config, specs), _player_word(path, config))]
    people += [(p["name"], name, _player_word(providers.settings(path, p["folder"]))) for p, name in zip(specs, frontdoor.user_names(specs))]
    return urls + frontdoor.logins(urls[-1][1].removesuffix("/dashboard"), people)

def _player_word(path: Path, config: Optional[Config] = None) -> str:
    """The password of a provider for players, "" when any works. A settings file without one gets it here."""
    if config is not None and login.word_in(config): return config.player_password
    word = login.keep(path, path.parent) if path.is_file() else ""
    return "" if word == login.ANY else word

def _urls_of_other(main_path: Path, folder: str, config: Config) -> list[tuple[str, str]]:
    main = Config.load(str(main_path), strict=True)
    specs = [dict(p, user=config.player_user) if p["folder"] == folder else p for p in providers.with_users(main_path, main.providers)]
    name = next((n for p, n in zip(specs, frontdoor.user_names(specs)) if p["folder"] == folder), folder)
    urls = frontdoor.links(_media_server_urls(main)[-1][1].removesuffix("/dashboard"), name, _player_word(providers.settings(main_path, folder), config),
                           lists=has_lineup(config) and config.standard_m3u_enabled, guide=has_guide(config))
    shared = dict(urls)
    return urls + ([(f"{label}, own port" if label in shared else label, url) for label, url in _media_server_urls(config)] if config.own_ports else [])

def _setup_validator(main_path: Path, folder: str = ""):
    """The usual checks, and that no two providers have the same port. `folder`: of the one in Setup, not the first."""
    def validate(candidate: Config) -> None:
        _validate_setup_config(candidate)
        if folder and not candidate.own_ports:
            if candidate.hdhomerun_enabled or candidate.direct_enabled: raise ValueError(frontdoor.NEEDS_PORTS)
            return
        try:
            main = Config.load(str(main_path), strict=True, environment=False) if folder else candidate
        except ValueError:
            return
        used = providers.used_ports(main_path, [p for p in main.providers if p["folder"] != folder and frontdoor.own_in(providers.settings(main_path, p["folder"]))],
                                    providers.ports_of_first(main) if folder else ())
        for port in (candidate.proxy_port, candidate.dashboard_port):
            if port in used:
                raise ValueError(f"Port {port} is used by another provider. Choose another one in Network.")
    return validate

_UNREAD = "{} cannot be read. Saving here replaces it. {} leaves it as it is."

def _setup_other_provider(main_path: Path, name: str, folder: str, kwargs: dict, added: bool = False) -> dict:
    """The same Setup for one of the other providers, which begins with its page. It starts from what is not about the
    provider. Returns what the list of providers says and shows then. One that was just `added` and is not saved is dropped."""
    main = Config.load(str(main_path), strict=True, environment=False)
    path = providers.settings(main_path, folder)
    providers.make_home(main_path, folder)
    exists = _config_file_is_valid(path)
    if exists:
        try:
            current = Config.load(str(path), strict=True, environment=False)
        except ValueError:   # a value that cannot be. Setup starts anew, and keeps the file as .bak when it saves
            exists = False
    if not exists:
        current = providers.new_settings(main, main_path, folder)
    current.own_ports = frontdoor.own_in(path)
    done: dict = {}
    try:
        terminal_setup(current, path, _setup_validator(main_path, folder), provider=name, outcome=done,
                       entry=dict(main=main, main_path=main_path, folder=folder, added=added),
                       **{**kwargs, "first_run": False, "endpoint_urls": lambda c: _urls_of_other(main_path, folder, c),
                          "unread": _UNREAD.format(path.name, "Q") if path.is_file() and not exists else ""})
    finally:
        if added and not path.is_file():
            main = Config.load(str(main_path), strict=True, environment=False)
            replace(main, providers=[p for p in main.providers if p["folder"] != folder]).write_to(main_path, preserve_unknown=True)
            for empty in (path.parent / "buffer", path.parent, path.parent.parent):   # so that its name is free again
                try: empty.rmdir()
                except OSError: break
    if added and not path.is_file(): return dict(message=f"{name} was not added.")
    if not done.get("removed"): return dict(message="", saved=done.get("saved"))
    main = Config.load(str(main_path), strict=True, environment=False)
    return dict(message=f"{name} is removed when you save. Its settings stay in providers/{folder}.",
                candidate=replace(main, providers=[p for p in main.providers if p["folder"] != folder]))

def _use_coaxial(current: Config, path: Path) -> Config:
    """Coaxial can have another port, login, name or number of lines since the last start, so it is asked before
    these are used. The settings file gets what it said, and keeps the tuners and user agent that were chosen here."""
    global _COAXIAL_SAID, _COAXIAL_GONE
    if not coaxial.used(current): return current
    child = os.environ.get(providers.CHILD)
    found = providers.all_settings(os.environ.get(providers.FIRST, path) if child else path)
    answer, own, changes, _COAXIAL_SAID = coaxial.at_start(current, providers.coaxial_names(found, path.parent.name if child else ""),
                                                              os.environ.get("XC_COAXIAL_PASSWORD", ""), first=not child)
    _COAXIAL_GONE = answer is not None and own is None
    if answer and not child:
        names, new = providers.follow_coaxial(current, path, answer, own)
        changes.update(names)
        if new: _COAXIAL_SAID.append(("NOTE", f"Coaxial also has {', '.join(new)}. To add what is missing here, open Setup, Source, Coaxial."))
    if changes and path.exists():
        try:
            saved = Config.load(str(path), strict=True, environment=False)
            if coaxial.used(saved) and coaxial.address(saved.coaxial) == coaxial.address(current.coaxial):  # else it is from XC_COAXIAL only
                replace(saved, **changes).write_to(path, preserve_unknown=True)
        except (OSError, ValueError):
            _COAXIAL_SAID.append(("WARN", "What Coaxial said could not be saved. It is used all the same."))
    current = replace(current, **changes)
    return replace(current, available_tuners=coaxial.tuners(current), upstream_user_agent="")

def _load_launch_config(args, *, interactive: Optional[bool] = None, input_fn=None) -> tuple[Config, bool]:
    """One JSON/ENV/CLI launch boundary; setup never owns runtime resources."""
    path = _select_config_path(args.config)
    headless = args.headless or os.environ.get("XC_HEADLESS", "").lower() in ("1", "true", "yes", "on")
    is_terminal = sys.stdin.isatty() and sys.stdout.isatty() if interactive is None else interactive
    again = getattr(args, "initial_setup", False)
    if (args.setup or again) and (headless or not is_terminal):
        raise ValueError(f"--{'setup' if args.setup else 'initial-setup'} requires an interactive terminal and cannot be used with --headless")
    exists = _config_file_is_valid(path)
    bootstrap = headless and not args.config and not path.exists() and any(
        name in os.environ for name in ("XC_M3U_PATH", "XC_XTREAM_SERVER", "XC_DIRECT_ENABLED", "XC_KMS_DIRECT_ENABLED"))
    bootstrap = bootstrap or not args.setup and not again and not path.exists() and "XC_COAXIAL" in os.environ  # Setup has nothing to ask then
    if not exists and not args.setup and (headless or not is_terminal) and not bootstrap:
        raise ValueError("Missing or invalid XCstream.json; use --setup in a terminal or supply --config")
    current, unread = None, ""
    invalid = not exists and not bootstrap
    if exists and not args.setup and not again:
        try:
            current = _use_coaxial(Config.load(str(path), strict=True), path)
            _validate_service_config(current)
        except ValueError as exc:
            if headless or not is_terminal:
                raise
            invalid = True
            reason = setup_validation_message(redact_sensitive_text(str(exc))).rstrip(".")
            unread = f"{path.name} cannot be used: {reason}. Correct it here. Ctrl+C leaves it as it is."
    if args.setup or again or (invalid and is_terminal and not headless):
        try:
            if not exists and providers.listed(path): raise ValueError("XCstream.json cannot be read")
            if not exists and path.is_file(): raise ValueError("it is no JSON with settings")
            current = Config.load(str(path), strict=True, environment=False) if exists else Config()
        except ValueError as exc:
            if providers.listed(path): raise ValueError(f"{str(exc).rstrip('.')}. It has several providers, and XCstream did not start, so that none is lost. "
                                                            f"Put the last good copy in its place ({path.name}.bak in the same folder), or correct it by hand: {path}") from None
            current, unread = Config(), _UNREAD.format(path.name, "Q" if args.setup else "Ctrl+C")
        kwargs = {"palette": {"title": B + cC, "banner": DIM, "heading": cC, "success": cG,
                              "notice": DIM, "value": W, "warning": cY, "reset": RST}, "restart_notice": args.setup or again and exists,
                  "first_run": not args.setup, "qualify_tools": _qualify_setup_media_tools,
                  "qualify_tool": _qualify_setup_tool,
                  "qualify_pair": lambda f, p: discover_compatible_pair(_SCRIPT_DIR, (f, p), _fixed_slate_overlays()),
                  "media_origin": lambda c: bool(_PROCESS_MEDIA_TOOLS or 'XC_FFMPEG_PATH' in os.environ or 'XC_FFPROBE_PATH' in os.environ or c.ffmpeg_path or c.ffprobe_path),
                  "endpoint_host": get_public_host,
                  "endpoint_urls": lambda c: _urls_of_first(Config.load(str(path), strict=True), path),
                  "version": VERSION, "verify_source": _verify_setup_source,
                  "verify_guide": _verify_setup_guide}
        if input_fn is not None: kwargs["input_fn"] = input_fn
        if again and exists:   # as from the menu of Setup
            terminal_setup(Config(), path, _setup_validator(path), **kwargs, fresh=current)
            return Config.load(str(path), strict=True, environment=False), True
        before, at = current, None
        while True:
            others = {} if args.setup and not os.environ.get(providers.CHILD) else None
            try:
                candidate = terminal_setup(current, path, _setup_validator(path), others=others, at=at, unread=unread, **kwargs)
            except KeyboardInterrupt as exc:
                exc.saved = at and at.get("saved")
                raise
            if not others: break
            if others.get("again"):   # nothing is written until it is saved, so leaving it changes nothing
                done = {}
                terminal_setup(Config(), path, _setup_validator(path), **{**kwargs, "first_run": True}, fresh=current, outcome=done)
                current = Config.load(str(path), strict=True, environment=False)
                if done.get("saved"): return current, True
                at = None
                continue
            unread, was = "", at and at.get("saved")
            try:
                at = _setup_other_provider(path, others["name"], others["folder"], kwargs, others.get("added", False))
            except KeyboardInterrupt as exc:
                exc.saved = was or Config.load(str(path), strict=True, environment=False) != before
                raise
            current = Config.load(str(path), strict=True, environment=False)
            at["saved"] = was or at.get("saved") or current != before
        if candidate is None: return current, True
        if args.setup:
            return candidate, True
        current = _use_coaxial(Config.load(str(path), strict=True), path)
        _validate_service_config(current)
        return current, False
    candidate = current if current is not None and not invalid else _use_coaxial(Config.load(str(path), strict=True), path)
    _validate_service_config(candidate)
    return candidate, False


if __name__ == "__main__":
    # A stable launch path selects the confirmed whole application bundle,
    # including its current Setup/configuration code, before parsing options.
    if getattr(sys, 'frozen', False):
        from xcstream.update_bootstrap import selected_executable, launch_installed
        try:
            _selected_application = selected_executable(sys.executable)
            if _selected_application is not None:
                raise SystemExit(launch_installed(_selected_application, sys.argv[1:]))
        except (OSError, ValueError):
            print('[WARN] Installed update unavailable; using this version.', file=sys.stderr)
    parser = argparse.ArgumentParser(
        prog="XCstream",
        description=f"XCstream v{VERSION} | Author: PowerCC",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Common environment overrides:\n"
            "  XC_M3U_PATH, XC_XML_PATH, XC_DIRECT_ENABLED, XC_AVAILABLE_TUNERS\n"
            "\n"
            "Use --setup to manage supported settings. "
            "Validator observes; the XCstream engine owns recovery."
        ),
    )
    parser.add_argument("--config",          metavar="FILE", help="Path to XCstream.json config file")
    parser.add_argument("--generate-config", metavar="FILE", help="Write a starter XCstream.json to FILE and exit")
    parser.add_argument("--ffmpeg-path", metavar="FILE", help="FFmpeg executable override (requires --ffprobe-path)")
    parser.add_argument("--ffprobe-path", metavar="FILE", help="ffprobe executable override (requires --ffmpeg-path)")
    parser.add_argument("--setup", action="store_true", help="Edit XCstream.json in terminal setup and exit")
    parser.add_argument("--initial-setup", action="store_true", help="Do Initial Setup again and exit. The present settings stay until it is saved")
    parser.add_argument("--update-self-check", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Service mode: require valid config or explicit ENV bootstrap; never prompt",
    )
    args = parser.parse_args()
    for _name in [n for n, v in os.environ.items() if n.startswith("XC_") and not v.strip()]:
        del os.environ[_name]  # empty is not set: Docker Compose passes them on like that
    if args.update_self_check:
        # Release qualification only: imports/trust/TLS bundle, no networking,
        # configuration access, instance ownership or streaming resources.
        import certifi
        from tuf.api.metadata import Metadata
        from xcstream.update_root import ROOT_BYTES, ROOT_SHA256
        _root_metadata = Metadata.from_bytes(ROOT_BYTES)
        _root_metadata.signed.verify_delegate('root', _root_metadata.signed_bytes, _root_metadata.signatures)
        assert hashlib.sha256(ROOT_BYTES).hexdigest() == ROOT_SHA256
        assert Path(certifi.where()).is_file()
        if os.environ.get('XCSTREAM_UPDATE_CHILD'):
            from xcstream.update_handoff import startup_barrier
            startup_barrier(sys.executable)
        print('Update trust and TLS bundle verified')
        raise SystemExit(0)
    try:
        _PROCESS_MEDIA_TOOLS = _resolve_process_media_tools(args.ffmpeg_path, args.ffprobe_path)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))

    if args.generate_config:
        generated_path = Path(args.generate_config).expanduser().resolve(strict=False)
        Config().write_to(generated_path)
        print(f"Config written to {generated_path}")
        sys.exit(0)

    _terminal_protection = TerminalProtection()
    _terminal_protection.enable()
    atexit.register(_terminal_protection.restore)
    _ACTIVE_CONFIG_PATH = _select_config_path(args.config)
    _setup_interrupting = False
    def _cancel_setup_once(_signum, _frame):
        # A frozen bootloader can forward the terminal's SIGINT as well as
        # delivering it directly. Latch before raising so a second delivery
        # cannot interrupt cancellation itself. No runtime resources exist yet.
        global _setup_interrupting
        if _setup_interrupting:
            return
        _setup_interrupting = True
        raise KeyboardInterrupt
    _setup_previous_sigint = signal.signal(signal.SIGINT, _cancel_setup_once)
    try:
        CFG, _setup_only = _load_launch_config(args,
            interactive=False if os.environ.get('XCSTREAM_UPDATE_CHILD') else None)
    except KeyboardInterrupt as exc:
        _setup_interrupting = True
        print("\n" + setup_text("Setup closed." + ("" if getattr(exc, "saved", False) else " Nothing was saved."), W, reset=RST), flush=True)
        raise SystemExit(130) from None
    except (ValueError, OSError, EOFError) as exc:
        print(f"[FAIL] Configuration: {redact_sensitive_text(str(exc))}", file=sys.stderr)
        raise SystemExit(2)
    signal.signal(signal.SIGINT, _setup_previous_sigint)
    if _setup_only:
        raise SystemExit(0)
    if _COAXIAL_GONE:  # nothing is asked for at its port, which can be another provider's by now
        CFG = replace(CFG, live_source="none", xtream_epg_enabled=False, epg_source="none" if CFG.epg_source == "xtream" else CFG.epg_source)

    if not CFG.player_password:
        CFG = replace(CFG, player_password=login.keep(_ACTIVE_CONFIG_PATH, APP_DATA_DIR))
    if CFG.player_user and CFG.providers:   # not one that leads to another provider
        CFG = replace(CFG, player_user=frontdoor.first_user(CFG, providers.with_users(_ACTIVE_CONFIG_PATH, CFG.providers)))

    if not _acquire_instance_lock():
        print("[FAIL] Another XCstream instance owns this user/session, or the instance lock is unavailable.", file=sys.stderr)
        raise SystemExit(2)

    if getattr(sys, 'frozen', False):
        from xcstream.update_bootstrap import selected_executable, launch_installed
        try:
            _selected_application = selected_executable(sys.executable, recover=True)
            if _selected_application is not None:
                _release_instance_lock()
                _terminal_protection.restore()
                raise SystemExit(launch_installed(_selected_application, sys.argv[1:]))
        except (OSError, ValueError):
            print('[WARN] Installed update unavailable; using this version.', file=sys.stderr)
            if _INSTANCE_LOCK_HANDLE is None and not _acquire_instance_lock():
                raise SystemExit(2)

    # Informational discovery only; never runs in Setup or during module import.
    # Reuse the existing shutdown fence without adding signal/recovery behavior.
    from xcstream.update_catalog import native_target
    from xcstream.update_service import UpdateService
    _UPDATE_SERVICE = UpdateService(VERSION, None if os.environ.get(providers.CHILD) else native_target(_platform_mod.system(), _platform_mod.machine()),
                                    application_data_dir() / 'updates' / 'metadata',
                                    stop=APP.shutdown_event)

    from xcstream.update_startup import interactive_update_allowed, startup_choice, install_selected
    def _choose_update(_release):
        from xcstream.update_tui import UpdateApplication
        _ui = UpdateApplication(VERSION, _release, platform=_platform_mod.system().lower())
        try:
            return _ui.app.run()
        finally:
            _ui.worker.shutdown(wait=True, cancel_futures=True)
    if os.environ.get('XCSTREAM_UPDATE_CHILD'):
        _update_decision, _selected_release = 'current', None
    else:
        _update_decision, _selected_release = startup_choice(_UPDATE_SERVICE,
            allowed=interactive_update_allowed(args=sys.argv[1:]), choose=_choose_update)
    if _update_decision == 'quit':
        _UPDATE_SERVICE.close()
        _release_instance_lock()
        raise SystemExit(0)
    if _update_decision == 'update':
        from xcstream.update_install import Installation
        from xcstream.update_handoff import ChildHandoff
        _update_installation = Installation(_INSTALL_DIR)
        def _handoff_release():
            _terminal_protection.restore()
            _release_instance_lock()
        def _handoff_reacquire():
            _owned = _acquire_instance_lock()
            if _owned:
                _terminal_protection.enable()
            return _owned
        try:
            _handoff = install_selected(_UPDATE_SERVICE, _selected_release, _update_installation,
                instance_owned=_INSTANCE_LOCK_HANDLE is not None, cancel=APP.shutdown_event,
                launch_and_check=lambda executable, token: ChildHandoff(
                    [str(executable), *sys.argv[1:]], _update_installation.root, token,
                    _handoff_release, _handoff_reacquire))
        except KeyboardInterrupt:
            _release_instance_lock()
            raise SystemExit(130) from None
        except Exception:
            print('[WARN] Update could not be completed; the previous application is preserved.', file=sys.stderr)
            if _INSTANCE_LOCK_HANDLE is None:
                print('[FAIL] Update cleanup or instance ownership is unresolved; startup stopped.', file=sys.stderr)
                raise SystemExit(2)
        else:
            _UPDATE_SERVICE.close()
            raise SystemExit(_handoff.wait())

    # Register cleanup before any listener, RAM disk, or media allocation.
    atexit.register(ironclad_exit)
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, _deferred_signal_handler)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _deferred_signal_handler)
    if os.environ.get(providers.CHILD):
        def _end_now() -> None:   # also in the middle of a slow start
            if Platform.IS_WIN:
                APP.request_shutdown()
                _thread.interrupt_main(signal.SIGTERM)
            else:
                while True:   # to the main thread itself, which waits for hours
                    signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)
                    time.sleep(1)
        providers.end_with_parent(_end_now)

    _VALIDATOR_PROBE_SEMAPHORE = threading.BoundedSemaphore(
        max(1, min(CFG.available_tuners, CFG.validator_max_concurrent_probes))
    )
    
    BUFFER_DIR      = Path(CFG.runtime_buffer_dir)
    LOG_FILE        = Path(CFG.runtime_log_file)
    PROXY_SEMAPHORE = threading.BoundedSemaphore(CFG.available_tuners + 2)
    queue_log_banner()

    # Validate XCstream's installation-owned media-tool pair.
    try:
        _explicit_tools = _PROCESS_MEDIA_TOOLS or ((CFG.ffmpeg_path, CFG.ffprobe_path)
                                                  if CFG.ffmpeg_path or CFG.ffprobe_path else None)
        _AUTOMATIC_MEDIA_TOOLS = discover_compatible_pair(
            _SCRIPT_DIR, _explicit_tools, _fixed_slate_overlays())
    except (ValueError, OSError) as exc:
        print(f"[FAIL] {redact_sensitive_text(str(exc))}", file=sys.stderr)
        raise SystemExit(3)
    _tool_errors, _tool_versions = _validate_media_tools(CFG)
    if _tool_errors:
        print("[FAIL] CRITICAL: " + " ".join(_tool_errors), file=sys.stderr)
        ironclad_exit()
        raise SystemExit(3)
    _ff_ver = _tool_versions["ffmpeg"]
    _ffprobe_ver = _tool_versions["ffprobe"]
    for _tool_name, _resolved in (
        ("FFmpeg", CFG.runtime_ffmpeg_path),
        ("ffprobe", CFG.runtime_ffprobe_path),
    ):
        log(f"{_tool_name} → {_resolved}", "NOTE", hud_silent=True)
    log("Media tools → Compatible pair verified", "NOTE", hud_silent=True)

    try:
        _startup_audio_formats = ("ts",)
        _startup_audio = {
            fmt: resolve_audio_output(fmt, validate_encoder=True)
            for fmt in _startup_audio_formats
        }
    except RuntimeError as exc:
        print(f"[FAIL] Audio media-tool validation: {redact_sensitive_text(str(exc))}", file=sys.stderr)
        raise SystemExit(3)

    _bind_error = _listener_binding_error(CFG.server_host, (CFG.proxy_port, CFG.dashboard_port))
    if _bind_error:
        print(f"[FAIL] Listener configuration: {_bind_error}", file=sys.stderr)
        raise SystemExit(2)

    # 2. Run the Janitor process to clean up orphans
    cleanup_zombie_ffmpeg()

    # Beta runtime policy is fixed: provider video is copied and the one
    # outage asset is prepared once at startup with bundled tools.
    RESOLVED_HW_ACCEL = HWAccel.NONE
    SLATE_HW_ACCEL = HWAccel.NONE
    TRANSCODE_PROFILE = TranscodeProfile(
        enabled=False, accel=HWAccel.NONE, vcodec="", bitrate="",
        preset="", scale_w=0, scale_h=0, enc_args=[],
    )
    if _LEGACY_TRANSCODE_SETTINGS_SEEN:
        log(
            "Legacy video transcoding settings ignored — Pass-through · Audio Stream Copy",
            "NOTE",
            hud_silent=True,
        )
    log("Video → Pass-through", "NOTE", hud_silent=True)
    log(_output_mode_log_message(CFG), "NOTE", hud_silent=True)
    _startup_audio_one = _startup_audio["ts"]
    _startup_audio_reason = (
        f" ({_startup_audio_one.reason})" if _startup_audio_one.reason else ""
    )
    log(
        f"Audio output → {_startup_audio_one.label}{_startup_audio_reason}",
        "NOTE",
        hud_silent=True,
    )

    threading.Thread(target=async_logger_worker, daemon=True, name="async_logger").start()

    try:
        _init_ramdisk()
    except ValueError as exc:
        print(f"[FAIL] Buffer storage: {redact_sensitive_text(str(exc))}", file=sys.stderr)
        raise SystemExit(3)
    BUFFER_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try: BUFFER_DIR.chmod(0o700)
    except OSError: pass
    _queue_stale_buffer_paths()
    log(
        f"Buffer backend → {'RAM' if is_buffer_on_ram() else 'Disk'} "
        f"({output_mode_description()} bounded ring at {BUFFER_DIR})",
        "NOTE",
        hud_silent=True,
    )
    try:
        APP_DATA_DIR = prepare_application_data(BUFFER_DIR, source_paths=tuple(p for p in (CFG.m3u_path, CFG.xmltv_path) if not is_url(p)))
    except (OSError, ValueError):
        print("[FAIL] Cannot initialize XCstream application data; startup stopped.", file=sys.stderr)
        raise SystemExit(3)
    SLATE_ASSET_PATH = _prepare_required_outage_slate(
        APP_DATA_DIR,
        volatile=False,
    )
    _FIXED_SLATE_SIGNATURES = {codec: (path, MatchedSlateCache._signature(path))
        for codec, path in (('h264', SLATE_ASSET_PATH), ('hevc', SLATE_HEVC_ASSET_PATH))}
    try:
        _cache_type = CustomSlateCache if CFG.custom_slate_video else MatchedSlateCache
        _builder_type = CustomVideoBuilder if CFG.custom_slate_video else SyntheticSlateBuilder
        MATCHED_SLATE_CACHE = _cache_type(APP_DATA_DIR, APP,
            _builder_type(CFG.runtime_ffmpeg_path, CFG.runtime_ffprobe_path, _fixed_slate_overlays()),
            failure=_report_slate_failure,
            created=_report_slate_created,
            **({'custom_video': CFG.custom_slate_video} if CFG.custom_slate_video else {}))
    except (OSError, ValueError):
        log('Match Slate cache unavailable — fixed Slate remains ready', 'WARN', hud_silent=True)
    log(
        "Default Slate READY → " + " / ".join(_DEFAULT_SLATE_DESCRIPTIONS[c] for c in ('h264', 'hevc')),
        "NOTE",
        hud_silent=True,
    )


    _state = EmulatorState(BUFFER_DIR, CFG.available_tuners)
    if failover.active(CFG) == 'Dispatcharr':
        _state.dispatcharr = DispatchRegistry(DispatchAPI(CFG.dispatcharr_url, CFG.dispatcharr_token))
    for _level, _msg in _pre_startup_log: _state.append_log(_msg, _level, queue_it=False)
    _pre_startup_log.clear()
    for _level, _msg in _COAXIAL_SAID: log(_msg, _level, hud_silent=_level == "NOTE")
    if coaxial.used(CFG):
        _COAXIAL_QUIET = coaxial.Quiet(
            lambda: any(t.status not in ("IDLE", "DEAD") for t in _state.tuners.values()), APP.shutdown_event)
    if APP.start_worker("buffer-cleanup", retired_buffer_reaper_loop) is None:
        raise RuntimeError("shutdown began before buffer cleanup could start")
    if CFG.providers and not os.environ.get(providers.CHILD):   # they do not wait for the first one's lineup
        _PROVIDERS = providers.Providers(_ACTIVE_CONFIG_PATH, CFG.providers, providers.command(), tools=_PROCESS_MEDIA_TOOLS or (),
                                         ports=(CFG.proxy_port, CFG.dashboard_port), log=lambda message, level: log(message, level))

    DAEMON_START_TIME = datetime.now()
    if has_lineup(CFG):
        UPSTREAM_LINEUP = _load_initial_lineup()
        if CFG.standard_m3u_enabled or CFG.hdhomerun_enabled:
            _engine_host = CFG.server_host if CFG.server_host not in ("", "0.0.0.0", "::") else "127.0.0.1"
            _PLAYERS = Players(
                CFG, APP_DATA_DIR, f"http://{f'[{_engine_host}]' if ':' in _engine_host else _engine_host}:{CFG.proxy_port}",
                take=_take_pass_through, give=_give_pass_through, rename=_rename_pass_through,
                free=_tuner_is_free, guide=lambda: _PUBLISHED_XMLTV, rewrite=generate_and_write_xcstream_m3u,
                log=lambda message: log(message, "WARN", hud_silent=True),
                wait=_COAXIAL_QUIET.waits if _COAXIAL_QUIET else lambda: False)
            UPSTREAM_LINEUP = _PLAYERS.refresh(_INITIAL_M3U_SNAPSHOT[1] if _INITIAL_M3U_SNAPSHOT else None, UPSTREAM_LINEUP)
            _PLAYERS.use()
        generate_and_write_xcstream_m3u()
        if failover.active(CFG) == 'XCstream':
            _state.native_pool = failover.NativePool(CFG)

    # Only an explicitly requested update uses this startup barrier. Complete
    # the existing installation/media/source initialization, and reserve both
    # listeners without serving clients, before confirming the new bundle.
    if getattr(sys, 'frozen', False) and os.environ.get('XCSTREAM_UPDATE_CHILD'):
        from xcstream.update_handoff import startup_barrier
        _prepared_update_servers = []
        try:
            _prepared_update_servers.append(_QuietServer((CFG.server_host, CFG.proxy_port), XCstreamProxyHandler))
            _prepared_update_servers.append(_QuietServer((CFG.server_host, CFG.dashboard_port), DashboardHandler))
            startup_barrier(sys.executable)
        except BaseException:
            for _prepared_server in _prepared_update_servers:
                _prepared_server.server_close()
            raise
        _PROXY_HTTPD, _WEB_HTTPD = _prepared_update_servers
        _UPDATE_SERVICE.start()

    _startup_workers = [
        ("epg", EPGEngine.refresh_cache_loop),
        ("watchdog", Engine.watchdog_loop),
        ("hud", terminal_hud_loop),
    ]
    for _worker_name, _worker_target in _startup_workers:
        if APP.start_worker(_worker_name, _worker_target) is None:
            raise RuntimeError(
                f"shutdown began before {_worker_name} could start"
            )

    _PROXY_HTTPD = _PROXY_HTTPD or _QuietServer((CFG.server_host, CFG.proxy_port), XCstreamProxyHandler)
    _front_door = frontdoor.FrontDoor(providers.with_users(_ACTIVE_CONFIG_PATH, CFG.providers), _PROVIDERS.all, (CFG.proxy_port, CFG.dashboard_port), get_public_host) if _PROVIDERS else None
    if _front_door: _front_door.open(_PROXY_HTTPD)
    elif os.environ.get(providers.CHILD): _PROXY_HTTPD.socket.listen(frontdoor.WAITING)   # all players come from there
    if APP.start_worker("proxy-http", _PROXY_HTTPD.serve_forever) is None:
        raise RuntimeError("shutdown began before the proxy listener could start")

    _WEB_HTTPD = _WEB_HTTPD or _QuietServer((CFG.server_host, CFG.dashboard_port), DashboardHandler)
    if _front_door: _front_door.open(_WEB_HTTPD)
    if APP.start_worker("dashboard-http", _WEB_HTTPD.serve_forever) is None:
        raise RuntimeError("shutdown began before the dashboard listener could start")

    # Players reach another provider through the first one, so its links would lead nowhere.
    _links_lead_here = not os.environ.get(providers.CHILD) or frontdoor.own_in(_ACTIVE_CONFIG_PATH)
    m3u_host = get_public_host()
    if _links_lead_here:
        log(f"Proxy     → http://{m3u_host}:{CFG.proxy_port}", "NOTE", hud_silent=True, xcstream_owned_endpoint=True)
        log(f"Dashboard → http://{m3u_host}:{CFG.dashboard_port}/dashboard", "NOTE", hud_silent=True, xcstream_owned_endpoint=True)
        if CFG.standard_m3u_enabled and has_lineup(CFG):
            log(f"M3U       → http://{m3u_host}:{CFG.dashboard_port}/playlist.m3u", "NOTE", hud_silent=True, xcstream_owned_endpoint=True)
        if has_guide(CFG):
            log(f"EPG XML   → http://{m3u_host}:{CFG.dashboard_port}/epg.xml", "NOTE", hud_silent=True, xcstream_owned_endpoint=True)
    while not APP.wait(3600.0):
        pass
    ironclad_exit(_PENDING_SIGNAL_EXIT or None)
