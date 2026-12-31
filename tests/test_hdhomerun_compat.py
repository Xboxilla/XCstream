from __future__ import annotations

import json
import runpy
import tempfile
import threading
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import Mock, patch

from xcstream.hdhomerun import HDHomeRunProjection, HDHomeRunIdentityError


def _channel(
    name: str,
    url: str,
    *,
    tvg_id: str = "",
    guide_number: str = "",
) -> dict[str, object]:
    attrs: dict[str, str] = {}
    if tvg_id:
        attrs["tvg-id"] = tvg_id
    if guide_number:
        attrs["tvg-chno"] = guide_number
    return {
        "name": name,
        "url": url,
        "tvg_id": tvg_id,
        "raw_attrs": attrs,
    }


class HDHomeRunProjectionTests(unittest.TestCase):
    def test_write_failure_preserves_publication_and_retry_persists(self):
        p=HDHomeRunProjection()
        initial={'a':_channel('Alpha','https://example.test/a',tvg_id='alpha')}
        before=p.reconcile(initial,self.state_path);device=p.device_id();disk=self.state_path.read_bytes()
        changed={**initial,'b':_channel('Beta','https://example.test/b',tvg_id='beta')}
        with patch.object(p,'_write',side_effect=OSError('disk full')) as write:
            for _ in range(2):
                with self.assertRaises(HDHomeRunIdentityError):p.reconcile(changed,self.state_path)
                self.assertEqual(p.channels(),before);self.assertEqual(p.device_id(),device)
                self.assertEqual(self.state_path.read_bytes(),disk)
            self.assertEqual(write.call_count,2)
        after=p.reconcile(changed,self.state_path)
        restarted=HDHomeRunProjection()
        self.assertEqual(restarted.reconcile(changed,self.state_path),after)
        self.assertEqual(restarted.device_id(),device)

    def test_initial_write_failure_never_advertises_ephemeral_identity(self):
        p=HDHomeRunProjection()
        with patch.object(p,'_write',side_effect=OSError('denied')):
            with self.assertRaises(HDHomeRunIdentityError):p.reconcile({'a':_channel('A','http://example.test/a')},self.state_path)
        self.assertEqual(p.device_id(),'');self.assertEqual(p.channels(),())

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.temp.name) / "hdhomerun-identities.json"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_restart_and_m3u_reorder_preserve_guide_numbers(self) -> None:
        first = OrderedDict(
            (
                ("fallback-1", _channel("News", "https://example.test/news")),
                ("fallback-2", _channel("Sports", "https://example.test/sports")),
            )
        )
        projection = HDHomeRunProjection()
        before = {item.guide_name: item.guide_number for item in projection.reconcile(first, self.state_path)}

        restarted = HDHomeRunProjection()
        reordered = OrderedDict(reversed(tuple(first.items())))
        after = {
            item.guide_name: item.guide_number
            for item in restarted.reconcile(reordered, self.state_path)
        }
        self.assertEqual(after, before)
        self.assertEqual(restarted.device_id(), projection.device_id())

    def test_rename_and_later_source_url_change_retain_identity(self) -> None:
        projection = HDHomeRunProjection()
        original = {
            "1": _channel("Movie Channel", "https://example.test/old-token")
        }
        guide = projection.reconcile(original, self.state_path)[0].guide_number

        renamed = {
            "9": _channel("Cinema Channel", "https://example.test/old-token")
        }
        self.assertEqual(
            projection.reconcile(renamed, self.state_path)[0].guide_number,
            guide,
        )
        changed_url = {
            "4": _channel("Cinema Channel", "https://example.test/new-token")
        }
        self.assertEqual(
            projection.reconcile(changed_url, self.state_path)[0].guide_number,
            guide,
        )

    def test_add_remove_and_readd_reconcile_without_reusing_identity(self) -> None:
        projection = HDHomeRunProjection()
        initial = {
            "a": _channel("Alpha", "https://example.test/a", tvg_id="alpha"),
            "b": _channel("Beta", "https://example.test/b", tvg_id="beta"),
        }
        first = {item.channel_id: item.guide_number for item in projection.reconcile(initial, self.state_path)}
        changed = {
            "a": initial["a"],
            "c": _channel("Gamma", "https://example.test/c", tvg_id="gamma"),
        }
        current = {item.channel_id: item.guide_number for item in projection.reconcile(changed, self.state_path)}
        self.assertEqual(current["a"], first["a"])
        self.assertNotIn(first["b"], current.values())
        self.assertIsNone(projection.resolve(first["b"]))

        readded = dict(changed)
        readded["b-new-id"] = initial["b"]
        final = {item.channel_id: item.guide_number for item in projection.reconcile(readded, self.state_path)}
        self.assertEqual(final["b-new-id"], first["b"])

    def test_source_urls_are_not_persisted_in_identity_ledger(self) -> None:
        secret_url = "https://user:secret@example.test/live?token=private"
        projection = HDHomeRunProjection()
        projection.reconcile({"x": _channel("Private", secret_url)}, self.state_path)
        payload = self.state_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_url, payload)
        self.assertNotIn("secret", payload)
        self.assertNotIn("token", payload)

    def test_concurrent_refresh_is_atomic_and_deduplicated(self) -> None:
        projection = HDHomeRunProjection()
        lineups = [
            OrderedDict(
                (
                    (
                        f"channel-{index}",
                        _channel(
                            f"Channel {index}",
                            f"https://example.test/{generation}/{index}",
                            tvg_id=f"stable-{index}",
                        ),
                    )
                    for index in (range(20) if generation % 2 else reversed(range(20)))
                )
            )
            for generation in range(8)
        ]
        failures: list[BaseException] = []

        def refresh(lineup: OrderedDict[str, dict[str, object]]) -> None:
            try:
                projection.reconcile(lineup, self.state_path)
            except BaseException as exc:  # pragma: no cover - asserted below
                failures.append(exc)

        threads = [threading.Thread(target=refresh, args=(lineup,)) for lineup in lineups]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)

        self.assertFalse(failures)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        channels = projection.channels()
        self.assertEqual(len(channels), 20)
        self.assertEqual(len({item.guide_number for item in channels}), 20)
        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(persisted["identities"]), 20)

    def test_lineup_payload_uses_current_projection_only(self) -> None:
        projection = HDHomeRunProjection()
        projection.reconcile(
            {
                "seven": _channel(
                    "Seven", "https://example.test/seven",
                    tvg_id="seven", guide_number="7.1",
                )
            },
            self.state_path,
        )
        self.assertEqual(
            projection.lineup_payload("http://192.0.2.2:5004"),
            [{
                "GuideNumber": "7.1",
                "GuideName": "Seven",
                "URL": "http://192.0.2.2:5004/auto/v7.1",
            }],
        )


