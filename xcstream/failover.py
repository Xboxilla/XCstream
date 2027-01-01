"""Opt-in routing. The engine alone decides when a producer has failed."""
from collections import Counter
from dataclasses import replace
from pathlib import Path
import re
import tempfile
import threading
import unicodedata

from .direct import _media_uri
from .input_sources import (checked_url, check_input_cancelled, is_url,
                            resolve_input, live_source, validate_xtream, catalog_advisory)

MAX_BACKUPS = 5
# Release guard: concurrent Dispatcharr switches can exceed provider capacity.
# Keep stored settings intact; ordinary Direct does not require this integration.
DISPATCHARR_AVAILABLE = False
XC_FIELDS = ('xtream_server', 'xtream_username', 'xtream_password')


def backup_config(cfg, spec):
    """Project only this backup's fields into the existing Source pipeline."""
    mode = 'xtream' if spec.get('xtream_server') else 'm3u' if spec.get('playlist') else 'none'
    return replace(cfg, standard_m3u_enabled=True, live_source=mode, coaxial='', coaxial_provider='',
                   m3u_path=spec.get('playlist', ''), epg_source='none', xtream_epg_enabled=False,
                   **{key: spec.get(key, '') for key in XC_FIELDS})


def source_fields(cfg):
    if live_source(cfg) == 'xtream':
        return {key: getattr(cfg, key) for key in XC_FIELDS}
    return {'playlist': cfg.m3u_path}


def source_identity(cfg):
    if live_source(cfg) == 'xtream':
        return ('xtream', cfg.xtream_server.rstrip('/'), cfg.xtream_username, cfg.xtream_password)
    if live_source(cfg) == 'm3u':
        return ('m3u', cfg.m3u_path)


def duplicate_notice(cfg, trial, index=None):
    key = source_identity(trial)
    if key is None:
        return ''
    if index is not None and key == source_identity(cfg):
        return 'Already configured as the primary source.'
    if any(i != index and key == source_identity(backup_config(cfg, spec))
           for i, spec in enumerate(cfg.native_backups)):
        return 'Already configured as a backup source.'
    return ''


