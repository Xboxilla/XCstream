"""Optional video artwork, prepared on the existing bounded matched-cache worker.

No source health, producer ownership, recovery timing or public-media rewriting.
The original profile is always requested first and remains the ready fallback.
"""
from dataclasses import asdict, dataclass

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import threading

from xcstream.matched_slate import (MatchedSlateCache, SlateProfile, SyntheticSlateBuilder,
    SlateBuildError, SlateSelection, preparation_stage)
from xcstream.slate_resources import available_processors, encoder_budget


def source_signature(path):
    try: path = Path(path).expanduser().resolve()
    except (RuntimeError, OSError, ValueError, TypeError):
        raise ValueError('Invalid file path. Use an absolute path or ~/ for your home directory.') from None
    if not path.is_file(): raise ValueError('Custom Slate must be a readable video file.')
    info = path.stat()
    if not info.st_size: raise ValueError('Custom Slate video is empty.')
    return str(path), (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def validate_video(path, pair, *, stop=None, diagnostic=False):
    """Probe and decode only local video, bounded to 11 seconds and wall time.

    Video duration, not soundtrack/container padding, sets the input limit.
    Decode progress also rejects a lying/absent duration before cache generation.
    """
    stop = stop or threading.Event()
    builder = SyntheticSlateBuilder(*pair, [])
    invalid = 'Custom Slate must be a readable video file.'
    too_long = 'Custom Slate video exceeds the 10-second maximum.'
    try:
        path, signature = source_signature(path)
        payload = json.loads(builder._run([pair[1], '-v', 'error', '-protocol_whitelist', 'file,pipe',
            '-select_streams', 'v:0', '-show_streams', '-show_format', '-of', 'json', path], stop, 15, capture=True))
        video = next(s for s in payload.get('streams', []) if s.get('codec_type') == 'video')
        if video.get('disposition', {}).get('attached_pic'): raise ValueError('Still artwork is not a video.')
        raw = video.get('duration')
        duration = float(raw) if raw not in (None, 'N/A') else None
        if duration is not None:
            if not math.isfinite(duration) or duration <= 0: raise ValueError(invalid)
            if duration > 10: raise ValueError(too_long)
        progress = builder._run([pair[0], '-nostdin', '-v', 'error', '-xerror', '-threads', '1',
            '-protocol_whitelist', 'file,pipe', '-i', path, '-map', '0:v:0', '-an',
            '-t', '11', '-progress', 'pipe:1', '-f', 'null', '-'], stop, 45, capture=True).decode()
        times = [int(line.split('=', 1)[1]) / 1_000_000 for line in progress.splitlines()
                 if line.startswith('out_time_us=') and line.split('=', 1)[1].lstrip('-').isdigit()]
        decoded = max(times, default=0)
        if not math.isfinite(decoded) or decoded <= 0: raise ValueError(invalid)
        if decoded > 10: raise ValueError(too_long)
        duration = duration or decoded
        if source_signature(path)[1] != signature: raise ValueError('Custom Slate changed during validation; select it again.')
        return path, duration, signature
    except ValueError as exc:
        if diagnostic:
            raise SlateBuildError('source video exceeds 10 seconds' if str(exc) == too_long else
                                  'source video is invalid', 'source validation') from None
        raise ValueError(too_long if str(exc) == too_long else invalid) from None
    except SlateBuildError as exc:
        if diagnostic:
            exc.stage = 'source validation'
            raise
        raise ValueError(invalid) from None
    except (OSError, RuntimeError, KeyError, StopIteration, TypeError):
        if diagnostic: raise SlateBuildError('source video is invalid', 'source validation') from None
        raise ValueError(invalid) from None


@dataclass(frozen=True)
class CustomProfile(SlateProfile):
    source_path: str
    source_version: tuple

    @property
    def key(self):
        return hashlib.sha256(json.dumps({'custom-video-v1':asdict(self)}, sort_keys=True).encode()).hexdigest()

    def base(self):
        return SlateProfile(**{key:getattr(self,key) for key in SlateProfile.__dataclass_fields__})

    def validate_probe(self, payload):
        self.base().validate_probe(payload)


class CustomVideoBuilder(SyntheticSlateBuilder):
    def __init__(self, *args, custom_video='', **kwargs):
        super().__init__(*args, **kwargs)
        self.custom_video = custom_video

    def restore_profile(self, record):
        if 'source_path' not in record: return SlateProfile(**record)
        record = dict(record); record['source_version'] = tuple(record['source_version'])
        path, signature = source_signature(self.custom_video)
        if record['source_path'] != path or record['source_version'] != signature:
            raise ValueError('Obsolete custom Slate source')
        return CustomProfile(**record)

    def __call__(self, profile, output, stop):
        if not isinstance(profile, CustomProfile): return super().__call__(profile, output, stop)
        path, duration, signature = validate_video(profile.source_path, (self.ffmpeg,self.ffprobe), stop=stop, diagnostic=True)
        if signature != profile.source_version: raise SlateBuildError('source changed', 'source validation')
        command = profile.base().command(self.ffmpeg, output, [])
        # Replace only the synthetic picture input/filter/duration. The existing
        # matched media codec, clock, audio and cache publication recipe remains.
        first = command.index('-f')
        end = command.index('-f', first+1)
        command[first:end] = ['-threads','1','-protocol_whitelist','file,pipe','-i',path]
        vf = command.index('-vf')+1
        command[vf] = (f'scale=trunc(iw*sar/2)*2:ih,setsar=1,'
            f'scale={profile.width}:{profile.height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
            f'pad={profile.width}:{profile.height}:(ow-iw)/2:(oh-ih)/2,setsar=1')
        command[command.index('-t')+1] = f'{duration:.9f}'
        nice = shutil.which('nice') if os.name != 'nt' else None
        priority = bool(nice) or (os.name == 'nt' and hasattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS'))
        budget = encoder_budget(available_processors()) if priority else 1
        # Input decoding stays single-threaded. Only the output video encoder
        # gets the bounded budget; never enable x265 automatic/NUMA-wide pools.
        output_threads = command.index('-threads', command.index('-c:v'))
        command[output_threads:output_threads+2] = ['-threads:v', str(budget), '-threads:a', '1']
        if profile.video_codec == 'hevc':
            index = command.index('-x265-params')+1
            command[index] = command[index].replace('pools=1:', f'pools={budget}:', 1)
        if nice: command = [nice, '-n', '19', *command]
        self._run(command, stop, 120, output=output, low_priority=priority)
        try: unchanged = source_signature(path)[1] == signature
        except (OSError, ValueError): unchanged = False
        if not unchanged: raise SlateBuildError('source changed', 'source validation')
        self.validate(profile, output, stop, source_validated=True)

    def validate(self, profile, output, stop, *, source_validated=False):
        if isinstance(profile, CustomProfile):
            with preparation_stage('source validation'):
                try: signature = source_signature(profile.source_path)[1]
                except (ValueError, OSError): raise SlateBuildError('source unavailable') from None
                if signature != profile.source_version: raise SlateBuildError('source changed')
                if not source_validated:
                    # Old 11–20s sources cannot become ready by cache reuse.
                    validate_video(profile.source_path, (self.ffmpeg,self.ffprobe), stop=stop, diagnostic=True)
        return super().validate(profile, output, stop)


class CustomSlateCache(MatchedSlateCache):
    """Same cache, limits, lease, worker and fallback; optional extra profile keys."""
    def __init__(self, *args, custom_video='', **kwargs):
        self.custom_video = custom_video
        self._invalid_source_reported = False
        # Constructor only, before the existing inventory/worker can run.
        builder = args[2] if len(args)>2 else kwargs['builder']
        builder.custom_video = custom_video
        super().__init__(*args, **kwargs)

    def custom_profile(self, profile):
        if not self.custom_video or profile is None: return None
        try:
            path, signature = source_signature(self.custom_video)
            return CustomProfile(**asdict(profile), source_path=path, source_version=signature)
        except (OSError, ValueError, TypeError): return None

    def request(self, profile, *, context='XCstream'):
        super().request(profile, context=context)
        custom = self.custom_profile(profile)
        if custom is not None:
            self._invalid_source_reported = False
            super().request(custom, context=context)
        elif self.custom_video and profile is not None:
            with self._lock:
                report = not self._invalid_source_reported
                self._invalid_source_reported = True
            if report:
                self._report_failure(profile, context, 'source validation',
                    SlateBuildError('source unavailable'), kind='CUSTOM_MATCHED', outcome='UNAVAILABLE')

    def lookup(self, profile):
        selected = self.select(profile)
        return selected.path if selected is not None else None

    def select(self, profile):
        custom = self.custom_profile(profile)
        if custom is not None:
            ready = super().lookup(custom)
            if ready is not None: return SlateSelection(ready, 'CUSTOM_MATCHED')
        ready = super().lookup(profile)
        reason = ('Custom Match Slate unavailable: no valid Custom Match Slate asset for this profile'
                  if self.custom_video else '')
        return SlateSelection(ready, 'ORIGINAL_MATCHED', reason) if ready is not None else None
