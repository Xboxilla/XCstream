"""Process-owned synthetic Slate cache; never a source-health authority.

Only normalized media contracts enter this module. No tuner, source URI,
programme or session identity belongs in an asset key. Unknown contracts fall
back to the independently qualified fixed Slate assets.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time

from xcstream.continuity import ContinuityProfile
from xcstream.processes import ManagedProcess


class SlateBuildError(RuntimeError):
    """Privacy-safe observed preparation failure, never raw tool output."""
    def __init__(self, cause, stage=None, *, cancelled=False):
        super().__init__(cause)
        self.cause, self.stage, self.cancelled = cause, stage, cancelled


@contextmanager
def preparation_stage(stage):
    try:
        yield
    except SlateBuildError as exc:
        if exc.stage is None: exc.stage = stage
        raise


@dataclass(frozen=True)
class SlateFailure:
    kind: str
    profile: 'SlateProfile'
    context: str
    stage: str
    cause: str
    outcome: str = 'FAILED'


@dataclass(frozen=True)
class SlateSelection:
    path: Path
    kind: str
    reason: str = ''


SLATE_KINDS = {'CUSTOM_MATCHED': 'Custom Match Slate', 'ORIGINAL_MATCHED': 'Default Match Slate',
               'FIXED_DEFAULT': 'Default Slate'}


@dataclass(frozen=True)
class SlateProfile:
    video_codec: str
    width: int
    height: int
    frame_rate: str
    pixel_format: str
    bit_depth: int
    audio_codec: str
    sample_rate: int
    channel_layout: str
    channels: int

    @classmethod
    def from_continuity(cls, profile: ContinuityProfile) -> SlateProfile | None:
        """No guessing: accept only contracts our bounded synthetic encoder supports."""
        rate = profile.frame_rate
        layout = profile.channel_layout.lower()
        layouts = {'mono': 1, 'stereo': 2, '5.1': 6, '5.1(side)': 6, '7.1': 8}
        pixel_depth = {'yuv420p': 8, 'yuv420p10le': 10}
        if (profile.video_codec not in ('h264', 'hevc')
                or not 16 <= profile.width <= 3840 or not 16 <= profile.height <= 2160
                or profile.width % 2 or profile.height % 2
                or rate is None or not 1 <= rate <= 60
                or rate.numerator > 1_000_000
                or pixel_depth.get(profile.pixel_format) != profile.bit_depth
                or profile.audio_codec not in ('aac', 'ac3', 'eac3')
                or profile.sample_rate not in (32000, 44100, 48000)
                or layouts.get(layout) != profile.channels):
            return None
        return cls(profile.video_codec, profile.width, profile.height, str(rate),
                   profile.pixel_format, profile.bit_depth, profile.audio_codec,
                   profile.sample_rate, layout, profile.channels)

    @property
    def key(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True,
                             separators=(',', ':')).encode('ascii')).hexdigest()

    @property
    def description(self) -> str:
        """Display the validated synthetic contract, without probing or source data."""
        codec = 'H.264' if self.video_codec == 'h264' else self.video_codec.upper()
        fps = f'{float(Fraction(self.frame_rate)):.2f}'.rstrip('0').rstrip('.')
        rate = f'{self.sample_rate / 1000:g}kHz'
        return (f'{codec} {self.width}x{self.height}p{fps} '
                f'{self.bit_depth}-bit ({self.pixel_format}) · '
                f'{self.audio_codec.upper()} {rate} {self.channel_layout} ({self.channels}ch)')

    def validate_probe(self, payload):
        streams = payload.get('streams', [])
        video = [s for s in streams if s.get('codec_type') == 'video']
        audio = [s for s in streams if s.get('codec_type') == 'audio']
        if len(video) != 1 or len(audio) != 1:
            raise ValueError('Match Slate requires one video and one audio stream')
        observed = SlateProfile.from_continuity(ContinuityProfile.from_probe(
            {'video': video[0], 'audio': audio[0]}))
        if observed != self:
            raise ValueError('Match Slate media contract did not validate')

    def command(self, ffmpeg: str, output: Path, overlays: list[str]) -> list[str]:
        fps = Fraction(self.frame_rate)
        gop = max(1, round(fps * 2))
        codec_args = (['-x264-params', 'repeat-headers=1:scenecut=0']
            if self.video_codec == 'h264' else ['-x265-params',
                'pools=1:frame-threads=1:repeat-headers=1:scenecut=0:open-gop=0', '-tag:v', 'hvc1'])
        # Match the fixed-cache container, with an integral cached-frame tick.
        # 60000/1001 needs 180 kHz rather than 90 kHz to avoid rounding the last
        # frame's duration. Public MPEG-TS timing remains entirely unchanged.
        return [str(ffmpeg), '-y', '-nostdin', '-v', 'error',
            '-filter_threads', '1', '-f', 'lavfi', '-i',
            f'color=c=black:s={self.width}x{self.height}:r={fps}:d=4',
            '-f', 'lavfi', '-i',
            f'anullsrc=channel_layout={self.channel_layout}:sample_rate={self.sample_rate}',
            '-vf', ','.join(overlays), '-map', '0:v:0', '-map', '1:a:0',
            '-c:v', 'libx264' if self.video_codec == 'h264' else 'libx265',
            '-threads', '2', '-preset', 'veryfast', '-tune', 'zerolatency',
            '-pix_fmt', self.pixel_format, '-r', str(fps), '-g', str(gop),
            '-keyint_min', str(gop), '-sc_threshold', '0', '-bf', '0', '-flags', '+cgop',
            *codec_args, '-c:a', self.audio_codec, '-ar', str(self.sample_rate),
            '-ac', str(self.channels), '-channel_layout', self.channel_layout,
            '-b:a', '384k' if self.channels > 2 else '128k', '-t', '4',
            '-video_track_timescale', str(math.lcm(90000, fps.numerator)), '-movflags', '+faststart',
            '-f', 'mp4', str(output)]


class SyntheticSlateBuilder:
    """One bounded owned subprocess at a time; shutdown interrupts every stage."""
    def __init__(self, ffmpeg, ffprobe, overlays):
        self.ffmpeg, self.ffprobe, self.overlays = ffmpeg, ffprobe, tuple(overlays)
        # Compatibility metadata only: never part of the media-profile key.
        self.presentation = hashlib.sha256(json.dumps(self.overlays).encode('utf-8')).hexdigest()

    def _run(self, command, stop, timeout, *, capture=False, output=None, low_priority=False):
        if stop.is_set(): raise SlateBuildError('cancelled', cancelled=True)
        spawn = ManagedProcess.spawn_group_kwargs()
        if low_priority and os.name == 'nt':
            spawn['creationflags'] = spawn.get('creationflags', 0) | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        try:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, **spawn)
        except OSError:
            raise SlateBuildError('media tool could not start') from None
        deadline = time.monotonic() + timeout
        try:
            while True:
                if stop.is_set():
                    raise SlateBuildError('cancelled', cancelled=True)
                if time.monotonic() >= deadline:
                    raise SlateBuildError(f'timed out ({timeout:g}s)')
                try:
                    data, _ = proc.communicate(timeout=.2)
                    break
                except subprocess.TimeoutExpired: pass
            if proc.returncode:
                raise SlateBuildError(f'media tool exited with code {proc.returncode}')
            return data
        finally:
            result = ManagedProcess.terminate_tree(proc, 1.0)
            if not result.exited:
                # Keep the worker/cache lease alive if retirement is uncertain.
                # Shutdown's bounded drain then retains storage, rather than
                # deleting a file an owned process may still be writing.
                proc.wait()
                raise SlateBuildError('process retirement not proven', 'worker lifecycle')

    def __call__(self, profile, output, stop):
        self._run(profile.command(self.ffmpeg, output, list(self.overlays)), stop, 120, output=output)
        self.validate(profile, output, stop)

    def validate(self, profile, output, stop):
        with preparation_stage('media probe/decode validation'):
            payload = self._run([self.ffprobe, '-v', 'error', '-show_streams', '-of', 'json',
                             '-threads', '2', str(output)], stop, 15, capture=True)
            try: decoded = json.loads(payload)
            except (ValueError, TypeError): raise SlateBuildError('invalid media probe output') from None
            try: profile.validate_probe(decoded)
            except (ValueError, KeyError, TypeError): raise SlateBuildError('codec/profile mismatch') from None
            # Actual decoding, not just container inspection, precedes publication.
            self._run([self.ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-threads', '2',
                   '-filter_threads', '1', '-i', str(output),
                   '-map', '0:v:0', '-map', '0:a:0', '-f', 'null', '-'], stop, 30)


class MatchedSlateCache:
    """Persistent disk cache with serialized preparation and exclusive ownership.