class HDHomeRunHTTPIntegrationTests(unittest.TestCase):
    def test_projection_wrapper_keeps_published_lineup_on_failure(self):
        before=self.projection.channels()
        with patch.object(self.projection,'reconcile',side_effect=HDHomeRunIdentityError('disk failure')), \
                patch.dict(self.handler_globals,log=Mock()):
            self.module['_refresh_hdhomerun_projection'](self.lineup)
        self.assertEqual(self.projection.channels(),before)

    def test_ipv6_advertisement_is_bracketed(self):
        with patch.dict(self.handler_globals,get_public_host=lambda:'2001:db8::1'):
            self.assertEqual(self.Handler._hdhomerun_base_url(),'http://[2001:db8::1]:5004')

    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(str(entry), run_name="xcstream_hdhomerun_test")
        cls.Config = cls.module["Config"]
        cls.Handler = cls.module["XCstreamProxyHandler"]
        cls.handler_globals = cls.Handler._handle_hdhomerun.__globals__

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.projection = HDHomeRunProjection()
        self.lineup = {
            "nbc": _channel(
                "NBC 7", "https://example.test/nbc",
                tvg_id="nbc-seven", guide_number="7",
            )
        }
        self.projection.reconcile(
            self.lineup,
            Path(self.temp.name) / "identities.json",
        )
        self.config = self.Config(
            hdhomerun_enabled=True,
            server_host="192.0.2.8",
            m3u_host="192.0.2.8",
            proxy_port=5004,
            available_tuners=5,
        )
        self.handler = object.__new__(self.Handler)
        self.handler.command = "GET"
        self.handler.path = "/discover.json"
        self.handler.client_address = ("192.0.2.20", 12345)
        self.handler._send_plain = Mock()
        self.handler._send_hdhomerun_payload = Mock()
        self.handler._handle_stream = Mock()
        self.globals_patch = patch.dict(
            self.handler_globals,
            {
                "CFG": self.config,
                "UPSTREAM_LINEUP": self.lineup,
                "_HDHOMERUN_PROJECTION": self.projection,
            },
        )
        self.globals_patch.start()

    def tearDown(self) -> None:
        self.globals_patch.stop()
        self.temp.cleanup()


    def test_disabled_adapter_exposes_none_of_its_http_surface(self) -> None:
        self.config.hdhomerun_enabled = False
        for path in (
            "/discover.json", "/lineup_status.json", "/lineup.json",
            "/device.xml", "/auto/v7",
        ):
            with self.subTest(path=path):
                self.handler._send_plain.reset_mock()
                self.Handler._handle_hdhomerun(self.handler, path)
                self.handler._send_plain.assert_called_once_with(404, b"Not found")
                self.handler._send_hdhomerun_payload.assert_not_called()

    def test_discovery_and_lineup_project_current_xcstream_state(self) -> None:
        self.Handler._handle_hdhomerun(self.handler, "/discover.json")
        code, payload, content_type = self.handler._send_hdhomerun_payload.call_args.args
        self.assertEqual(code, 200)
        self.assertEqual(content_type, "application/json; charset=utf-8")
        self.assertEqual(payload["TunerCount"], 5)
        self.assertEqual(payload["BaseURL"], "http://192.0.2.8:5004")
        self.assertEqual(payload["LineupURL"], "http://192.0.2.8:5004/lineup.json")
        self.assertEqual(payload["FirmwareVersion"], self.module["VERSION"])

        self.handler._send_hdhomerun_payload.reset_mock()
        self.Handler._handle_hdhomerun(self.handler, "/lineup.json")
        payload = self.handler._send_hdhomerun_payload.call_args.args[1]
        self.assertEqual(payload[0]["GuideNumber"], "7")
        self.assertEqual(payload[0]["GuideName"], "NBC 7")
        self.assertEqual(payload[0]["URL"], "http://192.0.2.8:5004/auto/v7")

    def test_status_and_device_xml_are_exposed_by_the_same_optional_adapter(self) -> None:
        self.Handler._handle_hdhomerun(self.handler, "/lineup_status.json")
        payload = self.handler._send_hdhomerun_payload.call_args.args[1]
        self.assertEqual(payload["ScanInProgress"], 0)
        self.assertEqual(payload["ScanPossible"], 0)

        self.handler._send_hdhomerun_payload.reset_mock()
        self.Handler._handle_hdhomerun(self.handler, "/device.xml")
        code, payload, content_type = self.handler._send_hdhomerun_payload.call_args.args
        self.assertEqual(code, 200)
        self.assertEqual(content_type, "application/xml; charset=utf-8")
        self.assertIn("XCstream HDHomeRun compatibility", payload)
        self.assertIn(self.projection.device_id(), payload)

    def test_current_auto_channel_enters_normal_stream_admission_once(self) -> None:
        self.Handler._handle_hdhomerun(self.handler, "/auto/v7")
        self.handler._handle_stream.assert_called_once_with(
            "/watch/nbc",
            expected_hdhr_guide="7",
        )

    def test_removed_auto_channel_fails_before_normal_stream_admission(self) -> None:
        self.handler_globals["UPSTREAM_LINEUP"] = {}
        self.Handler._handle_hdhomerun(self.handler, "/auto/v7")
        self.handler._send_plain.assert_called_once_with(404, b"CHANNEL NOT FOUND")
        self.handler._handle_stream.assert_not_called()

    def test_head_auto_channel_does_not_consume_a_tuner(self) -> None:
        self.handler.command = "HEAD"
        self.handler.send_response = Mock()
        self.handler.send_header = Mock()
        self.handler.end_headers = Mock()
        self.Handler._handle_hdhomerun(self.handler, "/auto/v7")
        self.handler.send_response.assert_called_once_with(200)
        self.handler._handle_stream.assert_not_called()


if __name__ == "__main__":
    unittest.main()
