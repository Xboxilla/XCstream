"""Frozen v0.9.13 observer oracle (verified against the protected development snapshot)."""
import hashlib
from pathlib import Path
import sys
import types

ROOT = Path(__file__).resolve().parents[1]

SHA256 = 'cd6dda0c174cd80f7749bed775f274ab0c1dc4c405c0834abc3b6c57cb916dca'
source = (ROOT/'tests/oracles/v0913-ts_coverage.py.txt').read_bytes()
if hashlib.sha256(source).hexdigest() != SHA256:
    raise RuntimeError('Protected observer oracle fingerprint mismatch')
baseline = types.ModuleType('_xcstream_cpu_baseline')
sys.modules[baseline.__name__] = baseline
exec(compile(source, '<protected v0.9.13 observer>', 'exec'), baseline.__dict__)
