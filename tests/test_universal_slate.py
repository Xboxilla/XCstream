"""Fixed, startup-prepared outage Slate contract for v0.9.5-beta."""
from __future__ import annotations

import inspect
import io
import hashlib
import json
import os
import re
import runpy
import tempfile
import unittest
from xcstream import __version__ as EXPECTED_VERSION
from contextlib import redirect_stderr
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xcstream.runtime import SessionSettings


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "xcstream_main.py"


class UniversalSlateContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.m = runpy.run_path(str(ENTRY), run_name="universal_slate_test")
        cls.g = cls.m["Config"].load.__globals__

    @staticmethod
    def probe_payload(
        *,
        codec: str = "h264",
        include_audio: bool = True,
        audio_codec: str = "aac",
        sample_rate: str = "48000",
        channels: int = 2,
    ) -> str:
        streams = [{
            "codec_type": "video", "codec_name": codec,
            "width": 1280, "height": 720, "pix_fmt": "yuv420p",
            "avg_frame_rate": "30/1", "r_frame_rate": "30/1",
        }]
        if include_audio:
            streams.append({
                "codec_type": "audio", "codec_name": audio_codec,
                "sample_rate": sample_rate, "channels": channels,
                "channel_layout": "stereo" if channels == 2 else "mono",
            })
        return json.dumps({"streams": streams, "format": {"duration": "4.0"}})

    def test_retired_options_config_and_environment_cannot_select_tools_or_display(self) -> None:
        keys = vars(self.m['Config']())
        self.assertNotIn("outage_display", keys)

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ,
            {
                "XC_OUTAGE_DISPLAY": "black",
                "XC_FFMPEG": "/tmp/not-xcstream-ffmpeg",
                "XC_FFPROBE": "/tmp/not-xcstream-ffprobe",
            },
            clear=True,
        ):
            cfg = self.m["Config"].load(str(Path(directory) / "missing.json"))
        self.assertEqual(
            cfg.runtime_media_tools,
            (str(ROOT / "bin" / "ffmpeg"), str(ROOT / "bin" / "ffprobe")),
        )
        frozen = SessionSettings.from_config(cfg, "ts")
        self.assertFalse(hasattr(frozen, "outage_display"))

    def test_generation_command_is_one_fixed_h264_silent_aac_presentation(self) -> None:
        command = self.m["_fixed_slate_generation_command"](
            "/bundle/bin/ffmpeg", Path("/tmp/slate.tmp.mp4"),
        )
        rendered = " ".join(map(str, command))
        self.assertIn("color=c=black:s=1280x720:r=30", rendered)
        self.assertIn(f"XCstream v{EXPECTED_VERSION}", rendered)
        self.assertIn("SOURCE TEMPORARILY UNAVAILABLE", rendered)
        self.assertIn("Attempting upstream recovery...", rendered)
        self.assertNotIn("Attempting upstream recovery…", rendered)
        self.assertEqual(self.m["_SLATE_PRESENTATION_REVISION"], 3)
        self.assertEqual(command[command.index("-c:v") + 1], "libx264")
        self.assertEqual(command[command.index("-pix_fmt") + 1], "yuv420p")
        self.assertIn("anullsrc=channel_layout=stereo:sample_rate=48000", rendered)
        self.assertEqual(
            [command[index + 1] for index, token in enumerate(command) if token == "-map"],
            ["0:v:0", "1:a:0"],
        )
        self.assertEqual(command[command.index("-c:a") + 1], "aac")
        self.assertEqual(command[command.index("-ar") + 1], "48000")
        self.assertEqual(command[command.index("-ac") + 1], "2")
        self.assertNotIn("-an", command)
        for forbidden in ("libx265", "videotoolbox", "_qsv", "_amf", "_nvenc"):
            self.assertNotIn(forbidden, rendered.lower())

    def test_probe_validation_requires_exact_fixed_contract(self) -> None:
        validate = self.m["_validate_fixed_slate_probe"]
        validate(json.loads(self.probe_payload()))
        for payload in (
            self.probe_payload(codec="hevc"),
            self.probe_payload(include_audio=False),
            self.probe_payload(audio_codec="mp3"),
            self.probe_payload(sample_rate="44100"),
            self.probe_payload(channels=1),
            json.dumps({"streams": []}),
        ):
            with self.subTest(payload=payload), self.assertRaises(
                self.m["SlatePreparationError"],
            ):
                validate(json.loads(payload))

        duplicate_audio = json.loads(self.probe_payload())
        duplicate_audio["streams"].append(dict(duplicate_audio["streams"][1]))
        with self.assertRaises(self.m["SlatePreparationError"]):
            validate(duplicate_audio)

    def test_video_only_cache_fingerprint_is_rejected(self) -> None:
        old_specification = {
            "version": self.m["VERSION"],
            "revision": 2,
            "video": "h264/libx264:1280x720:30/1:yuv420p:8-bit",
            "audio": "none",
            "presentation": (
                "black|version-white|source-unavailable-amber|recovery-light-gray"
            ),
        }
        old_fingerprint = hashlib.sha256(json.dumps(
            old_specification,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        self.assertNotEqual(old_fingerprint, self.m["_slate_fingerprint"]())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            asset = root / self.m["_SLATE_ASSET_NAME"]
            metadata = root / self.m["_SLATE_METADATA_NAME"]
            asset.write_bytes(b"old-video-only-slate")
            metadata.write_text(json.dumps({"fingerprint": old_fingerprint}))
            with patch.object(self.g["subprocess"], "run") as probe:
                self.assertFalse(
                    self.m["_cached_slate_matches"](asset, metadata, "/bundle/ffprobe")
                )
            probe.assert_not_called()

    def test_ram_generates_each_start_and_disk_reuses_valid_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls: list[list[str]] = []

            def runner(command, **_kwargs):
                calls.append(list(command))
                if "-show_streams" in command:
                    return SimpleNamespace(returncode=0, stdout=self.probe_payload())
                Path(command[-1]).write_bytes(b"fixed-slate")
                return SimpleNamespace(returncode=0, stdout="")

            with patch.object(self.g["subprocess"], "run", side_effect=runner):
                first = self.m["_prepare_outage_slate"](root, volatile=False)
                second = self.m["_prepare_outage_slate"](root, volatile=False)
                third = self.m["_prepare_outage_slate"](root, volatile=True)
            generation_calls = [c for c in calls if "-show_streams" not in c]
            self.assertEqual(first, second)
            self.assertEqual(first, third)
            self.assertEqual(len(generation_calls), 2)
            self.assertTrue(first.is_file())

    def test_invalid_disk_cache_is_atomically_regenerated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            asset = root / self.m["_SLATE_ASSET_NAME"]
            metadata = root / self.m["_SLATE_METADATA_NAME"]
            asset.write_bytes(b"invalid")
            metadata.write_text(json.dumps({"fingerprint": self.m["_slate_fingerprint"]()}))
            probes = 0

            def runner(command, **_kwargs):
                nonlocal probes
                if "-show_streams" in command:
                    probes += 1
                    if probes == 1:
                        return SimpleNamespace(returncode=1, stdout="")
                    return SimpleNamespace(returncode=0, stdout=self.probe_payload())
                Path(command[-1]).write_bytes(b"regenerated")
                return SimpleNamespace(returncode=0, stdout="")

            with patch.object(self.g["subprocess"], "run", side_effect=runner):
                selected = self.m["_prepare_outage_slate"](root, volatile=False)
            self.assertEqual(selected.read_bytes(), b"regenerated")
            # Existing cache check, generated temporary validation, and final
            # promoted-asset validation are all required.
            self.assertEqual(probes, 3)

    def test_runtime_outage_loops_and_copies_cached_video_and_audio(self) -> None:
        cfg = self.m["Config"]()
        settings = SessionSettings.from_config(cfg, "ts")
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            self.g, {"SLATE_ASSET_PATH": Path(directory) / "slate.mp4"},
        ):
            self.g["SLATE_ASSET_PATH"].write_bytes(b"ready")
            command = self.m["_cached_slate_remux_command"](
                settings,
                output_args=["-f", "mpegts", "pipe:1"],
                progress_args=["-progress", "pipe:2"],
                timeline_args=["-output_ts_offset", "12.0"],
            )
        rendered = " ".join(command)
        self.assertIn("-stream_loop -1", rendered)
        self.assertIn("+genpts", rendered)
        self.assertEqual(
            [command[index + 1] for index, token in enumerate(command) if token == "-map"],
            ["0:v:0", "0:a:0"],
        )
        self.assertEqual(command[command.index("-c:v") + 1], "copy")
        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertNotIn("-an", command)
        for forbidden in ("lavfi", "drawtext", "libx264", "libx265"):
            self.assertNotIn(forbidden, rendered)

        source = inspect.getsource(self.m["Engine"]._spawn_backend_owned)
        self.assertIn("_cached_slate_remux_command", source)
        self.assertNotIn("_ordinary_outage_recipe", source)
        self.assertNotIn("_qualify_outage_recipe", source)
        self.assertNotIn("continuity_profile=", source)
        self.assertIn('f"Spawning Slate → {selected_profile.description}"', source)
        self.assertIn('display_msg=f"{_lp(tuner_id, t, \'start\')}  Spawning Slate"', source)
        self.assertIn("f'{selected_profile.video_codec.upper()}/{selected_profile.audio_codec.upper()} '", source)
        self.assertIn("f'{SLATE_KINDS[slate_kind]}'", source)

    def test_status_order_keeps_recoveries_before_sessions(self) -> None:
        hud = inspect.getsource(self.m["terminal_hud_loop"])
        self.assertNotIn("Repaired:", hud)
        self.assertLess(hud.index("Recovered:"), hud.index("Sessions:"))
        self.assertLess(hud.index("Sessions:"), hud.index("{buf_lbl}:"))
        status = {
            "health": "GREEN", "lineup_count": 1,
            "active_tuners": 0, "total_tuners": 5,
            "total_absorbed": 0, "total_recoveries": 0,
            "recovery_time_seconds": 0, "sessions_total": 0,
            "total_repairs": 3, "recording_repair_enabled": True,
            "buffer_backend": "SSD",
            "buffer_mb": 0, "disk_warn_mb": 2048, "disk_crit_mb": 2432,
        }
        rendered = self.m["_render_web_status_line"](status)
        self.assertNotIn("sb-repairs", rendered)
        self.assertLess(rendered.index("sb-recoveries"), rendered.index("sb-sessions"))
        self.assertLess(rendered.index("sb-sessions"), rendered.index("sb-buf"))
        script = self.m["_web_status_script"]()
        self.assertNotIn("sb-repairs", script)
        self.assertNotIn("sb-platform", script)

        status["recording_repair_enabled"] = False
        disabled = self.m["_render_web_status_line"](status)
        self.assertNotIn("Repaired:", disabled)
        self.assertNotIn("sb-repairs", disabled)
        visible = " ".join(re.sub(r"<[^>]+>", " ", disabled).split())
        self.assertIn("Recovered: 0 │ Sessions: 0", visible)

    def test_startup_readiness_is_before_engine_state_and_failure_is_fatal(self) -> None:
        source = ENTRY.read_text(encoding="utf-8")
        self.assertLess(source.index("_prepare_outage_slate("), source.index("_state = EmulatorState("))
        self.assertIn(
            "CRITICAL — Outage Slate preparation failed. XCstream cannot guarantee outage continuity. Exiting.",
            source,
        )
        self.assertIn("Default Slate READY → ", source)
        self.assertIn("_DEFAULT_SLATE_DESCRIPTIONS[c] for c in ('h264', 'hevc')", source)

    def test_second_cached_family_is_software_only_and_fingerprinted(self):
        command = self.m['_fixed_slate_generation_command']('/bundle/ffmpeg', Path('/tmp/owned.mp4'), 'hevc')
        self.assertEqual(command[command.index('-c:v')+1], 'libx265')
        self.assertEqual(command[command.index('-c:a')+1], 'aac')
        self.assertIn('pools=1:frame-threads=1:repeat-headers=1:scenecut=0:open-gop=0', command)
        self.assertNotEqual(self.m['_slate_fingerprint']('h264'), self.m['_slate_fingerprint']('hevc'))
        validate = self.m['_validate_fixed_slate_probe']
        validate(json.loads(self.probe_payload(codec='hevc')), 'hevc')
        with self.assertRaises(self.m['SlatePreparationError']):
            validate(json.loads(self.probe_payload(codec='h264')), 'hevc')

    def test_hevc_remux_never_silently_selects_primary_slate(self):
        settings = SessionSettings.from_config(self.m['Config'](), 'ts')
        with tempfile.TemporaryDirectory() as directory:
            primary = Path(directory)/'h264.mp4'; primary.write_bytes(b'owned')
            hevc = Path(directory)/'hevc.mp4'; hevc.write_bytes(b'owned')
            with patch.dict(self.g, SLATE_ASSET_PATH=primary, SLATE_HEVC_ASSET_PATH=hevc):
                command = self.m['_cached_slate_remux_command'](settings, output_args=['-f','mpegts','pipe:1'], codec='hevc')
                self.assertIn(str(hevc), command); self.assertNotIn(str(primary), command)
                self.assertEqual(command[command.index('-c:v')+1], 'copy')
                self.assertEqual(command[command.index('-c:a')+1], 'copy')
                hevc.unlink()
                with self.assertRaises(RuntimeError):
                    self.m['_cached_slate_remux_command'](settings, output_args=[], codec='hevc')

    def test_startup_prepares_both_families_and_second_failure_is_fatal(self):
        prepare = Mock(side_effect=[Path('/owned/h264'), self.m['SlatePreparationError']('HEVC failed')])
        with patch.dict(self.g, _prepare_outage_slate=prepare, ironclad_exit=Mock()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.m['_prepare_required_outage_slate'](Path('/owned'), volatile=True)
        self.assertEqual(prepare.call_count, 2)
        self.assertEqual(prepare.call_args.kwargs, {'volatile': True, 'codec': 'hevc'})

    def test_unqualified_slate_codec_is_rejected(self):
        with self.assertRaises(self.m['SlatePreparationError']):
            self.m['_fixed_slate_generation_command']('ffmpeg', Path('/unused'), 'mpeg2video')

    def test_startup_readiness_failure_remains_fatal(self):
        source = ENTRY.read_text(encoding='utf-8')
        self.assertIn("raise SystemExit(3)", source)

        stderr = io.StringIO()
        exit_mock = Mock()
        with patch.dict(
            self.g,
            {
                "_prepare_outage_slate": Mock(
                    side_effect=self.m["SlatePreparationError"]("forced"),
                ),
                "ironclad_exit": exit_mock,
            },
        ), redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            self.m["_prepare_required_outage_slate"](
                Path("/tmp/unused"), volatile=False,
            )
        self.assertEqual(raised.exception.code, 3)
        self.assertEqual(
            stderr.getvalue().strip(),
            "CRITICAL — Outage Slate preparation failed. XCstream cannot guarantee outage continuity. Exiting.\n"
            f"FFmpeg: {self.g['CFG'].runtime_ffmpeg_path}\nffprobe: {self.g['CFG'].runtime_ffprobe_path}\n"
            "Problem: forced\nCheck application-data permissions and install a compatible FFmpeg/ffprobe pair.",
        )
        exit_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
