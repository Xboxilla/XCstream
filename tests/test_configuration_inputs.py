from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xcstream.runtime import SessionSettings


class ConfigurationInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = runpy.run_path(str(Path(__file__).resolve().parents[1] / "xcstream_main.py"), run_name="configuration_inputs")
        cls.Config = cls.module["Config"]
        cls.g = cls.module["Config"].load.__globals__

    @staticmethod
    def tools_in(root):
        root.mkdir(parents=True, exist_ok=True)
        for name in ("ffmpeg", "ffprobe"):
            executable = root / name
            executable.write_text(f"#!/bin/sh\nprintf '{name} version 8.1.2\\n'\n")
            executable.chmod(0o755)
        return tuple(str(root / name) for name in ("ffmpeg", "ffprobe"))

    @contextmanager
    def options(self, root, *, setup=False, **values):
        self.tools_in(root / "bin")
        source = root / "chosen.m3u"
        source.write_text("#EXTM3U\n")
        cfg = self.Config(m3u_path=str(source), buffer_dir=str(root / "buffer"),
                          log_file=str(root / "logs" / "XCstream.log"), **values)
        target = root / "XCstream.json"
        if not setup:
            cfg.write_to(target)
        with patch.dict(self.g, {"CFG": cfg, "_SCRIPT_DIR": root, "_state": None,
                                "_CONFIG_ENV_OVERRIDES": set(), "log": Mock(),
                                "_configure_http_logger": Mock()}):
            yield cfg, target

    def test_complete_fresh_configuration(self):
        cfg = self.Config()
        self.assertEqual({key: getattr(cfg, key) for key in (
            "m3u_path", "xmltv_path", "upstream_user_agent",
        )}, dict.fromkeys(("m3u_path", "xmltv_path", "upstream_user_agent"), ""))
        self.assertEqual(cfg.ffmpeg_path, "")
        self.assertEqual(cfg.ffprobe_path, "")
        self.assertEqual((cfg.output_format, cfg.transcode_enabled), ("ts", False))
        self.assertFalse(hasattr(cfg, "audio_codec"))
        self.assertFalse(cfg.hdhomerun_enabled)

    def test_persistence_omits_retired_media_tool_overrides(self):
        cfg = self.module["_normalize_config"](self.Config())
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "XCstream.json"
            cfg.write_to(target)
            saved = json.loads(target.read_text())
        self.assertEqual(saved["ffmpeg_path"], cfg.ffmpeg_path)
        self.assertEqual(saved["ffprobe_path"], cfg.ffprobe_path)

    def test_bundle_wins_over_path_independently_of_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            binary = root / "bin"
            binary.mkdir()
            for name in ("ffmpeg", "ffprobe"):
                (binary / name).touch(mode=0o755)
            with patch.dict(self.g, {"_SCRIPT_DIR": root}):
                pair = self.module["_bundled_media_tool_pair"]()
            self.assertEqual(pair, (str(binary / "ffmpeg"), str(binary / "ffprobe")))

    def test_windows_bundle_uses_exe_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "bin").mkdir()
            for name in ("ffmpeg.exe", "ffprobe.exe"):
                (root / "bin" / name).touch()
            with patch.dict(self.g, {"_SCRIPT_DIR": root}), patch.object(self.module["Platform"], "IS_WIN", True):
                self.assertEqual(self.Config().runtime_media_tools,
                                 (str(root / "bin" / "ffmpeg.exe"), str(root / "bin" / "ffprobe.exe")))


    def test_bundle_absent_does_not_use_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            pair = self.tools_in(root / "system")
            with patch.dict(self.g, {"_SCRIPT_DIR": root / "installation"}), patch.dict(os.environ, {"PATH": str(root / "system")}):
                cfg = self.Config()
                self.assertNotEqual(cfg.runtime_media_tools, pair)
                errors, _ = self.module["_validate_media_tools"](cfg)
                self.assertTrue(any("Bundled ffmpeg" in item for item in errors))
                self.assertTrue(any("Bundled ffprobe" in item for item in errors))

    def test_path_contents_never_change_bundled_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            first = self.tools_in(root / "first")
            second = self.tools_in(root / "second")
            # PATH skips a non-executable ffprobe next to the selected FFmpeg.
            Path(first[1]).chmod(0o644)
            with patch.dict(self.g, {"_SCRIPT_DIR": root / "installation"}), patch.dict(os.environ, {"PATH": os.pathsep.join((str(root / "first"), str(root / "second")))}):
                expected = (
                    str(root / "installation" / "bin" / "ffmpeg"),
                    str(root / "installation" / "bin" / "ffprobe"),
                )
                self.assertEqual(self.Config().runtime_media_tools, expected)

    def test_explicit_tool_pair_is_loaded_and_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.tools_in(root / "bin")
            explicit = self.tools_in(root / "user-build")
            path = root / "XCstream.json"
            path.write_text(json.dumps({
                "ffmpeg_path": explicit[0], "ffprobe_path": explicit[1],
                "future": True,
            }))
            with patch.dict(self.g, {"_SCRIPT_DIR": root}):
                cfg = self.Config.load(str(path))
                self.assertEqual(cfg.runtime_media_tools, explicit)
                cfg.write_to(path, preserve_unknown=True)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["ffmpeg_path"], cfg.ffmpeg_path)
            self.assertEqual(saved["ffprobe_path"], cfg.ffprobe_path)
            self.assertTrue(saved["future"])

    def test_broken_bundled_tool_fails_clearly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            pair = self.tools_in(root / "bin")
            bad = root / "wrong-tool"
            bad.write_text("#!/bin/sh\nprintf 'not a media tool\\n'\n")
            bad.chmod(0o755)
            (root / "bin" / "ffmpeg").write_text("not executable")
            (root / "bin" / "ffmpeg").chmod(0o644)
            with patch.dict(self.g, {"_SCRIPT_DIR": root}):
                errors, _ = self.module["_validate_media_tools"](self.Config())
            self.assertIn("Bundled ffmpeg is not a regular executable file", " ".join(errors))

    def test_missing_automatic_tools_fail_without_using_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            cwd_pair = self.tools_in(root / "caller")
            previous = Path.cwd()
            try:
                os.chdir(root / "caller")
                with patch.dict(self.g, {"_SCRIPT_DIR": root / "installation"}), patch.dict(os.environ, {"PATH": ""}):
                    cfg = self.Config()
                    errors, _ = self.module["_validate_media_tools"](cfg)
                    self.assertNotEqual(cfg.runtime_media_tools, cwd_pair)
                    self.assertTrue(all(Path(p).is_absolute() for p in cfg.runtime_media_tools))
                    self.assertIn("Bundled ffmpeg", " ".join(errors))
                    self.assertIn("Bundled ffprobe", " ".join(errors))
            finally:
                os.chdir(previous)

    def test_frozen_install_root_is_executable_directory_not_extraction_or_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            pair = self.tools_in(root / "bin")
            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(root / "XCstream")), patch.object(sys, "_MEIPASS", str(root / "extraction"), create=True):
                frozen = runpy.run_path(str(Path(__file__).resolve().parents[1] / "xcstream_main.py"), run_name="frozen_root_test")
            self.assertEqual(frozen["_SCRIPT_DIR"], root)
            self.assertEqual(frozen["_DEFAULT_CONFIG_PATH"], root / "XCstream.json")
            self.assertEqual(frozen["Config"]().runtime_media_tools, pair)







    def test_unconfigured_xmltv_never_parses_cwd_or_emits_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with self.options(root) as (cfg, target):
                app = SimpleNamespace(shutdown_event=Mock(is_set=lambda: False), wait=Mock(return_value=True))
                failed = Mock()
                parse = Mock()
                with patch.dict(self.g, {"APP": app, "_record_xmltv_refresh_failure": failed,
                                         "CURRENT_EPG": {}, "_current_program_cache": {}}), patch.object(self.module["EPGEngine"], "_refresh_display_index", parse):
                    self.module["EPGEngine"].refresh_cache_loop()
                failed.assert_not_called()
                parse.assert_not_called()
                self.assertEqual(app.wait.call_args.args, (cfg.epg_poll_interval,))



    def test_existing_explicit_configuration_and_unknown_fields_survive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for delivery in ("ts", "hls", "dash"):
                    with self.subTest(delivery=delivery):
                        tools = self.tools_in(root / "custom")
                        xml = root / "custom-guide.xml"
                        xml.write_text("<tv/>")
                        with self.options(root, output_format=delivery,
                                          transcode_enabled=True, transcode_codec="hevc", videotoolbox_quality="best",
                                          videotoolbox_encoding_control="quality",
                                          xmltv_path=str(xml), upstream_user_agent="My explicit UA") as (cfg, target):
                            explicit = asdict(cfg)
                            saved = dict(explicit, future_private_setting={"keep": True})
                            target.write_text(json.dumps(saved))
                            with patch.dict(os.environ, {}, clear=True):
                                reloaded = self.Config.load(str(target))
                            self.assertEqual(reloaded.output_format, "ts")
                            self.assertFalse(reloaded.transcode_enabled)
                            self.assertEqual(reloaded.hw_accel, self.module["HWAccel"].NONE)
                            reloaded.write_to(target, preserve_unknown=True)
                            persisted = json.loads(target.read_text())
                            self.assertEqual(persisted["future_private_setting"], {"keep": True})
                            self.assertNotIn("output_format", persisted)
                            self.assertNotIn("transcode_enabled", persisted)
                            self.assertNotIn("videotoolbox_quality", persisted)

    def test_cli_starter_config_uses_the_same_blank_inputs_and_media_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "starter.json"
            result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "xcstream_main.py"),
                                     "--generate-config", str(target)], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            saved = json.loads(target.read_text())
            self.assertTrue(all(saved[k] == "" for k in ("m3u_path", "xmltv_path", "upstream_user_agent")))
            self.assertEqual(saved["ffmpeg_path"], "")
            self.assertEqual(saved["ffprobe_path"], "")
            self.assertNotIn("output_format", saved)
            self.assertNotIn("transcode_enabled", saved)
            self.assertNotIn("audio_codec", saved)
            self.assertNotIn("audio_bitrate", saved)