The lock is held for the full lifetime, including shutdown/drain. A competing
process cannot purge assets in use. Only exact cache-owned filenames are ever
removed; unrelated storage and the generic Slate are outside this namespace.
"""
    _ASSET = re.compile(r'^[a-f0-9]{64}(?:\.partial)?\.mp4$')

    def __init__(self, buffer_dir, app, builder, report=lambda: None, *, created=lambda profile, context, elapsed: None,
                 failure=None, pending=None):
        self.root = Path(buffer_dir) / '.xcstream-matched-slate-v1'
        self.app, self.builder, self.report = app, builder, report
        self.created = created
        self.failure = failure
        self.pending = pending
        self._reported = {}
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._pending = deque()
        self._claims = set()
        self._assets = {}
        self._stored = {}
        self._bytes = 0
        self._worker = None
        self._closed = False
        if self.root.is_symlink(): raise ValueError('Unsafe matched Slate cache directory')
        self.root.mkdir(mode=0o700, parents=False, exist_ok=True)
        lock_path = self.root / 'owner.lock'
        if lock_path.is_symlink(): raise ValueError('Unsafe matched Slate cache ownership')
        self._lease = lock_path.open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                self._lease.seek(0, os.SEEK_END)
                if self._lease.tell() == 0:
                    self._lease.write(b'0'); self._lease.flush()
                self._lease.seek(0)
                msvcrt.locking(self._lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._inventory()
        except BaseException:
            self._lease.close()
            raise

    def _remove_entry(self, key):
        for suffix in ('.mp4', '.json'):
            path = self.root / (key + suffix)
            if not path.is_dir(): path.unlink(missing_ok=True)

    def _inventory(self):
        """Inventory retained metadata; defer media validation to the single worker."""
        for entry in self.root.iterdir():
            if re.fullmatch(r'[a-f0-9]{64}\.partial\.(mp4|json)', entry.name) and not entry.is_dir():
                try: entry.unlink(missing_ok=True)
                except OSError as exc:
                    self._report_failure(None, 'XCstream', 'partial cleanup', exc)
        keys = sorted({p.name[:64] for p in self.root.iterdir()
                       if re.fullmatch(r'[a-f0-9]{64}\.(mp4|json)', p.name)})
        for key in keys:
            asset, metadata = self.root/(key+'.mp4'), self.root/(key+'.json')
            try:
                metadata_info = metadata.stat(follow_symlinks=False)
                asset_info = asset.stat(follow_symlinks=False)
                if (not stat.S_ISREG(asset_info.st_mode) or not stat.S_ISREG(metadata_info.st_mode)
                        or metadata_info.st_size > 4096):
                    raise ValueError('Unsafe cache entry')
                record = json.loads(metadata.read_text(encoding='utf-8'))
                restore = getattr(self.builder, 'restore_profile', lambda fields: SlateProfile(**fields))
                profile = restore(record['profile'])
                if (record['schema'] != 1 or profile.key != key
                        or record.get('presentation', '') != getattr(self.builder, 'presentation', '')):
                    raise ValueError('Incompatible cache metadata')
                size = asset_info.st_size
                if size <= 0:
                    raise ValueError('Invalid cache asset')
                self._stored[key] = (profile, asset, size)
                self._bytes += size
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                try: self._remove_entry(key)
                except OSError as exc:
                    self._report_failure(None, 'XCstream', 'cache inventory cleanup', exc)
            except OSError as exc:
                # A storage access failure is not evidence that retained media is corrupt.
                self._report_failure(None, 'XCstream', 'cache inventory', exc)

    def lookup(self, profile):
        if profile is None: return None
        with self._lock:
            if self.stop.is_set() or self.app.shutdown_event.is_set(): return None
            asset = self._assets.get(profile.key)
            if asset is None: return None
            path, validated_signature = asset
            if validated_signature is not None and self._signature(path) == validated_signature:
                return path
            # Changed/missing bytes are no longer qualified. Fall back now;
            # a subsequent normal request may revalidate on the cache worker.
            self._assets.pop(profile.key, None)
            return None

    def select(self, profile):
        path = self.lookup(profile)
        return SlateSelection(path, 'ORIGINAL_MATCHED') if path is not None else None

    def _report_failure(self, profile, context, stage, exc, *, kind=None, outcome='FAILED'):
        if self.stop.is_set() or self.app.shutdown_event.is_set(): return
        if isinstance(exc, SlateBuildError) and exc.cancelled: return
        cause = exc.cause if isinstance(exc, SlateBuildError) else (
            ('filesystem error: ' + os.strerror(exc.errno) if exc.errno else 'storage/publication failed')
            if isinstance(exc, OSError)
            else 'cause unavailable')
        record = SlateFailure(kind or ('CUSTOM_MATCHED' if hasattr(profile, 'source_version') else 'ORIGINAL_MATCHED'),
            profile.base() if hasattr(profile, 'base') else profile, context,
            ('cache revalidation' if stage == 'cache revalidation' else
                (exc.stage if isinstance(exc, SlateBuildError) else None) or stage), cause, outcome)
        if not self._diagnostic_once((record.kind, getattr(profile, 'key', None), record.stage, cause, outcome)):
            return
        try:
            if self.failure is not None: self.failure(record)
            else: self.report()
        except Exception: pass

    def _diagnostic_once(self, key):
        with self._lock:
            if key in self._reported: return False
            self._reported[key] = None
            if len(self._reported) > 256: self._reported.pop(next(iter(self._reported)))
            return True

    def unsupported(self, profile, *, context='XCstream'):
        """Report rejected media contracts without guessing or exposing source data."""
        if profile.video_codec not in ('h264', 'hevc'): reason = 'unsupported or missing video codec'
        elif not (16 <= profile.width <= 3840 and 16 <= profile.height <= 2160) or profile.width % 2 or profile.height % 2:
            reason = 'unsupported or missing video dimensions'
        elif profile.frame_rate is None or not 1 <= profile.frame_rate <= 60 or profile.frame_rate.numerator > 1_000_000:
            reason = 'unsupported or missing frame rate'
        elif {'yuv420p': 8, 'yuv420p10le': 10}.get(profile.pixel_format) != profile.bit_depth:
            reason = 'unsupported or incomplete pixel format/bit depth'
        elif profile.audio_codec not in ('aac', 'ac3', 'eac3'): reason = 'unsupported or missing audio codec'
        elif profile.sample_rate not in (32000, 44100, 48000): reason = 'unsupported or missing audio sample rate'
        else: reason = 'unsupported or incomplete audio channel layout'
        for kind in ('ORIGINAL_MATCHED', 'CUSTOM_MATCHED') if getattr(self, 'custom_video', '') else ('ORIGINAL_MATCHED',):
            self._report_failure(None, context, 'media profile', SlateBuildError(reason),
                                 kind=kind, outcome='UNAVAILABLE')

    @staticmethod
    def _signature(path):
        try:
            info = path.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        except OSError:
            pass
        return None

    def request(self, profile, *, context='XCstream'):
        if profile is None: return
        worker_error = None
        with self._lock:
            if (self.stop.is_set() or self.app.shutdown_event.is_set()
                    or profile.key in self._assets or profile.key in self._claims):
                return
            self._claims.add(profile.key)
        if self.pending is not None and self._diagnostic_once((profile.key, 'pending')):
            try: self.pending(profile, context)
            except Exception: pass
        with self._lock:
            if self.stop.is_set() or self.app.shutdown_event.is_set(): return
            # Publish the job only after its pending diagnostic. One existing
            # worker, FIFO within each priority; an active encode is not preempted.
            position = next((i for i, (p, _) in enumerate(self._pending)
                             if hasattr(p, 'source_version')), len(self._pending))
            if hasattr(profile, 'source_version'): self._pending.append((profile, context))
            else: self._pending.insert(position, (profile, context))
            if self._worker is None:
                try:
                    self._worker = self.app.start_worker('matched-slate', self._drain)
                except Exception as exc:
                    self._claims.clear(); self._pending.clear()
                    worker_error = exc
                if self._worker is None:
                    self._claims.clear(); self._pending.clear()
                    if worker_error is None and not self.app.shutdown_event.is_set():
                        worker_error = SlateBuildError('preparation worker unavailable', 'worker lifecycle')
        if worker_error is not None:
            self._report_failure(profile, context, 'worker lifecycle', worker_error)
            raise worker_error

    def _drain(self):
        while True:
            with self._lock:
                if not self._pending or self.stop.is_set() or self.app.shutdown_event.is_set():
                    self._worker = None
                    return
                profile, context = self._pending.popleft()
                stored = self._stored.get(profile.key)
            temporary = self.root / (profile.key + '.partial.mp4')
            metadata_tmp = self.root / (profile.key + '.partial.json')
            target = self.root / (profile.key + '.mp4')
            failed = None
            revalidation_failure = None
            stage = 'cache revalidation' if stored is not None else 'cache publication/storage'
            published = False
            try:
                if stored is not None:
                    try:
                        # Reuse is never inferred from the filename or metadata.
                        # The existing probe + full decode contract runs privately.
                        signature = self._signature(stored[1])
                        self.builder.validate(profile, stored[1], self.stop)
                        if signature is None or signature != self._signature(stored[1]):
                            raise SlateBuildError('cached asset changed', 'cache revalidation')
                        with self._lock:
                            if not self.stop.is_set() and not self.app.shutdown_event.is_set():
                                self._assets[profile.key] = (stored[1], signature)
                        continue
                    except Exception as exc:
                        if self.stop.is_set() or self.app.shutdown_event.is_set():
                            continue  # Interrupted validation is not evidence of corruption.
                        if isinstance(exc, OSError): raise
                        revalidation_failure = exc
                        with self._lock:
                            self._stored.pop(profile.key, None)
                            self._bytes -= stored[2]
                        self._remove_entry(profile.key)
                # Do not follow a stale or externally introduced symlink.
                stage = 'cache publication/storage'
                fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                stage = 'media generation'
                started = time.monotonic()
                self.builder(profile, temporary, self.stop)
                elapsed = time.monotonic() - started
                stage = 'asset validation'
                size = temporary.stat().st_size
                if temporary.is_symlink() or not temporary.is_file() or size <= 0:
                    raise SlateBuildError('invalid asset', stage)
                stage = 'cache publication/storage'
                with metadata_tmp.open('x', encoding='utf-8') as handle:
                    json.dump({'schema':1, 'profile':asdict(profile),
                               'presentation':getattr(self.builder, 'presentation', '')}, handle, sort_keys=True)
                    handle.flush(); os.fsync(handle.fileno())
                with self._lock:
                    if not self.stop.is_set() and not self.app.shutdown_event.is_set():
                        os.replace(temporary, target)
                        try:
                            os.replace(metadata_tmp, self.root / (profile.key + '.json'))
                        except OSError:
                            # Do not retain an incomplete publication as a usable asset.
                            target.unlink(missing_ok=True)
                            raise
                        self._assets[profile.key] = (target, self._signature(target))
                        self._stored[profile.key] = (profile, target, size)
                        self._bytes += size
                        published = True
            except Exception as exc:
                failed = exc
            finally:
                for partial in (temporary, metadata_tmp):
                    try: partial.unlink(missing_ok=True)
                    except OSError as exc:
                        self._report_failure(profile, context, 'partial cleanup', exc)
                with self._lock: self._claims.discard(profile.key)
            if published:
                # Diagnostics run outside the cache lock and cannot fail publication.
                try: self.created(profile, context, elapsed)
                except Exception: pass
            if failed is not None:
                self._report_failure(profile, context, stage, failed)
            elif revalidation_failure is not None:
                self._report_failure(profile, context, 'cache revalidation', revalidation_failure)

    def shutdown(self, timeout=5.0):
        with self._lock:
            if self._closed: return True
            self.stop.set()
            self._pending.clear()
            worker = self._worker
        if worker is not None:
            worker.join(timeout)
            if worker.is_alive(): return False  # retain ownership and storage
        with self._lock:
            self._assets.clear(); self._claims.clear()
            self._closed = True
            self._lease.close()
        # Completed assets and the lock inode survive; the next owner must
        # validate each requested media contract before exposing it for reuse.
        return True
