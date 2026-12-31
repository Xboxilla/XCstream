"""Universal cached-Slate isolation tests; all media processes are mocked."""
from __future__ import annotations

import inspect
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xcstream.runtime import SessionSettings


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "xcstream_main.py"


class OutageIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.m = runpy.run_path(str(ENTRY), run_name="outage_isolation_test")
        cls.g = cls.m["Config"].load.__globals__

    def command(self, settings=None) -> list[str]:
        settings = settings or SessionSettings.from_config(self.m["Config"](), "ts")
        with tempfile.TemporaryDirectory() as directory:
            asset = Path(directory) / "slate.mp4"
            asset.write_bytes(b"validated")
            with patch.dict(self.g, {"SLATE_ASSET_PATH": asset}):
                return self.m["_cached_slate_remux_command"](
                    settings,
                    output_args=["-f", "mpegts", "pipe:1"],
                    progress_args=["-progress", "pipe:2"],
                    timeline_args=["-output_ts_offset", "4.0"],
                )

    def test_provider_profile_and_transcoder_state_cannot_change_outage_command(self) -> None:
        baseline = self.command()
        baseline[baseline.index("-i") + 1] = "<cached-slate>"
        for legacy in (
            {"transcode_enabled": True, "transcode_codec": "hevc", "hw_accel": "videotoolbox"},
            {"transcode_enabled": True, "transcode_codec": "h264", "hw_accel": "nvenc"},
            {"transcode_enabled": False, "hw_accel": "none"},
        ):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "XCstream.json"
                import json
                path.write_text(json.dumps(legacy), encoding="utf-8")
                settings = SessionSettings.from_config(self.m["Config"].load(str(path)), "ts")
                current = self.command(settings)
                current[current.index("-i") + 1] = "<cached-slate>"
            self.assertEqual(current, baseline)

    def test_outage_runtime_is_looped_h264_aac_remux(self) -> None:
        command = self.command()
        rendered = " ".join(command).lower()
        self.assertIn("-stream_loop -1", rendered)
        self.assertEqual(command[command.index("-c:v") + 1], "copy")
        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertNotIn("-an", command)
        self.assertIn("-output_ts_offset 4.0", rendered)
        for forbidden in (
            "lavfi", "drawtext", "libx264", "libx265", "videotoolbox",
            "_qsv", "_amf", "_nvenc",
        ):
            self.assertNotIn(forbidden, rendered)

    def test_outage_spawn_path_has_no_source_contract_qualification(self) -> None:
        source = inspect.getsource(self.m["Engine"]._spawn_backend_owned)
        self.assertIn("_cached_slate_remux_command", source)
        self.assertNotIn("_ordinary_outage_recipe", source)
        self.assertNotIn("_qualify_outage_recipe", source)
        self.assertNotIn("continuity_clock.snapshot().profile", source)
        self.assertNotIn("continuity_profile=", source)

    def test_normal_provider_path_remains_copy_and_outage_cannot_poison_it(self) -> None:
        source = inspect.getsource(self.m["Engine"]._spawn_backend_owned)
        self.assertIn('video_args = ["-c:v", "copy"]', source)
        self.assertIn("if mode == \"UPSTREAM\"", source)
        self.assertIn("codec=slate_codec,", source)
        self.assertIn("source_codec == 'hevc'", source)
        self.assertIn("_publish_setup_failure(", inspect.getsource(self.m["Engine"]._spawn_backend))

    def test_strict_private_reentry_remains_explicitly_conservative(self) -> None:
        source = inspect.getsource(self.m["Engine"]._activate_sustained_ts_continuity)
        self.assertIn("_PASS_THROUGH_SUSTAINED_REENTRY", source)
        self.assertFalse(self.g["_PASS_THROUGH_SUSTAINED_REENTRY"])
        with patch.dict(self.g, {"_state": None}):
            self.assertFalse(
                self.m["Engine"]._activate_sustained_ts_continuity("T1", 1, 1)
            )

    def test_removed_accelerators_are_absent_from_ordinary_slate(self) -> None:
        self.assertFalse(hasattr(self.m["HWAccel"], "VAAPI"))
        generation = " ".join(
            self.m["_fixed_slate_generation_command"](
                "/bundle/bin/ffmpeg", Path("/tmp/slate.mp4"),
            )
        ).lower()
        runtime = " ".join(self.command()).lower()
        for forbidden in ("vaapi", "videotoolbox", "_qsv", "_amf", "_nvenc"):
            self.assertNotIn(forbidden, generation)
            self.assertNotIn(forbidden, runtime)


if __name__ == "__main__":
    unittest.main()
