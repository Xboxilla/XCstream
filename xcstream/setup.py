"""Terminal configuration only; no listener, tuner or media ownership."""
from __future__ import annotations
from dataclasses import dataclass, replace
from pathlib import Path
import math
import ipaddress
import os
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from xcstream import __version__, coaxial, login
from xcstream.input_sources import is_url, checked_url, download, validate_xtream
from xcstream.input_sources import check_input_cancelled, InputDownloadError, input_failure_kind

from xcstream.custom_slate import validate_video
from xcstream.setup_paths import setup_path
from xcstream.source_setup import live_label, guide_label, guide_shown, interface_label, needs_lineup


def setup_text(text: str, style: str = '', *, reset: str = '') -> str:
    """Use the caller's existing CLI palette only on a color-capable terminal."""
    if style and sys.stdout.isatty() and os.environ.get('TERM') != 'dumb' and 'NO_COLOR' not in os.environ:
        return style + text + reset
    return text


def config_display_name(key: str) -> str:
    return {'m3u_path': 'M3U source', 'xmltv_path': 'XMLTV guide source',
            'buffer_dir': 'Buffer directory', 'log_file': 'Log file path',
            'available_tuners': 'Available tuners',
            'verbose_diagnostics': 'Verbose Diagnostics'}.get(key, str(key).replace('_', ' ').capitalize())


def setup_validation_message(problem: str) -> str:
    """Presentation only: shared runtime validators retain their original errors."""
    return {
        'Expected an HTTP(S) URL without userinfo, fragments or whitespace.':
            'Enter a valid URL beginning with http:// or https://.',
        'Enter a complete HTTP(S) URL.': 'Enter a complete URL beginning with http:// or https://.',
        'Unclosed path quote. Enter one file or directory.': 'Check the file or folder path for missing quotation marks.',
        'Invalid file path. Use an absolute path or ~/ for your home directory.': 'Enter a valid file or folder path.',
        'M3U lineup must be a readable file.': 'Unable to read M3U playlist.',
        'XMLTV guide must be a readable file.': 'Unable to read XMLTV guide.',
        'Enable at least one streaming interface.': 'Enable at least one integration.',
        'Please enter an M3U playlist file or URL.': 'Enter an M3U playlist file or URL.',
        'Please enter an XMLTV guide file or URL.': 'Enter an XMLTV guide file or URL.',
        'Please enter your Xtream Codes credentials.': 'Enter Xtream Codes credentials.',
        'Xtream server URL must not contain a query':
            'Enter the server address only, without additional URL parameters.',
        'Xtream username and password are required (maximum 256 characters)':
            'Enter an Xtream Codes username and password (maximum 256 characters each).',
        'Invalid TV Guide selection.': 'Select a valid TV Guide option.',
        'Live TV source must be auto, none, m3u or xtream':
            'Invalid Source. Use auto, none, m3u or xtream.',
        'Configure Dispatcharr URL and API Token.': 'Enter the Dispatcharr URL and API token.',
        'Listener address is invalid': 'Enter a valid bind address.',
        'Advertised host is invalid': 'Enter a valid advertised host.',
        'Proxy and dashboard ports must be different': 'Streaming and Dashboard ports must be different.',
        'Supply both media tool paths, or leave both blank.': 'Configure both media tools or select Automatic for both.',
        'Supply both media tool paths, or clear both overrides for Automatic.': 'Configure both media tools or select Automatic for both.',
    }.get(problem, problem)


