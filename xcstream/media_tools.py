"""Startup/setup media qualification only; no session or recovery authority."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from xcstream.matched_slate import SlateProfile


class MediaCompatibilityError(ValueError):
    def __init__(self, pair, problem):
        self.pair, self.problem = tuple(pair), problem
        super().__init__(f"CRITICAL — FFmpeg/ffprobe compatibility check failed.\n"
            f"FFmpeg: {pair[0]}\nffprobe: {pair[1]}\nProblem: {problem}\n"
            "Install a compatible FFmpeg and ffprobe pair, or put both executables "
            "in the 'bin' folder alongside XCstream. Startup aborted.")


def run(command, step, pair, timeout=15):
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise MediaCompatibilityError(pair, step + ': timed out') from None
    except OSError as exc:
        kind = 'cannot execute (check architecture/permissions)' if exc.errno != 2 else 'not found'
        raise MediaCompatibilityError(pair, step + ': ' + kind) from None
    if result.returncode:
        # Bounded tool-generated detail, never a command or caller-supplied URI.
        detail = ' '.join(result.stderr.split())[:400]
        raise MediaCompatibilityError(pair, step + ': ' + (detail or 'tool failed'))
    return result.stdout


def verify_pair(pair):
    versions = []
    for name, path in zip(('ffmpeg', 'ffprobe'), pair):
        if not Path(path).is_file(): raise MediaCompatibilityError(pair, f'{name}: executable not found')
        if not os.access(path, os.X_OK): raise MediaCompatibilityError(pair, f'{name}: file is not executable')
        text = run([str(path), '-version'], name + ' identity', pair, 3)
        match = re.search(r'^' + name + r' version (\S+)', text, re.M)
        if not match: raise MediaCompatibilityError(pair, f'executable does not identify as {name}')
        versions.append(match[1])
    if versions[0] != versions[1]:
        raise MediaCompatibilityError(pair, 'FFmpeg and ffprobe must come from the same release')
    return tuple(str(p) for p in pair)


def discover_pair(entry_dir, explicit=None, *, qualify=verify_pair):
    if explicit is not None:
        if not all(explicit): raise MediaCompatibilityError(explicit, 'Supply both FFmpeg and ffprobe paths together')
        try: normalized = tuple(str(Path(p).expanduser().resolve()) for p in explicit)
        except (RuntimeError, OSError, ValueError, TypeError):
            raise MediaCompatibilityError(explicit, 'Invalid file path. Use an absolute path or ~/ for your home directory.') from None
        return qualify(normalized)
    suffix = '.exe' if os.name == 'nt' else ''
    roots = [Path(entry_dir) / 'bin']
    # Existing deployment conventions: Jellyfin system package and the common
    # macOS package-manager prefixes. A pair always comes from one directory.
    if sys.platform.startswith('linux'): roots += [Path('/usr/lib/jellyfin-ffmpeg')]
    elif sys.platform == 'darwin': roots += [Path('/opt/homebrew/bin'), Path('/usr/local/bin')]
    found = shutil.which('ffmpeg' + suffix)
    if found: roots.append(Path(found).parent)
    last = None
    for root in dict.fromkeys(roots):
        pair = tuple(str(root / (name + suffix)) for name in ('ffmpeg', 'ffprobe'))
        try: return qualify(pair)
        except (ValueError, OSError) as exc: last = exc
    if last: raise last
    raise MediaCompatibilityError(('', ''), 'No compatible media-tool pair found')


def preflight(pair, overlays):
    """Exercise required default recipes even with a populated persistent cache.

    AC3/EAC3/10-bit are profile-conditional: the normal matched builder validates
    those on demand and retains default fallback.
    """
    ffmpeg, ffprobe = pair
    protocols = run([ffmpeg, '-v', 'error', '-protocols'], 'input protocols', pair)
    for protocol in ('file', 'pipe', 'http', 'https', 'tcp'):
        if not re.search(r'^\s*' + protocol + r'\s*$', protocols, re.M):
            raise MediaCompatibilityError(pair, f"Required protocol '{protocol}' is unavailable")
    with tempfile.TemporaryDirectory(prefix='xcstream-media-check-') as tmp:
        root = Path(tmp)
        for codec in ('h264', 'hevc'):
            profile = SlateProfile(codec, 64, 64, '25', 'yuv420p', 8, 'aac', 48000, 'stereo', 2)
            asset = root / (codec + '.mp4')
            command = profile.command(ffmpeg, asset, list(overlays))
            command[command.index('-t') + 1] = '0.16'
            run(command, f'{codec} default recipe (encoder, drawtext/color/anullsrc, AAC, MP4)', pair, 20)
            payload = run([ffprobe, '-v', 'error', '-show_streams', '-of', 'json', str(asset)],
                          codec + ' media metadata', pair)
            try: profile.validate_probe(json.loads(payload))
            except (ValueError, KeyError, TypeError):
                raise MediaCompatibilityError(pair, codec + ': unusable ffprobe media metadata') from None
            ts = root / (codec + '.ts')
            run([ffmpeg, '-nostdin', '-v', 'error', '-i', str(asset), '-c', 'copy',
                 '-progress', 'pipe:1', '-f', 'mpegts', str(ts)],
                codec + ' MPEG-TS stream copy and processing-progress reporting', pair)
            run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-threads', '2', '-i', str(ts),
                 '-map', '0:v:0', '-map', '0:a:0', '-f', 'null', '-'], codec + ' MPEG-TS decode', pair)
    return True


def discover_compatible_pair(entry_dir, explicit, overlays):
    def qualify(pair):
        pair = verify_pair(pair)
        preflight(pair, overlays)
        return pair
    return discover_pair(entry_dir, explicit, qualify=qualify)
