from __future__ import annotations

import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


class AuditRepairIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(str(entry), run_name="xcstream_audit_repair_test")
        cls.Config = cls.module["Config"]
        cls.EmulatorState = cls.module["EmulatorState"]
        cls.globals = cls.module["cleanup_zombie_ffmpeg"].__globals__

    def test_product_defaults_are_stream_copy_and_filesystem_storage(self) -> None:
        config = self.Config()
        self.assertFalse(config.transcode_enabled)
        self.assertFalse(config.use_ramdisk)
        self.assertNotIn("audio_codec", vars(config))

    def test_janitor_preserves_live_ts_continuity_process(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            state = self.EmulatorState(Path(temp_dir), 1)
            tuner = state.tuners["T1"]
            tuner.ffmpeg_proc = SimpleNamespace(pid=101)
            tuner.ts_continuity_proc = SimpleNamespace(pid=202)
            continuity_process = Mock()
            continuity_process.info = {
                "pid": 202,
                "name": "ffmpeg",
                "username": "owner",
                "cmdline": ["ffmpeg", "-metadata", "comment=xcstream_engine"],
                "uids": SimpleNamespace(real=os.getuid()),
            }
            fake_psutil = SimpleNamespace(
                process_iter=lambda _attrs: [continuity_process],
                wait_procs=lambda processes, timeout: (processes, []),
                NoSuchProcess=RuntimeError,
                AccessDenied=PermissionError,
            )
            with patch.dict(
                self.globals,
                {
                    "_state": state,
                    "_HAS_PSUTIL": True,
                    "psutil": fake_psutil,
                    "log": lambda *_args, **_kwargs: None,
                },
            ):
                self.module["cleanup_zombie_ffmpeg"](known_pids={101})
            continuity_process.terminate.assert_not_called()
            continuity_process.kill.assert_not_called()

    def test_orphan_linux_ram_storage_requires_strict_ownership_proof(self) -> None:
        uid = os.getuid()
        dead_pid = 999_999
        token = "0123456789abcdef0123456789abcdef"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            owned = root / f"xcstream_buffers-{uid}-{dead_pid}-{token[:8]}"
            owned.mkdir()
            (owned / ".xcstream-owner").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "linux-dir",
                        "uid": uid,
                        "pid": dead_pid,
                        "token": token,
                    }
                ),
                encoding="utf-8",
            )
            unproven = root / f"xcstream_buffers-{uid}-{dead_pid}-deadbeef"
            unproven.mkdir()
            (unproven / ".xcstream-owner").write_text("not-proof", encoding="utf-8")
            malformed = root / f"xcstream_buffers-{uid}-{dead_pid}-cafebabe"
            malformed.mkdir()
            (malformed / ".xcstream-owner").write_text(
                json.dumps(
                    {
                        "kind": "linux-dir",
                        "uid": "not-an-integer",
                        "pid": dead_pid,
                        "token": "cafebabe01234567cafebabe01234567",
                    }
                ),
                encoding="utf-8",
            )

            with patch.object(
                self.globals["os"],
                "kill",
                side_effect=ProcessLookupError,
            ):
                reclaimed = self.module["_reclaim_orphan_ramdisk_storage"](
                    roots=(root,),
                    platform="linux",
                )

            self.assertEqual(reclaimed, 1)
            self.assertFalse(owned.exists())
            self.assertTrue(unproven.is_dir())
            self.assertTrue(malformed.is_dir())

    def test_live_or_symlink_ram_storage_is_never_reclaimed(self) -> None:
        uid = os.getuid()
        token = "1234567890abcdef1234567890abcdef"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            live_pid = 4242
            live = root / f"xcstream_buffers-{uid}-{live_pid}-{token[:8]}"
            live.mkdir()
            (live / ".xcstream-owner").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "linux-dir",
                        "uid": uid,
                        "pid": live_pid,
                        "token": token,
                    }
                ),
                encoding="utf-8",
            )
            outside = root / "ordinary-data"
            outside.mkdir()
            symlink = root / f"xcstream_buffers-{uid}-999999-{token[:8]}"
            symlink.symlink_to(outside, target_is_directory=True)

            with patch.object(self.globals["os"], "kill", return_value=None):
                reclaimed = self.module["_reclaim_orphan_ramdisk_storage"](
                    roots=(root,),
                    platform="linux",
                )

            self.assertEqual(reclaimed, 0)
            self.assertTrue(live.is_dir())
            self.assertTrue(symlink.is_symlink())
            self.assertTrue(outside.is_dir())

    def test_orphan_macos_ram_volume_requires_matching_mounted_device(self) -> None:
        uid = os.getuid()
        dead_pid = 999_998
        token = "abcdef0123456789abcdef0123456789"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            volume = root / f"XCstream-{uid}-{dead_pid}-{token[:8]}"
            volume.mkdir()
            (volume / ".xcstream-owner").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "macos-volume",
                        "uid": uid,
                        "pid": dead_pid,
                        "token": token,
                        "device": "/dev/disk99",
                    }
                ),
                encoding="utf-8",
            )
            detach = SimpleNamespace(returncode=0)
            with (
                patch.object(
                    self.globals["os"],
                    "kill",
                    side_effect=ProcessLookupError,
                ),
                patch.object(self.globals["os"].path, "ismount", return_value=True),
                patch.dict(
                    self.globals,
                    {"_macos_mount_device": lambda _path: "/dev/disk99"},
                ),
                patch.object(self.globals["subprocess"], "run", return_value=detach) as run,
            ):
                reclaimed = self.module["_reclaim_orphan_ramdisk_storage"](
                    roots=(root,),
                    platform="macos",
                )

            self.assertEqual(reclaimed, 1)
            run.assert_called_once_with(
                ["hdiutil", "detach", "-force", "/dev/disk99"],
                capture_output=True,
                timeout=10,
            )

    def test_historical_hud_values_are_white_in_terminal_and_web(self) -> None:
        source = self.module["terminal_hud_loop"].__code__
        del source
        entry_text = (
            Path(__file__).resolve().parents[1] / "xcstream_main.py"
        ).read_text(encoding="utf-8")
        self.assertIn('absorbed_str = f"{W}{total_absorbed}{RST}"', entry_text)
        self.assertIn('recovery_str = f"{W}{recovery_summary}{RST}"', entry_text)

        status = {
            "health": "GREEN",
            "lineup_count": 10,
            "active_tuners": 1,
            "total_tuners": 5,
            "total_absorbed": 4,
            "total_recoveries": 1,
            "recovery_time_seconds": 5,
            "sessions_total": 2,
            "buffer_backend": "SSD",
            "buffer_mb": 10.0,
            "disk_crit_mb": 100.0,
            "disk_warn_mb": 80.0,
            "show_gpu": True,
            "gpu_active": True,
            "hw_accel": "VideoToolbox",
        }
        rendered = self.module["_render_web_status_line"](status)
        self.assertIn('id="sb-absorbed" style="color:#c9d1d9">4</span>', rendered)
        self.assertIn('id="sb-recoveries" style="color:#c9d1d9">1 (5s)</span>', rendered)
        updater = self.module["_web_status_script"]()
        self.assertIn("absorbed.style.color='#c9d1d9'", updater)
        self.assertIn("recoveries.style.color='#c9d1d9'", updater)

    def test_output_mode_log_reports_only_mpeg_ts(self) -> None:
        config = self.Config()
        self.assertEqual(self.module["_output_mode_log_message"](config), "Output → MPEG-TS")
        self.assertEqual(self.module["output_mode_description"](), "MPEG-TS")


if __name__ == "__main__":
    unittest.main()