def _normalize(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def check_name(name, others):
    if (not isinstance(name, str) or not name.strip() or not name.isprintable()
            or '://' in name or len(name) > 48):
        raise ValueError('Enter a backup name (1–48 characters).')
    if any(_normalize(name) == _normalize(s['pool']) for s in others):
        raise ValueError('Enter a unique name for the backup source.')


def active(cfg):
    method = getattr(cfg, 'failover_method', '')
    if method == 'native' and cfg.native_backups and (
            cfg.standard_m3u_enabled or cfg.hdhomerun_enabled) and live_source(cfg) != 'none':
        return 'XCstream'
    if DISPATCHARR_AVAILABLE and method == 'dispatcharr' and cfg.direct_enabled and cfg.dispatcharr_url and cfg.dispatcharr_token:
        return 'Dispatcharr'
    return 'Not Configured'


def validate(cfg):
    if cfg.failover_method not in ('', 'native', 'dispatcharr'):
        raise ValueError('Invalid failover method.')
    if DISPATCHARR_AVAILABLE and cfg.failover_method == 'dispatcharr':
        if not cfg.dispatcharr_url or not cfg.dispatcharr_token:
            raise ValueError('Configure Dispatcharr URL and API Token.')
        check_endpoint(cfg.dispatcharr_url, cfg.dispatcharr_token)
    if cfg.failover_method != 'native':
        return
    if not 1 <= len(cfg.native_backups) <= MAX_BACKUPS:
        raise ValueError('Configure one to five backup sources.')
    for i, spec in enumerate(cfg.native_backups):
        if not isinstance(spec, dict):
            raise ValueError('Invalid backup provider.')
        check_name(spec.get('pool'), cfg.native_backups[:i])
        if type(spec.get('limit')) is not int or spec['limit'] < 1:
            raise ValueError('Enter a positive connection limit.')
        if any(not isinstance(spec.get(k, ''), str) for k in ('playlist', *XC_FIELDS)):
            raise ValueError('Invalid backup source.')
        trial = backup_config(cfg, spec)
        if trial.live_source == 'xtream':
            validate_xtream(trial)
        elif is_url(trial.m3u_path):
            checked_url(trial.m3u_path)
        elif not Path(trial.m3u_path).is_absolute():
            raise ValueError('Use an absolute backup playlist path.')


def check_dispatch_url(url):
    parsed = checked_url(url)
    if parsed.query or parsed.username is not None:
        raise ValueError('Enter the Dispatcharr base URL without credentials or parameters.')


def check_endpoint(url, token):
    check_dispatch_url(url)
    if not token or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
        raise ValueError('Enter a valid API token.')


# Normalize presentation differences, not feed identity. In particular never
# discard country prefixes, places, languages, channel numbers or "+1".
_QUALITY = re.compile(
    r'(?:\s+(?:[|/-]\s*)?[\[(]?(?:sd|hd|fhd|uhd|4k|8k|720p|1080[pi]|2160p|hevc|h\.?26[45])[\])]?)'
    r'+$')
_FEED_FIELDS = ('tvg-country', 'tvg-language', 'tvg-region', 'tvg-shift')


def _channel(row):
    attrs = row.get('raw_attrs', {})
    name = _normalize(row.get('name') or attrs.get('tvg-name', ''))
    if not name or (name.isdecimal() and attrs.get('tvg-chno', '').startswith('xc-')):
        return None
    name = _QUALITY.sub('', name)
    guide = _normalize(row.get('tvg_id') or '')
    fields = tuple(_normalize(attrs.get(k, '')) for k in _FEED_FIELDS)
    # Some playlists put the regional or language variant only in tvg-name.
    alias = _QUALITY.sub('', _normalize(attrs.get('tvg-name', '')))
    return name, guide, fields + (alias,)


def read_backup(path, parse):
    """Validate individual URLs, retaining all usable rows for association."""
    issues = Counter()
    channels = {}
    for row in parse(str(path), issues=issues).values():
        check_input_cancelled()
        identity = _channel(row)
        try:
            url = _media_uri(row['url'])
        except ValueError:
            issues['invalid'] += 1
            continue
        if identity is None:
            issues['unnamed'] += 1
            continue
        if identity in channels:
            if channels[identity] == url:
                issues['duplicate'] += 1
            else:
                # Neither file order nor an arbitrary stream ID breaks a tie.
                channels[identity] = None
                issues['ambiguous'] += 1
        else:
            channels[identity] = url
    if not channels:
        raise ValueError('The selected source contains no usable Live TV channels.')
    return channels, issues


def _fetch_backup(trial, parse):
    diagnostics = {}
    result = None

    def read(file):
        nonlocal result
        result = read_backup(file, parse)

    with tempfile.TemporaryDirectory(prefix='xcstream-backup-') as tmp:
        file = resolve_input(trial, 'm3u', tmp, read, verification=True, diagnostics=diagnostics)
        if result is None:
            read(file)
    channels, issues = result
    return channels, diagnostics.get('catalog_counts', (0, 0, 0)), issues


def _unique(index, key, value):
    if key in index:
        index[key] = None
    else:
        index[key] = value


def _associate(primary, channels):
    """Index once at refresh. Ambiguous names require a unique shared guide ID."""
    names, ids = {}, {}
    for identity in channels:
        name, guide, _ = identity
        _unique(names, name, identity)
        if guide:
            _unique(ids, (name, guide), identity)
    matches = {}
    conflicts = 0
    for key, (identity, repeated) in primary.items():
        name, guide, fields = identity
        if name not in names:
            continue
        other = names[name]
        if repeated or other is None:
            other = ids.get((name, guide))
        if other is not None:
            _, other_guide, other_fields = other
            if (channels[other] and not (guide and other_guide and guide != other_guide)
                    and not any(a and b and a != b for a, b in zip(fields, other_fields))):
                matches[key] = channels[other]
                continue
        conflicts += 1
    return matches, conflicts


def _primary_index(lineup):
    rows = {key: identity for key, row in lineup.items() if (identity := _channel(row))}
    names = Counter(identity[0] for identity in rows.values())
    ids = Counter(identity[:2] for identity in rows.values())
    primary = {key: (identity, names[identity[0]] > 1) for key, identity in rows.items()
               if ids[identity[:2]] == 1}
    return primary, {'ambiguous': len(rows) - len(primary), 'unnamed': len(lineup) - len(rows)}


def issue_summary(issues, conflicts=0):
    # Entry issues and unsuccessful primary-channel matches are separate counts.
    parts = [f'{count} {kind}' for kind, count in sorted(issues.items()) if count]
    details = []
    if parts:
        counts = ', '.join(parts[:-1]) + ' and ' + parts[-1] if len(parts) > 1 else parts[0]
        noun = 'entry' if sum(issues.values()) == 1 else 'entries'
        details.append(f'Skipped {counts} channel {noun}')
    if conflicts:
        details.append(f"{conflicts} ambiguous/conflicting {'match' if conflicts == 1 else 'matches'}")
    return '; '.join(details) + '.' if details else ''


class NativePool:
    """One slot per active native producer. No I/O under the allocation lock."""
    def __init__(self, cfg):
        validate(cfg)
        self.lock = threading.Lock()
        self.used = Counter()
        self.limits = {'primary': cfg.available_tuners}
        self.backup_names = {i: spec['pool'] for i, spec in enumerate(cfg.native_backups)}
        self.providers = []
        self.primary = {}
        self.catalogs = {}
        self.notices = {}
        self.last_backup_counts = {}
        # Exact duplicates are informational. Never fetch or charge the same
        # source twice under different labels.
        self.sources = []
        seen = {source_identity(cfg)}
        for i, spec in enumerate(cfg.native_backups):
            trial = backup_config(cfg, spec)
            identity = source_identity(trial)
            if identity not in seen:
                seen.add(identity)
                self.sources.append((i, trial))
                self.limits[i] = spec['limit']

    def _report(self, key, notice, warn):
        if notice and self.notices.get(key) != notice:
            warn(notice)
        self.notices[key] = notice

    def refresh(self, lineup, parse, warn, *, backup_warning=None):
        primary, primary_issues = _primary_index(lineup)
        self._report('primary', issue_summary(primary_issues).removesuffix('.'), warn)
        providers = []
        for i, trial in self.sources:
            label = f"Backup {trial.native_backups[i]['pool']}"
            try:
                self.catalogs[i] = _fetch_backup(trial, parse)
            except (ValueError, OSError, TypeError, KeyError):
                check_input_cancelled()
                state = 'keeping previous channels' if i in self.catalogs else 'no backup channels'
                self._report(i, f'{label} unavailable — {state}', warn)
                if i not in self.catalogs:
                    continue
                fresh = False
            else:
                fresh = True
            channels, catalog_counts, issues = self.catalogs[i]
            matches, conflicts = _associate(primary, channels)
            if fresh:
                details = [catalog_advisory(catalog_counts), issue_summary(issues, conflicts).removesuffix('.')]
                no_matches = bool(primary and not matches)
                if no_matches:
                    details.append('no matching channels')
                message = '; '.join(filter(None, details))
                # An availability warning changes the disk message, not the last
                # successful findings. A clean refresh rearms the display.
                counts = (catalog_counts, issues, conflicts)
                previous, was_unmatched = self.last_backup_counts.get(i, (None, False))
                notice = f'{label}: {message}' if message else ''
                recent = notice
                if counts == previous:
                    recent = f'{label}: no matching channels' if no_matches and not was_unmatched else ''

                def report(text):
                    if backup_warning is not None:
                        backup_warning(text, recent)
                    elif recent:
                        warn(recent)

                self._report(i, notice, report)
                self.last_backup_counts[i] = (counts, no_matches)
            providers.append((i, matches))
        with self.lock:
            self.primary, self.providers = lineup, providers

    def admit(self, key, entry):
        with self.lock:
            route = NativeRoute(self, key, entry)
            if not route._take():
                raise ValueError('Provider capacity exhausted.')
            return route


class NativeRoute:
    """Frozen channel alternatives. Called only by the current session owner."""
    def __init__(self, pool, key, entry):
        self.pool, self.key = pool, key
        self.options = [('primary', entry['url'])]
        self.pending = entry
        self.position = -1
        self.held = False

    @property
    def url(self):
        return self.options[self.position][1]

    @property
    def backup_name(self):
        return self.pool.backup_names.get(self.options[self.position][0], '')

    def _take(self):
        # Allow a tune during startup to pick up its first published index.
        # Never attach a reused watch key belonging to a different channel.
        if self.pending is not None and self.pool.primary.get(self.key) == self.pending:
            seen = {self.pending['url']}
            for slot, mapping in self.pool.providers:
                url = mapping.get(self.key)
                if url and url not in seen:
                    self.options.append((slot, url))
                    seen.add(url)
            self.pending = None
        for step in range(1, len(self.options)+1):
            i = (self.position + step) % len(self.options)
            name = self.options[i][0]
            if self.pool.used[name] < self.pool.limits[name]:
                self.pool.used[name] += 1
                self.position, self.held = i, True
                return True
        return False

    def take_next(self):
        with self.pool.lock:
            return self.held or self._take()

    def release(self):
        with self.pool.lock:
            if self.held:
                self.pool.used[self.options[self.position][0]] -= 1
                self.held = False