def media_correction(problem: str) -> str:
    """Summarize existing qualification evidence for Setup, not fatal diagnostics.

    Recipe names describe attempted work, not missing capabilities. Only explicit
    tool reports establish missing filters/encoders; never infer the rest of a recipe.
    """
    missing = []
    for kind, pattern in (
        ('filter', r"No such filter: ['\"]([A-Za-z0-9_]+)['\"]"),
        ('encoder', r"Unknown encoder ['\"]([A-Za-z0-9_]+)['\"]"),
        ('decoder', r"Unknown decoder ['\"]([A-Za-z0-9_]+)['\"]"),
    ):
        names = list(dict.fromkeys(re.findall(pattern, problem)))
        if names:
            missing.append(f'{kind}{"s" if len(names) > 1 else ""}: ' + ', '.join(names))
    if missing:
        detail = '; '.join(missing)
        if len(detail) <= 90:
            return 'FFmpeg is missing required ' + detail + '.'
    protocol = re.fullmatch(r"Required protocol '([A-Za-z0-9_]+)' is unavailable", problem)
    if protocol:
        return f'FFmpeg is missing a required protocol: {protocol[1]}.'
    if problem.endswith(': timed out'):
        return 'Media-tool compatibility check timed out.'
    if problem.endswith((': cannot execute (check architecture/permissions)', ': file is not executable')):
        return 'Cannot execute the media tools; check architecture and permissions.'
    if problem.endswith((': executable not found', ': not found')):
        return 'A required media-tool executable was not found.'
    if problem.endswith(': unusable ffprobe media metadata'):
        return 'Generated media failed ffprobe validation.'
    if re.match(r'^(h264|hevc) media metadata: ', problem):
        return 'ffprobe could not inspect the generated media.'
    if re.match(r'^(h264|hevc) MPEG-TS decode: ', problem):
        return 'Generated MPEG-TS failed decode validation.'
    if re.match(r'^(h264|hevc) MPEG-TS stream copy and processing-progress reporting: ', problem):
        return 'MPEG-TS stream-copy test failed.'
    if problem == 'FFmpeg and ffprobe must come from the same release':
        return problem + '.'
    if re.fullmatch(r'executable does not identify as (ffmpeg|ffprobe)', problem):
        return 'The selected file is not the expected media tool.'
    return 'Media tools failed the compatibility check.'


def validate_input_file(value, key):
    check_input_cancelled()
    label = 'M3U lineup' if key == 'm3u_path' else 'XMLTV guide'
    try:
        if is_url(value):
            content = download(value, limit=None)
            size = len(content)
        else:
            with setup_path(value).open('rb') as handle:
                size = os.fstat(handle.fileno()).st_size
                content = handle.read(65536)
    except OSError:
        raise ValueError(f'{label} must be a readable file.') from None
    text = content.decode('utf-8-sig', errors='replace').lstrip()
    check_input_cancelled()
    playlist = text.startswith(('#EXTM3U', '#EXTINF:'))
    guide = False
    if not playlist:
        try:
            # Let the XML parser honor the document's encoding/BOM. A valid
            # UTF-16 guide must not fail a UTF-8-only presentation sniff.
            parser = ET.XMLPullParser(events=('start',)); parser.feed(content)
            check_input_cancelled()
            guide = next(parser.read_events())[1].tag.rsplit('}', 1)[-1] == 'tv'
        except (ET.ParseError, StopIteration, ValueError, LookupError): pass
    if key == 'm3u_path' and not playlist:
        raise ValueError('Expected an M3U playlist, not an XMLTV guide.' if guide else 'No valid M3U playlist found.')
    if key == 'xmltv_path' and not guide:
        raise ValueError('Expected an XMLTV guide, not an M3U playlist.' if playlist else 'No valid XMLTV guide found.')
    return size


def writable_location(value, *, file=False):
    location = setup_path(value)
    if file:
        if location.exists() and not location.is_file(): raise ValueError('Log location must be a file.')
        if location.exists() and not os.access(location, os.W_OK): raise ValueError('Log file is not writable.')
        location = location.parent
    while not location.exists() and location != location.parent: location = location.parent
    if not location.is_dir(): raise ValueError('Buffer location must be a directory.' if not file else 'Select a valid folder for the log file.')
    try:
        with tempfile.TemporaryFile(dir=location): pass
    except OSError:
        raise ValueError('Log location is not writable.' if file else 'Buffer location is not writable.') from None


