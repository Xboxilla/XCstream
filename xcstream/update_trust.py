"""Presentation data derived only after the TUF client verifies metadata."""
from dataclasses import dataclass
import re
import unicodedata
from xcstream.update_catalog import AdvertisedRelease


@dataclass(frozen=True)
class VerifiedRelease:
    advertised: AdvertisedRelease
    highlights: tuple[str, ...]
    sha256: str = ''


def verified_release(updater, advertised):
    """The caller must bootstrap Updater with the embedded owner-approved root.

    Never fall back to unsigned GitHub descriptions if refresh fails. Package
    download/hash verification and installation are separate, later gates.
    """
    updater.refresh()
    target = updater.get_targetinfo(advertised.package_name)
    if target is None or target.length != advertised.size:
        raise ValueError('Release package metadata mismatch')
    digest = target.hashes.get('sha256', '')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('Release package requires a signed SHA256 digest')
    custom = target.unrecognized_fields.get('custom', {})
    if (not isinstance(custom, dict) or custom.get('version') != advertised.tag
            or custom.get('target') != advertised.target):
        raise ValueError('Release version or platform mismatch')
    highlights = custom.get('highlights', [])
    if not isinstance(highlights, list): raise ValueError('Invalid release highlights')
    result = []
    for text in highlights[:5]:
        if (not isinstance(text, str) or not text.strip() or len(text) > 160
                or any(unicodedata.category(c).startswith('C') for c in text)):
            raise ValueError('Invalid release highlights')
        result.append(text.strip())
    return VerifiedRelease(advertised, tuple(result), digest)
