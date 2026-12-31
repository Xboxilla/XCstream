"""Untrusted GitHub release discovery data, never installation authorization.

An advertised package still requires independently rooted TUF verification.
This module does not download, execute, install, or modify configuration.
"""
from dataclasses import dataclass
from functools import total_ordering
import re

REPOSITORY = 'https://github.com/Xboxilla/XCstream'
TARGETS = frozenset(f'{os}-{arch}' for os in ('darwin', 'linux', 'windows')
                    for arch in ('arm64', 'amd64'))
_SEMVER = re.compile(r'v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
                     r'(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?'
                     r'(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?\Z')


@total_ordering
@dataclass(frozen=True, eq=False)
class Version:
    core: tuple[int, int, int]
    prerelease: tuple[str, ...]

    @classmethod
    def parse(cls, value):
        if not isinstance(value, str) or len(value) > 128:
            raise ValueError('Invalid release version')
        match = _SEMVER.fullmatch(value)
        if not match:
            raise ValueError('Invalid release version')
        pre = tuple(match[4].split('.')) if match[4] else ()
        if any(p.isdigit() and len(p) > 1 and p[0] == '0' for p in pre):
            raise ValueError('Invalid release version')
        return cls(tuple(int(match[i]) for i in (1, 2, 3)), pre)

    def __eq__(self, other):
        if not isinstance(other, Version): return NotImplemented
        return (self.core, self.prerelease) == (other.core, other.prerelease)

    def __lt__(self, other):
        if not isinstance(other, Version): return NotImplemented
        if self.core != other.core: return self.core < other.core
        if not self.prerelease: return False
        if not other.prerelease: return True
        for left, right in zip(self.prerelease, other.prerelease):
            if left == right: continue
            if left.isdigit() and right.isdigit(): return int(left) < int(right)
            if left.isdigit() != right.isdigit(): return left.isdigit()
            return left < right
        return len(self.prerelease) < len(other.prerelease)


def native_target(system, machine):
    os_name = {'Darwin': 'darwin', 'Linux': 'linux', 'Windows': 'windows'}.get(system)
    arch = {'arm64': 'arm64', 'aarch64': 'arm64', 'x86_64': 'amd64', 'amd64': 'amd64'}.get(machine.lower())
    target = f'{os_name}-{arch}'
    return target if target in TARGETS else None


@dataclass(frozen=True)
class AdvertisedRelease:
    tag: str
    target: str
    page_url: str
    package_name: str
    package_url: str
    size: int


def select_release(releases, installed, target):
    """Select semantic newest compatible announcement; no trust implied.

    Fail closed on malformed records and duplicate package names. Do not use
    GitHub's /latest endpoint, which omits beta prereleases.
    """
    current = Version.parse(installed)
    if target not in TARGETS or not isinstance(releases, list): return None
    choices = []
    for release in releases:
        if not isinstance(release, dict) or release.get('draft') is not False: continue
        tag = release.get('tag_name')
        try: version = Version.parse(tag)
        except ValueError: continue
        if version <= current: continue
        if not tag.startswith('v'): continue
        page = f'{REPOSITORY}/releases/tag/{tag}'
        if release.get('html_url') != page: continue
        name = f'XCstream-{tag[1:]}-{target}.zip'
        url = f'{REPOSITORY}/releases/download/{tag}/{name}'
        assets = release.get('assets')
        if not isinstance(assets, list): continue
        matched = [a for a in assets if isinstance(a, dict) and a.get('name') == name]
        if len(matched) != 1: continue
        asset = matched[0]
        size = asset.get('size')
        if (asset.get('state') != 'uploaded' or type(size) is not int or size <= 0
                or asset.get('browser_download_url') != url): continue
        choices.append((version, AdvertisedRelease(tag, target, page, name, url, size)))
    if not choices: return None
    # A duplicate highest semantic version is ambiguous (including build tags).
    latest = max(v for v, _ in choices)
    winners = [r for v, r in choices if v == latest]
    return winners[0] if len(winners) == 1 else None