def validate_host_field(value, *, advertised=False):
    """Field-local address feedback; no lookup or listener creation."""
    if advertised and not value: return
    token = value.strip()
    if advertised and token.startswith('[') and token.endswith(']'): token = token[1:-1].strip()
    try:
        address = ipaddress.ip_address(token.split('%', 1)[0]) if advertised else ipaddress.IPv4Address(token)
    except ValueError:
        valid = (not re.fullmatch(r'[0-9.]+', token) and re.fullmatch(
            r'(?=.{1,253}\Z)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*'
            r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', token))
    else:
        valid = not (advertised and address.is_unspecified)
    if not valid: raise ValueError('Enter a valid host name or IP address without a URL or port.')


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    help: str
    unit: str = ''
    scale: int = 1
    minimum: float | None = None
    maximum: float | None = None
    path: bool = False
    decimals: int | None = None

    def display(self, config, *, editing=False):
        value = getattr(config, self.key)
        if isinstance(value, bool): return ('Yes' if value else 'No') if editing else ('ON' if value else 'OFF')
        if isinstance(value, (int, float)):
            number = f'{value / self.scale:g}' if self.decimals is None else f'{value / self.scale:.{self.decimals}f}'
            return number + (f' {self.units(value / self.scale)}' if self.unit else '')
        if self.key == 'upstream_user_agent': return (value if editing else 'Custom') if value else 'Automatic'
        if self.key == 'player_password' and not value: return 'Made at random'
        return value or ('Default' if self.key in ('log_file', 'buffer_dir') else 'Automatic')

    def units(self, number):
        return self.unit[:-1] if number == 1 and self.unit in ('seconds', 'minutes', 'ticks', 'hours', 'checks', 'attempts') else self.unit

    def parse(self, raw, config):
        old = getattr(config, self.key)
        if not raw:
            if isinstance(old, (int, float)) and not isinstance(old, bool):
                self.parse(str(old / self.scale), config)
            if isinstance(old, str) and old:
                self.parse(old, config)
            return old
        if isinstance(old, bool):
            if raw.lower() in ('yes', 'y', 'true', 'on', '1'): return True
            if raw.lower() in ('no', 'n', 'false', 'off', '0'): return False
            raise ValueError('Enter yes or no.')
        if isinstance(old, (int, float)):
            try: number = float(raw) * self.scale
            except ValueError: raise ValueError('Enter a number in the displayed units.') from None
            if not math.isfinite(number): raise ValueError('Enter a valid number.')
            if self.minimum is not None and number < self.minimum:
                raise ValueError(f'Minimum: {self.minimum / self.scale:g} {self.units(self.minimum / self.scale)}'.rstrip() + '.')
            if self.maximum is not None and number > self.maximum:
                raise ValueError(f'Maximum: {self.maximum / self.scale:g} {self.units(self.maximum / self.scale)}'.rstrip() + '.')
            if isinstance(old, int) and not number.is_integer(): raise ValueError('Enter a whole number.')
            return int(number) if isinstance(old, int) else number
        if self.key == 'player_password': return login.new()   # never typed: all providers are at one port, and the same one twice could mix them
        if raw == '-': return ''
        if any(ord(c) < 32 or ord(c) == 127 for c in raw): raise ValueError('Control characters are not allowed.')
        if self.path:
            if self.key in ('m3u_path', 'xmltv_path') and is_url(raw):
                checked_url(raw); return raw
            if '://' in raw: raise ValueError('Enter a file path or HTTP(S) URL.')
            return str(setup_path(raw))
        return raw


# Explicit operator allowlist; KB/MB are binary units, stored in existing bytes.
# Derived and retired fields deliberately have no editor.
SECTIONS = {
    'Tuners': ('How many things can play at once from this provider: live, movies and catch-up. Use the number of connections it allows.', (
        Setting('available_tuners', 'Tuner Count', 'Configured tuner count shared across integrations (1–64).', minimum=1, maximum=64),)),
    'Buffering': ('Buffering helps absorb short stream interruptions.', (
        Setting('use_ramdisk', 'Prefer RAM', 'XCstream prefers RAM-backed storage when supported; disk fallback remains available.'),
        Setting('buffer_dir', 'Buffer directory', 'Enter keeps current; - restores the default.', path=True),
        Setting('max_buffer_bytes', 'Maximum buffer per session', 'Maximum bounded MPEG-TS ring capacity for each active session.', 'MB', 1024**2, 16*1024**2),)),
    'Validator': ('Checks buffered media and its progress. Reports faults; the engine controls recovery.', (
        Setting('validator_enabled', 'Validator', 'Enable passive live health observation. The engine remains recovery authority.'),
        Setting('validator_settle_secs', 'Generation settling time', 'Allow a new producer generation to settle before Validator health assessment.', 'seconds', minimum=0),
        Setting('validator_min_growth_bytes', 'Minimum probe data', 'Buffered media required before deeper media probing is attempted.', 'KB', 1024, 1),
        Setting('validator_dead_air_ticks', 'Dead-air confirmation ticks', 'Consecutive qualified dead-air observations required before publishing the fault.', 'ticks', minimum=1),
        Setting('validator_probe_interval', 'Probe interval', 'Spacing between deeper media-analysis passes.', 'seconds', minimum=1),
        Setting('validator_probe_timeout', 'Probe timeout', 'Maximum duration allowed for an individual media-analysis probe.', 'seconds', minimum=.5),
        Setting('validator_max_concurrent_probes', 'Concurrent probes', 'Maximum simultaneous Validator media probes; cannot exceed tuner capacity.', minimum=1),
        Setting('validator_progress_period', 'Progress report interval', 'FFmpeg progress-report cadence used by Validator telemetry.', 'seconds', minimum=.25),
        Setting('validator_progress_stale_secs', 'Stale progress threshold', 'Media progress age considered stale evidence; remains constrained relative to the report interval.', 'seconds', minimum=.5),)),
    'Network': ('Addresses and ports used by media servers and browsers. Leave advertised host blank for automatic discovery.', (
        Setting('server_host', 'Bind Address', '0.0.0.0 accepts all connections; 127.0.0.1 allows local access only.'),
        Setting('m3u_host', 'Advertised Host', 'Address clients use to reach XCstream. - restores Automatic.'),
        Setting('proxy_port', 'Streaming Port', 'Live /watch and /direct listener.', minimum=1, maximum=65535),
        Setting('dashboard_port', 'Dashboard Port', 'Dashboard and generated playlist/guide listener.', minimum=1, maximum=65535),
        Setting('upstream_user_agent', 'Upstream User-Agent', 'Enter a custom User-Agent. Enter keeps current; - restores default.'),
        Setting('player_password', 'Player Password', login.HELP),)),
    'Logging': ('Operational logs and optional troubleshooting detail.', (
        Setting('log_file', 'Log file path', 'Enter keeps current; - restores the default.', path=True),
        Setting('log_max_bytes', 'Maximum log size', 'Maximum log file size before rotation.', 'MB', 1024**2, 64*1024),
        Setting('verbose_diagnostics', 'Verbose Diagnostics', 'Additional details for troubleshooting.'),
        Setting('hud_refresh_secs', 'HUD refresh interval', 'Terminal refresh cadence, from 1 to 5 seconds.', 'seconds', minimum=1, maximum=5),
        Setting('web_refresh_secs', 'Web refresh interval', 'Dashboard refresh cadence, from 1 to 5 seconds.', 'seconds', minimum=1, maximum=5),
        Setting('hud_recent_events_rows', 'HUD Recent Events rows', 'Visible terminal event rows, from 4 to 50.', minimum=4, maximum=50),
        Setting('web_recent_events_rows', 'Web Recent Events rows', 'Visible dashboard event rows, from 10 to 100.', minimum=10, maximum=100),
        Setting('recent_events_consolidation', 'Recent Events consolidation', ''),
        Setting('event_consolidation_minutes', 'Event consolidation period', 'Inactivity period for consolidating tuner denials and absorbed interruptions, from 1 to 60 minutes.', 'minutes', minimum=1, maximum=60),)),
    'Advanced': ('Watchdog and recovery timing, probing and maintenance. Keep recommended defaults unless needed.', (
        Setting('check_interval', 'Watchdog check interval', 'How often the engine checks for a stalled stream. Unlike Validator, the watchdog can initiate recovery.', 'seconds', minimum=.25),
        Setting('stall_detect_ticks', 'Checks before declaring a stall', 'Consecutive watchdog observations without committed output progression.', 'checks', minimum=1),
        Setting('stall_active_restart', 'Wait before restarting a stalled stream', 'How long a qualified active stall may persist before engine-owned restart.', 'seconds', minimum=2),
        Setting('drop_retry_delay', 'Retry delay after a drop', 'Anti-thrash delay before an owned recovery retry/respawn.', 'seconds', minimum=0),
        Setting('process_terminate_timeout_secs', 'Process termination timeout', 'Graceful wait for an XCstream-owned process before termination escalation.', 'seconds', minimum=.5),
        Setting('min_serve_bytes', 'Minimum buffer before serving', 'Committed buffer data required before initial downstream delivery.', 'KB', 1024, 1),
        Setting('buffer_gate_timeout', 'Stream buffer gate timeout', 'Maximum wait for the protected buffer to reach the serving threshold.', 'seconds', minimum=1),
        Setting('codec_max_strikes', 'Codec identification attempts', 'Initial codec-identification attempts before unknown-codec reprobes.', 'attempts', minimum=1),
        Setting('cornered_reprobe', 'Unknown codec reprobe interval', 'Periodic codec-identification interval after initial attempts are exhausted.', 'seconds', minimum=1),
        Setting('stream_map_timeout', 'Stream mapping timeout', 'Maximum unsecured mapping/startup window used by existing failure containment.', 'seconds', minimum=1),
        Setting('ffprobe_min_bytes', 'Codec probe data limit', 'Advanced buffered-data bound used by codec/media probing. Display rounded; Enter preserves the exact stored value.', 'KB', 1024, 1, decimals=0),
        Setting('epg_poll_interval', 'Lineup/guide check interval', 'How often XCstream checks files or refreshes remote lineup/guide inputs.', 'minutes', 60, minimum=5),
        Setting('epg_parse_deadline', 'EPG parse deadline', 'Maximum bounded guide-parsing work interval.', 'seconds', minimum=1),
        Setting('epg_stop_title_grace_secs', 'EPG stop-title grace period', 'Stop-event presentation only; zero disables grace.', 'seconds', minimum=0),
        Setting('file_settle_secs', 'File settling time', 'Required stability period before a changed source file is treated as ready.', 'seconds', minimum=0),
        Setting('file_settle_poll', 'File settling poll interval', 'Spacing between source-file stability checks.', 'seconds', minimum=.05),
        Setting('file_settle_max_wait', 'Maximum file settling wait', 'Maximum wait for a changed source file to become stable.', 'seconds', minimum=1),
        Setting('janitor_interval_secs', 'Storage janitor interval', 'Cadence for XCstream orphan/stale buffer cleanup and owned-process housekeeping.', 'hours', 3600, minimum=60),)),
}
INPUTS = (
    Setting('m3u_path', 'M3U playlist', 'Playlist file or HTTP(S) URL.', path=True),
    Setting('xmltv_path', 'XMLTV guide', 'Optional guide file or HTTP(S) URL; - clears.', path=True),
)
TOOLS = (
    Setting('ffmpeg_path', 'FFmpeg path', 'Enter keeps current; - restores automatic discovery (clear both paths).', path=True),
    Setting('ffprobe_path', 'ffprobe path', 'Must accompany FFmpeg and identify the same release.', path=True),
)
MENU = ('Integration', 'Guide', 'Tuners', 'Network', 'Advanced')
BUFFER_SIZE = replace(SECTIONS['Buffering'][1][2], label='Buffer Size')
STORAGE_PATH = replace(SECTIONS['Buffering'][1][1], label='Storage Path')
TUNER_LIMIT_DEFERRED = 'Configured tuner capacity must remain enforced (tuner_limit must be true in the configuration).'


def validate_setup_values(config):
    """Reject edits runtime normalization would clamp; no runtime resources owned."""
    from xcstream.input_sources import validate_sources
    validate_sources(config)
    if getattr(config, 'tuner_limit', True) is not True:
        raise ValueError(TUNER_LIMIT_DEFERRED)
    for _, fields in SECTIONS.values():
        for field in fields:
            value = getattr(config, field.key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                field.parse(str(value / field.scale), config)
    for valid, message in (
        (config.min_serve_bytes <= config.max_buffer_bytes, 'Minimum serve threshold exceeds the ring size.'),
        (config.stall_active_restart > config.stall_detect_ticks, 'Active stall restart threshold must exceed stall detection.'),
        (config.validator_max_concurrent_probes <= config.available_tuners, 'Concurrent probes exceed tuner capacity.'),
        (config.validator_progress_stale_secs >= 2 * config.validator_progress_period, 'Stale progress threshold must be at least twice the report interval.'),
        (config.file_settle_max_wait >= config.file_settle_poll, 'Maximum file settling wait is shorter than the poll interval.'),
        (bool(config.ffmpeg_path) == bool(config.ffprobe_path), 'Supply both media tool paths, or leave both blank.'),
    ):
        if not valid: raise ValueError(message)
    # Check the nearest existing directory without provisioning storage.
    writable_location(config.runtime_buffer_dir)
    # Blank retains the existing runtime default/ENV behavior. Validate an
    # explicit saved location here; field edits validate their displayed path.
    if config.log_file: writable_location(config.log_file, file=True)


class GuideVerificationError(ValueError):
    """Only fixed, credential-free guide feedback may reach the terminal."""
    def __init__(self, kind, status=None, *, subject='Guide'):
        guide = subject == 'Guide'
        messages = {
            'empty': 'No usable programs found.' if guide else 'No usable channels found.',
            'timeout': 'Request timed out.',
            'transport': 'Could not retrieve ' + ('guide.' if guide else 'source.'),
            'auth': 'Authentication or access denied.',
            'data': 'Invalid or malformed ' + ('XMLTV data.' if guide else 'source data.'),
            'capacity': 'Another input check is busy.',
            'encoding': 'Unsupported response encoding.',
            'size-limit': 'Input exceeds the download limit.',
            'incomplete': 'Incomplete download.',
        }
        text = (f'HTTP error ({status}).'
                if kind == 'http' and isinstance(status, int) else messages.get(kind,
                'Verification failed.'))
        super().__init__(f'{subject}: Unavailable. '+text)


def verification_failure_message(exc, *, guide=False):
    """Reuse the fixed verification vocabulary; never echo provider exceptions."""
    if isinstance(exc, GuideVerificationError): return str(exc)
    # These field-validation messages are fixed literals, not provider errors.
    # Do not mislabel missing/invalid URL entry as malformed downloaded data.
    if str(exc) in ('Enter a complete HTTP(S) URL.',
                    'Expected an HTTP(S) URL without userinfo, fragments or whitespace.',
                    'Expected an M3U playlist, not an XMLTV guide.',
                    'Expected an XMLTV guide, not an M3U playlist.',
                    'No valid M3U playlist found.', 'No valid XMLTV guide found.'):
        return setup_validation_message(str(exc))
    kind = input_failure_kind(exc, 'validation')
    status = exc.status if isinstance(exc, InputDownloadError) else None
    if status in (401, 403): kind = 'auth'
    elif isinstance(exc, TimeoutError): kind = 'timeout'
    elif isinstance(exc, OSError): kind = 'transport'
    elif kind == 'validation' and str(exc) == 'The selected source contains no usable Live TV channels.': kind = 'empty'
    elif kind.startswith('xml-') or kind == 'validation': kind = 'data'
    return str(GuideVerificationError(kind, status, subject='Guide' if guide else 'Source'))


class SetupSession:
    """Detached configuration operations shared by the terminal controller.

    No UI state, listener, process lifecycle or alternative configuration schema.
    Slow operations return results; only the UI thread applies staged changes.
    """
    def __init__(self, config, path, validate, *, qualify_tools=None, qualify_tool=None,
                 qualify_pair=None, verify_source=None, verify_guide=None):
        self.original = replace(config)
        self.candidate = replace(config)
        self.defaults = type(config)()
        self.path = Path(path)
        self.validate = validate
        self.qualify_tools = qualify_tools
        self.qualify_tool = qualify_tool
        self.qualify_pair = qualify_pair
        self.verify_source = verify_source
        self.verify_guide = verify_guide
        self.verification = {}
        self.ours = {}   # of one of the other providers: the folders it was given, which nobody chose

    def field_edit(self, field, raw, config=None):
        trial = replace(config or self.candidate)
        if raw == '-':
            value = getattr(self.defaults, field.key)
            # Validate the real default through the same field parser.
            trial = replace(trial, **{field.key: value})
            value = field.parse('', trial)
        else:
            value = field.parse(raw, trial)
        if field.key in ('server_host', 'm3u_host'):
            validate_host_field(value, advertised=field.key == 'm3u_host')
        if field.key in ('buffer_dir', 'log_file'):
            check = replace(trial, **{field.key: value})
            writable_location(check.runtime_log_file if field.key == 'log_file'
                              else check.runtime_buffer_dir, file=field.key == 'log_file')
        setattr(trial, field.key, value)
        return trial

    def source_location(self, trial, *, live, kind, raw, with_size=False):
        """Reuse the source editor's path/content contracts, without prompts."""
        key = 'm3u_path' if live else 'xmltv_path'
        current = getattr(trial, key)
        if bool(is_url(current)) != (kind == 'URL'):
            current = ''
        value = raw or current
        if not value:
            raise ValueError('Enter a file path.' if kind == 'File' else 'Enter a complete HTTP(S) URL.')
        if kind == 'URL':
            checked_url(value)
        else:
            if '://' in value:
                raise ValueError('Enter a file path or go back and select URL.')
            value = str(setup_path(value))
        size = None
        if not live or kind == 'File':
            size = validate_input_file(value, key)
        if live:
            return replace(trial, live_source='m3u', m3u_path=value)
        result = replace(trial, xmltv_path=value, epg_source='xmltv', xtream_epg_enabled=False)
        return (result, size) if with_size else result

    def credential(self, trial, key, raw):
        # B, backslash, spaces and a standalone '-' are literal credentials.
        value = raw if raw else getattr(trial, key)
        if not value:
            raise ValueError('Enter a ' + {'xtream_server':'server URL',
                             'xtream_username':'username','xtream_password':'password'}[key] + '.')
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError('Remove any invalid characters and try again.')
        if key == 'xtream_server':
            if checked_url(value).query:
                raise ValueError('Enter the server address only, without additional URL parameters.')
        elif len(value) > 256:
            raise ValueError('Maximum 256 characters.')
        return replace(trial, **{key: value})

    def source_ready(self):
        """Structural readiness only; never fetch a catalog on menu redraw."""
        from xcstream.input_sources import live_source
        c = self.candidate
        try:
            mode = live_source(c)
            if mode == 'xtream':
                validate_xtream(c)
                return True
            if mode == 'm3u' and c.m3u_path:
                if is_url(c.m3u_path): checked_url(c.m3u_path)
                else: validate_input_file(c.m3u_path,'m3u_path')
                return True
        except ValueError:
            pass
        return False

    def tools(self, trial):
        return self.qualify_tools(trial) if self.qualify_tools else trial.runtime_media_tools

    def media_pair(self, trial):
        if self.qualify_pair and trial.ffmpeg_path and trial.ffprobe_path:
            return self.qualify_pair(trial.ffmpeg_path, trial.ffprobe_path)
        return self.tools(trial)

    def custom_slate(self, raw):
        field = Setting('custom_slate_video', 'File', '', path=True)
        if not raw and not self.candidate.custom_slate_video:
            raise ValueError('Enter a video file path.')
        value = field.parse(raw, self.candidate)
        path, duration, _ = validate_video(value, self.tools(self.candidate))
        return replace(self.candidate, custom_slate_video=path), duration

    def changed(self, keys):
        return any(getattr(self.candidate, k) not in (getattr(self.defaults, k), self.ours.get(k)) for k in keys)

    def summaries(self):
        c = self.candidate
        custom = lambda keys: 'Custom' if self.changed(keys) else 'Default'
        network = custom(f.key for f in SECTIONS['Network'][1] if not coaxial.sets(c, f.key) and f.key != 'player_password'
                         and (not self.ours or c.own_ports or f.key == 'upstream_user_agent'))   # the others are not used then
        buffer = custom(f.key for f in SECTIONS['Buffering'][1])
        media = 'Custom' if c.ffmpeg_path or c.ffprobe_path else 'Default'
        slate = 'Custom' if c.custom_slate_video else 'Default'
        logging = custom(f.key for f in SECTIONS['Logging'][1])
        advanced = 'Custom' if 'Custom' in (buffer, media, slate, logging) else 'Default'
        return dict(Integration=interface_label(c), **{'Guide':guide_shown(c),
                    'Tuners':str(coaxial.tuners(c)), 'Network':network, 'Advanced':advanced,
                    'Buffer Storage':buffer, 'Media Tools':media, 'Slate':slate, 'Logging':logging})

    def summary_rows(self):
        values = self.summaries()
        rows = [('Integration', values['Integration'])]
        if needs_lineup(self.candidate): rows.append(('Source', live_label(self.candidate)))
        others = [p['name'] for p in self.candidate.providers]
        if others: rows.append(('Providers', ', '.join([self.candidate.provider_name or 'Provider 1', *others][:4]) + (f' and {len(others) - 3} more' if len(others) > 3 else '')))
        return rows + [('Guide', values['Guide']), ('Tuner Count', values['Tuners']),
                       ('Network', values['Network']), ('Advanced', values['Advanced'])]

    def validate_save(self, trial):
        # Existing validation only: no additional source fetch or media recipes.
        validate_setup_values(trial)
        self.validate(trial)

    def commit(self, trial):
        trial.write_to(self.path, preserve_unknown=True)
        self.candidate = trial
        return trial


def terminal_setup(config, path: Path, validate, *, input_fn=input, output=print,
                   palette=None, restart_notice=True, first_run=False,
                   qualify_tools=None, qualify_tool=None, qualify_pair=None,
                   endpoint_host=None, endpoint_urls=None, version=__version__,
                   media_origin=None, verify_source=None, verify_guide=None,
                   terminal_input=None, terminal_output=None, others=None, provider='', fresh=None, outcome=None,
                   entry=None, at=None, unread=''):
    """`others`: a dict when more providers can be added here. It has the one to open next, or stays empty.
    `fresh`: the saved settings, when Initial Setup is done again. `outcome` is told whether it was saved.
    `entry`: what Setup of one of the other providers has to know about its place in the list. `at`: opens the list of
    providers, after one of them was open. `unread`: why the settings file cannot be used; it is kept beside the new one.
    `provider`: the name of the one this is for, if it is not the first. Full-screen Setup only. Import its dependency lazily, never on headless startup."""
    if terminal_input is None and (not sys.stdin.isatty() or not sys.stdout.isatty()
                                   or os.environ.get('TERM') == 'dumb'):
        raise ValueError('Setup requires an interactive terminal (at least 45 columns by 24 rows).')
    try:
        from xcstream.setup_tui import SetupApplication
    except ImportError as exc:
        if exc.name and (exc.name.startswith('prompt_toolkit') or exc.name == 'wcwidth'):
            raise ValueError('This installation is missing the bundled Setup interface. Use a complete XCstream distribution.') from None
        raise
    session = SetupSession(config, path, validate, qualify_tools=qualify_tools,
        qualify_tool=qualify_tool, qualify_pair=qualify_pair,
        verify_source=verify_source, verify_guide=verify_guide)
    ui = SetupApplication(session, first_run=first_run, version=version,
        endpoint_urls=endpoint_urls, restart_notice=restart_notice,
        terminal_input=terminal_input, terminal_output=terminal_output, others=others is not None, provider=provider, fresh=fresh,
        entry=entry, at=at, unread=unread)
    result = ui.run()
    if outcome is not None: outcome.update(saved=ui.saved, removed=ui.removed)
    if ui.again:
        others['again'] = True
        return result
    if ui.other:
        others.update(ui.other, added=ui.added)
        return result
    if ui.saved:
        output('✓ Configuration saved')
        output('Media Server URLs')
        for label, url in ui.urls: output(f'{label}: {url}')
        if ui.url_warning: output(ui.url_warning)
        if first_run and fresh is None and result is None: output('Configuration saved. XCstream not started.')
    elif result is None and fresh is None and not provider:
        output('Setup closed.' + ('' if at and at.get('saved') else ' Nothing was saved.'))
    return result
