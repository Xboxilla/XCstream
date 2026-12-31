"""Persistent supporting assets, independent of temporary tuner ring storage."""
import os
from pathlib import Path
import sys
import tempfile


def application_data_dir(*, platform=None, environ=None, home=None):
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else Path(home)
    if platform == 'darwin':
        return home / 'Library' / 'Application Support' / 'XCstream'
    if platform == 'win32':
        base = Path(environ.get('LOCALAPPDATA') or home / 'AppData' / 'Local')
    else:
        xdg = environ.get('XDG_DATA_HOME', '')
        base = Path(xdg) if xdg and Path(xdg).is_absolute() else home / '.local' / 'share'
    return base / 'XCstream'


def prepare_application_data(buffer_dir, *, source_paths=()):
    root = application_data_dir().resolve()
    if root.is_relative_to(Path(buffer_dir).resolve()):
        raise ValueError('Application data must be outside tuner buffer storage')
    generated = {(root / 'XCstream.m3u').resolve(), (root / 'XCstream.xml').resolve()}
    if any(value and Path(value).expanduser().resolve() in generated for value in source_paths):
        raise ValueError('Provider input must not be a generated publication destination')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Fail before media admission rather than discovering a read-only location
    # during publication. Never fall back to the tuner directory.
    with tempfile.TemporaryFile(dir=root):
        pass
    return root
