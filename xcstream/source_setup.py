"""Shared source/guide/interface labels and compatibility; no runtime ownership."""
from xcstream import coaxial
from xcstream.input_sources import validate_xtream, live_source, has_guide, is_url


def needs_lineup(cfg):
    return cfg.standard_m3u_enabled or cfg.hdhomerun_enabled


def live_label(cfg):
    try: selected = live_source(cfg)
    except ValueError: return 'Not Configured'
    if selected == 'm3u': return 'URL' if is_url(cfg.m3u_path) else 'File'
    if coaxial.used(cfg): return 'Coaxial'
    return 'Xtream Codes' if selected == 'xtream' else 'Not Configured'


def guide_label(cfg):
    if not has_guide(cfg): return 'None'
    if cfg.epg_source == 'xtream': return 'Xtream Codes'
    if cfg.xmltv_path: return 'URL' if is_url(cfg.xmltv_path) else 'File'
    return 'Xtream Codes'


def guide_shown(cfg):
    """The name of the guide on the screen. The provider's comes the way its channels do."""
    label = guide_label(cfg)
    return 'Coaxial' if label == 'Xtream Codes' and cfg.coaxial else label


def provider_guide_compatible(cfg):
    try:
        if not needs_lineup(cfg) or live_source(cfg) != 'xtream' or not cfg.xtream_server: return False
        validate_xtream(cfg)
        return True
    except ValueError: return False


def interface_label(cfg, *, compact=False):
    from .failover import active
    labels = [label for label, enabled in zip(('M3U', 'Direct', 'HDHomeRun'), (
        cfg.standard_m3u_enabled, cfg.direct_enabled, cfg.hdhomerun_enabled)) if enabled]
    method = active(cfg)
    if method != 'Not Configured':
        labels.append('Failover' if method == 'XCstream' else method)
    return ' · '.join(labels) or 'None'


def source_key(cfg):
    return (live_source(cfg), cfg.m3u_path, cfg.xtream_server, cfg.xtream_username, cfg.xtream_password)


def source_status(cfg, verification):
    try: return verification.get(source_key(cfg), '')
    except ValueError: return ''


def same_source_configuration(current, saved):
    """Compare the active Source, excluding dormant inputs and Guide settings."""
    try: current, saved = source_key(current), source_key(saved)
    except ValueError: return False
    fields = (0, 1) if current[0] == 'm3u' else (0, 2, 3, 4)
    return all(current[i] == saved[i] for i in fields)


