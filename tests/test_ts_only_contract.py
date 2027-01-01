"""MPEG-TS simplification: migration and protected production boundaries."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xcstream.setup import config_display_name

ROOT = Path(__file__).resolve().parents[1]


class TSOnlyContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entry = ROOT / "xcstream_main.py"
        cls.module = runpy.run_path(str(cls.entry), run_name="ts_only_contract")
        cls.Config = cls.module["Config"]

    def test_fresh_defaults_and_blank_user_resources(self):
        cfg = self.Config()
        for key in ("m3u_path", "xmltv_path", "upstream_user_agent",
                    "buffer_dir", "log_file"):
            self.assertEqual(getattr(cfg, key), "", key)
        self.assertEqual(cfg.ffmpeg_path, "")
        self.assertEqual(cfg.ffprobe_path, "")
        self.assertEqual(cfg.output_format, "ts")
        self.assertFalse(hasattr(cfg, "audio_codec"))
        self.assertFalse(cfg.transcode_enabled)
        self.assertFalse(cfg.use_ramdisk)
        self.assertEqual(cfg.hud_recent_events_rows, 11)
        self.assertEqual(cfg.web_recent_events_rows, 21)

    def test_retired_output_migration_preserves_unrelated_and_unknown_values(self):
        for mode in ("hls", "dash", "auto", "ts"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "XCstream.json"
                path.write_text(json.dumps({
                    "output_format": mode, "enable_hls_companion": True,
                    "segment_duration": 7, "segment_list_size": 12,
                    "segment_extra_window": 9, "segment_lease_timeout_secs": 40,
                    "auto_dash_4k": True, "audio_codec": "ac3",
                    "transcode_enabled": True, "videotoolbox_quality": "best",
                    "buffer_dir": str(Path(directory) / "chosen-buffer"),
                    "hud_recent_events_rows": 4, "web_recent_events_rows": 15,
                    "future_private_setting": {"keep": True},
                }))
                with patch.dict(os.environ, {}, clear=True):
                    cfg = self.Config.load(str(path))
                self.assertEqual(cfg.output_format, "ts")
                self.assertFalse(cfg.transcode_enabled)
                self.assertEqual(cfg.hw_accel, "none")
                self.assertEqual((cfg.hud_recent_events_rows, cfg.web_recent_events_rows), (4, 15))
                cfg.write_to(path, preserve_unknown=True)
                saved = json.loads(path.read_text())
                self.assertEqual(saved["future_private_setting"], {"keep": True})
                self.assertEqual(Path(saved["buffer_dir"]), (Path(directory) / "chosen-buffer").resolve())
                for key in self.module["_RETIRED_OUTPUT_KEYS"]:
                    self.assertNotIn(key, saved)
                self.assertNotIn("audio_codec", saved)
                self.assertNotIn("audio_bitrate", saved)
                for key in self.module["_LEGACY_TRANSCODE_CONFIG_KEYS"]:
                    self.assertNotIn(key, saved)

    def test_automatic_buffer_is_runtime_only(self):
        cfg = self.Config()
        folder = "/private/tmp" if Path("/private/tmp").is_dir() else tempfile.gettempdir()
        self.assertEqual(cfg.runtime_buffer_dir, folder + "/xcstream_buffers")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "XCstream.json"
            cfg.write_to(path)
            self.assertEqual(json.loads(path.read_text())["buffer_dir"], "")
        self.assertEqual(cfg.buffer_dir, "")

    def test_explicit_buffer_is_created_and_verified_without_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            location = Path(directory) / "chosen-buffer"
            cfg = self.Config(buffer_dir=str(location))
            result = self.module["_prepare_disk_buffer"](cfg)
            self.assertEqual(result, location)
            self.assertTrue(location.is_dir())
            self.assertEqual(list(location.iterdir()), [])
            self.assertEqual(cfg.buffer_dir, str(location))
            bad = Path(directory) / "not-a-directory"
            bad.write_text("preserve")
            cfg.buffer_dir = str(bad)
            with self.assertRaisesRegex(ValueError, "Buffer Directory.*not-a-directory"):
                self.module["_prepare_disk_buffer"](cfg)
            self.assertEqual(bad.read_text(), "preserve")

    def test_ram_choice_does_not_replace_saved_disk_override(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = self.Config(use_ramdisk=True, buffer_dir=str(Path(directory) / "disk-choice"))
            path = Path(directory) / "XCstream.json"
            cfg.write_to(path)
            self.assertEqual(json.loads(path.read_text())["buffer_dir"], cfg.buffer_dir)


    def test_audio_output_contract_is_stream_copy_only(self):
        cfg = self.Config()
        settings = self.module["SessionSettings"].from_config(cfg, "ts")
        self.assertEqual(settings.audio_codec, "copy")
        self.assertEqual(settings.audio_bitrate, "128k")
        output = self.module["resolve_audio_output"]("ts", settings=settings)
        self.assertEqual(output.args, ["-c:a", "copy"])
        self.assertEqual(output.label, "Stream Copy")
        self.assertNotIn("-af", output.args)
        # Codec knowledge remains available only for synthetic continuity,
        # which cannot copy audio that it generates itself.
        slate = self.module["resolve_audio_output"](
            "ts", for_slate=True, observed_codec="aac", settings=settings,
        )
        self.assertEqual(slate.codec, "aac")
        self.assertFalse(slate.copied)

    def test_recent_event_row_defaults_and_legacy_fallbacks(self):
        normalize = self.module["_normalize_config"]
        for hud, web, expected in (
            (1, 5, (11, 21)),
            (10, 50, (10, 50)),
            (0, 4, (11, 21)),
            (11, 51, (11, 51)),
        ):
            with self.subTest(hud=hud, web=web):
                cfg = normalize(self.Config(
                    hud_recent_events_rows=hud,
                    web_recent_events_rows=web,
                ))
                self.assertEqual(
                    (cfg.hud_recent_events_rows, cfg.web_recent_events_rows),
                    expected,
                )

    def test_blank_log_directory_is_installation_relative_and_runtime_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dflt_log = self.module["_dflt_log"]
            with patch.dict(dflt_log.__globals__, {"_INSTALL_DIR": root,
                                                   "_SCRIPT_DIR": root / "updated-payload"}):
                cfg = self.Config(log_file="")
                self.assertEqual(
                    cfg.runtime_log_file,
                    str(root / "XCstream.log"),
                )
                target = root / "XCstream.json"
                cfg.write_to(target)
            self.assertEqual(json.loads(target.read_text())["log_file"], "")

    def test_final_diagnostics_surface_has_no_retired_switches(self):
        for retired in (
            "http_debug",
            "debug_ffmpeg_commands",
            "redact_sensitive_log_values",
            "validator_detail_logging",
            "analyzer_logging",
        ):
            self.assertNotIn(retired, vars(self.Config()))

    def test_startup_has_one_fixed_ready_slate_and_no_presentation_choice(self):
        source = self.entry.read_text(encoding="utf-8")
        self.assertIn("Default Slate READY → ", source)
        self.assertIn("_DEFAULT_SLATE_DESCRIPTIONS[c] for c in ('h264', 'hevc')", source)
        self.assertNotIn("Outage encoder → Software Slate", source)
        self.assertIn("Video → Pass-through", source)
        self.assertIn("Output → MPEG-TS", source)
        self.assertIn('f"Audio output → {_startup_audio_one.label}', source)
        self.assertNotIn("Outage presentation →", source)
        self.assertNotIn("CFG.outage_display", source)

    def test_mux_arguments_are_the_original_continuous_ts_recipe(self):
        self.assertEqual(self.module["Engine"]._mux_output_args(None, False),
                         ["-f", "mpegts", "-muxpreload", "0", "-muxdelay", "0",
                          "-flush_packets", "1", "pipe:1"])

    def test_segmented_http_surface_and_ledger_are_absent(self):
        handler = self.module["XCstreamProxyHandler"]
        for name in ("_handle_segmented", "_serve_segment_file", "_serve_dash_public_artifact"):
            self.assertFalse(hasattr(handler, name), name)
        tuner = self.module["TunerSession"]("T1", Path("/unused"))
        self.assertFalse(hasattr(tuner, "dash_session_manifest"))
        self.assertFalse(hasattr(tuner, "hls_session_playlist"))
        self.assertNotIn("SegmentLeaseManager", self.module)

    def test_ts_has_no_manifest_commit_callback_callers(self):
        tree = ast.parse(self.entry.read_text())
        callers = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Attribute) and n.func.attr == "_on_commit"]
        self.assertEqual(callers, [])

