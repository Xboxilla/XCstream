"""Canonical Direct names preserve the existing config and endpoint contract."""
import ast
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from test_acquisition_recent_events import M


class DirectNames(unittest.TestCase):
    def test_json_migration_canonical_precedence_and_canonical_only_save(self):
        for data, expected in (({'kms_direct_enabled':True},True),
                ({'kms_direct_enabled':True,'direct_enabled':False},False),
                ({'kms_direct_enabled':False,'direct_enabled':True},True)):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/'test.json'; path.write_text(json.dumps(data))
                cfg=M['Config'].load(str(path),environment=False)
                self.assertEqual(cfg.direct_enabled,expected)
                cfg.write_to(path,preserve_unknown=True)
                saved=json.loads(path.read_text())
                self.assertNotIn('kms_direct_enabled',saved)
                self.assertEqual(saved['direct_enabled'],expected)

    def test_environment_compatibility_and_explicit_canonical_precedence(self):
        cases=[({}, {'XC_KMS_DIRECT_ENABLED':'true'},True),
               ({}, {'XC_KMS_DIRECT_ENABLED':'true','XC_DIRECT_ENABLED':'false'},False),
               ({'direct_enabled':False},{'XC_KMS_DIRECT_ENABLED':'true'},False),
               ({'kms_direct_enabled':False},{'XC_DIRECT_ENABLED':'true'},True)]
        for data,env,expected in cases:
            with self.subTest(env=env),tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,env,clear=True):
                path=Path(tmp)/'test.json';path.write_text(json.dumps(data))
                cfg=M['Config'].load(str(path),strict=True)
                self.assertEqual(cfg.direct_enabled,expected)

    def test_legacy_direct_only_config_remains_without_required_lineup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'test.json';path.write_text('{"kms_direct_enabled":true}')
            cfg=M['Config'].load(str(path),environment=False)
            self.assertTrue(cfg.direct_enabled);self.assertFalse(cfg.standard_m3u_enabled)
            from xcstream.input_sources import validate_sources
            validate_sources(cfg)

    def test_direct_headers_and_identity_unchanged_except_default_display_name(self):
        from email.message import Message
        from xcstream.direct import source_from_headers
        import hashlib
        h=Message();url='https://example.invalid/stream.ts?token=synthetic'
        h['XCstream-Source']=url;h['XCstream-XMLTV-ID']='channel.1'
        source=source_from_headers(h)
        self.assertEqual(source.source_id,'direct-'+hashlib.sha256(url.encode()).hexdigest())
        self.assertEqual(source.url,url);self.assertEqual(source.xmltv_id,'channel.1')
        self.assertEqual(source.name,'Direct Stream')


if __name__=='__main__':unittest.main()
