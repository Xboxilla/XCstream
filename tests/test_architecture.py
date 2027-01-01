from __future__ import annotations

import runpy
import inspect
import io
import json
import os
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from xcstream import __version__ as EXPECTED_VERSION
from contextlib import redirect_stderr
from unittest.mock import Mock, patch
from pathlib import Path
from types import SimpleNamespace

from xcstream.privacy import (
    redact_sensitive_text,
    redact_url,
)
from xcstream.processes import ManagedProcess
from xcstream.runtime import SessionSettings, XCstreamApp


class PrivacyTests(unittest.TestCase):
    def test_url_redaction_removes_every_provider_component(self) -> None:
        value = "https://alice:secret@provider.example/live/key.m3u8?token=abc"
        redacted = redact_url(value)
        self.assertEqual(redacted, "https://<redacted-host>/<redacted>.m3u8")
        for secret in ("alice", "secret", "provider", "token", "abc"):
            self.assertNotIn(secret, redacted)

    def test_malformed_url_fails_closed(self) -> None:
        malformed = "https://user:secret@[bad/path?token=x"
        self.assertEqual(redact_url(malformed), "<redacted-url>")

    def test_complete_authorization_header_is_redacted(self) -> None:
        text = "Authorization: Bearer secret-token"
        redacted = redact_sensitive_text(text)
        self.assertEqual(redacted, "Authorization: <redacted>")
        self.assertNotIn("secret-token", redacted)



class RuntimeTests(unittest.TestCase):
    @staticmethod
    def _config() -> SimpleNamespace:
        return SimpleNamespace(
            runtime_ffmpeg_path="/app/bin/ffmpeg",
            runtime_ffprobe_path="/app/bin/ffprobe",
            upstream_user_agent="XCstream-test",
            check_interval=2.0,
            process_terminate_timeout_secs=3.0,
            validator_enabled=True,
            validator_settle_secs=4.0,
            validator_dead_air_ticks=2,
            validator_probe_interval=30.0,
            validator_probe_timeout=8.0,
            validator_progress_period=1.0,
            validator_progress_stale_secs=3.5,
            max_buffer_bytes=512 * 1024 * 1024,
            min_serve_bytes=131072,
            stream_map_timeout=15.0,
            drop_retry_delay=3,
            min_drop_interval=15,
            drop_forgive_secs=120,
            max_drops=6,
            outage_retry_secs=30,
            codec_max_strikes=3,
            cornered_reprobe=60.0,
            stall_detect_ticks=25,
            stall_active_restart=45,
        )

    def test_session_settings_are_frozen_at_admission(self) -> None:
        config = self._config()
        settings = SessionSettings.from_config(config, "ts")
        initial_timeout = config.stall_active_restart
        config.stall_active_restart = 90
        self.assertEqual(settings.stall_active_restart, initial_timeout)
        with self.assertRaises((AttributeError, TypeError)):
            settings.stall_active_restart = 90  # type: ignore[misc]

    def test_application_closers_run_in_reverse_order(self) -> None:
        app = XCstreamApp()
        calls: list[str] = []
        app.register_closer("first", lambda: calls.append("first"))
        app.register_closer("second", lambda: calls.append("second"))
        app.close_registered()
        self.assertEqual(calls, ["second", "first"])


class ProcessTests(unittest.TestCase):
    def test_owned_process_exits_with_bounded_teardown(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **ManagedProcess.spawn_group_kwargs(),
        )
        try:
            result = ManagedProcess.terminate_tree(proc, graceful_timeout=0.5)
            self.assertTrue(result.exited)
            self.assertIsNotNone(proc.returncode)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)


class EntryContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(str(entry), run_name="xcstream_v09_test")

    def test_version_and_host_policy(self) -> None:
        self.assertEqual(self.module["VERSION"], EXPECTED_VERSION)
        self.assertFalse(self.module["_valid_host_token"]("999.999.999.999"))
        self.assertTrue(self.module["_valid_host_token"]("xcstream.local"))

    def test_media_tools_are_owned_bundled_siblings_and_not_persisted(self) -> None:
        Config = self.module["Config"]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.dict(
                self.module["_bundled_media_tool_pair"].__globals__,
                {"_SCRIPT_DIR": root},
            ):
                ffmpeg, ffprobe = self.module["_bundled_media_tool_pair"]()
            self.assertEqual(Path(ffmpeg), root / "bin" / "ffmpeg")
            self.assertEqual(Path(ffprobe), root / "bin" / "ffprobe")
            config_path = root / "XCstream.json"
            Config().write_to(config_path)
            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["ffmpeg_path"], "")
            self.assertEqual(persisted["ffprobe_path"], "")


    def test_operator_event_tags_are_always_exactly_four_characters(self) -> None:
        normalize = self.module["_event_level_tag"]
        for level in ("INFO", "NOTE", "WARN", "FAIL", "unexpected"):
            self.assertEqual(len(normalize(level)), 4)

    def test_ffmpeg_producers_cannot_inherit_terminal_input(self) -> None:
        spawn_source = inspect.getsource(self.module["_spawn_ffmpeg_process"])
        engine_source = inspect.getsource(self.module["Engine"]._spawn_backend_owned)
        self.assertIn('"-nostdin" not in command[1:]', spawn_source)
        self.assertIn("stdin=subprocess.DEVNULL", spawn_source)
        self.assertIn("_spawn_ffmpeg_process", engine_source)
        with tempfile.TemporaryDirectory() as directory:
            slate = Path(directory) / "slate.mp4"
            slate.write_bytes(b"validated")
            with patch.dict(
                self.module["_cached_slate_remux_command"].__globals__,
                {"SLATE_ASSET_PATH": slate},
            ):
                slate_command = self.module["_cached_slate_remux_command"](
                    self.module["SessionSettings"].from_config(self.module["Config"](), "ts"),
                    output_args=["-f", "mpegts", "pipe:1"],
                )
        self.assertIn("-nostdin", slate_command)

    def test_random_terminal_keystrokes_cannot_control_active_ffmpeg(self) -> None:
        if os.name == "nt":
            self.skipTest("PTY terminal behavior is POSIX-specific")
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            self.skipTest("FFmpeg is unavailable")
        import pty

        master_fd, slave_fd = pty.openpty()
        saved_stdin = os.dup(0)
        proc = None
        try:
            # Make the test runner's stdin a real interactive terminal before
            # using XCstream's fail-closed producer spawner.
            os.dup2(slave_fd, 0)
            proc = self.module["_spawn_ffmpeg_process"](
                [
                    ffmpeg,
                    "-hide_banner",
                    "-nostdin",
                    "-v",
                    "error",
                    "-re",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=8000:cl=mono",
                    "-t",
                    "5",
                    "-f",
                    "null",
                    "-",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **ManagedProcess.spawn_group_kwargs(),
            )
        finally:
            os.dup2(saved_stdin, 0)
            os.close(saved_stdin)

        try:
            os.write(master_fd, b"q space + - x 12345\r")
            time.sleep(0.25)
            self.assertIsNone(proc.poll(), "terminal input stopped active FFmpeg")
        finally:
            os.close(master_fd)
            os.close(slave_fd)
            if proc is not None and proc.poll() is None:
                ManagedProcess.terminate_tree(
                    proc,
                    graceful_timeout=1.0,
                    force_timeout=1.0,
                )


    def test_apple_silicon_hevc_videotoolbox_uses_internal_quality_mode(self) -> None:
        hw = self.module["HWAccel"]
        platform = self.module["Platform"]
        with patch.object(platform, "IS_APPLE_SILICON", True):
            args = hw.build_transcode_enc_args(
                hw.VIDEOTOOLBOX,
                "hevc",
                1920,
                1080,
                "8M",
                "fast",
            )

        self.assertEqual(args[args.index("-c:v") + 1], "hevc_videotoolbox")
        self.assertEqual(
            args[args.index("-q:v") + 1],
            str(hw._VIDEOTOOLBOX_HEVC_QUALITY),
        )
        self.assertNotIn("-b:v", args)
        self.assertEqual(args[args.index("-prio_speed") + 1], "0")
        self.assertEqual(args[args.index("-tag:v") + 1], "hvc1")

    def test_videotoolbox_h264_preserves_bitrate_mode(self) -> None:
        hw = self.module["HWAccel"]
        args = hw.build_transcode_enc_args(
            hw.VIDEOTOOLBOX,
            "h264",
            1280,
            720,
            "4M",
            "fast",
        )
        self.assertEqual(args[args.index("-b:v") + 1], "4M")
        self.assertNotIn("-q:v", args)

    def test_encoded_outputs_have_closed_two_second_seek_points(self) -> None:
        engine = self.module["Engine"]
        tuner = self.module["TunerSession"](
            tuner_id="T1",
            buffer_file=Path("/tmp/T1.ts"),
        )
        settings = SessionSettings.from_config(
            self.module["Config"](),
            "ts",
        )
        args = engine._segment_alignment_args(
            tuner,
            True,
            settings=settings,
            output_format="ts",
        )

        self.assertEqual(
            args[args.index("-force_key_frames") + 1],
            "expr:gte(t,n_forced*2.000000)",
        )
        self.assertEqual(args[args.index("-flags") + 1], "+cgop")
        self.assertEqual(args[args.index("-fps_mode:v") + 1], "passthrough")
        self.assertEqual(
            engine._segment_alignment_args(
                tuner,
                False,
                settings=settings,
                output_format="ts",
            ),
            [],
        )


    def test_replacement_timeline_offset_is_internal_and_conditional(self) -> None:
        engine = self.module["Engine"]
        self.assertEqual(engine._timeline_output_args(0), [])
        self.assertEqual(engine._timeline_output_args(-1), [])
        self.assertEqual(
            engine._timeline_output_args(3_050_000),
            ["-output_ts_offset", "3.050000"],
        )

    def test_progress_advances_absolute_session_timeline_with_seam_guard(self) -> None:
        tuner = self.module["TunerSession"](
            tuner_id="T1",
            buffer_file=Path("/tmp/T1.ts"),
        )
        tuner.status = "STREAMING"
        tuner.lifecycle = self.module["StreamState"].RUNNING
        tuner.writer_gen = 2
        validator = self.module["StreamValidator"](
            "T1",
            tuner.buffer_file,
            self.module["Config"](),
            tuner,
            2,
            timeline_offset_us=3_050_000,
        )
        validator._consume_progress(
            {
                "out_time_us": "1000000",
                "frame": "30",
                "total_size": "1000",
            }
        )
        validator.stop_monitoring()

        self.assertEqual(tuner.validator_progress_out_us, 4_050_000)
        self.assertEqual(
            tuner.timeline_next_us,
            4_050_000 + validator._TIMELINE_SEAM_GUARD_US,
        )

    def test_syncguard_corrects_encoded_audio_but_never_source_copy(self) -> None:
        audio_output = self.module["AudioOutput"]
        encoded = audio_output(requested="aac", codec="aac", bitrate="128k")
        copied = audio_output(requested="copy", codec="copy")

        self.assertEqual(
            encoded.args[encoded.args.index("-af") + 1],
            "aresample=async=1000:first_pts=0",
        )
        self.assertNotIn("-af", copied.args)

    def test_bounded_packet_clocks_measure_av_drift(self) -> None:
        measure = self.module["_measure_av_drift_ms"]
        aligned = {
            "video": {"index": 0},
            "audio": {"index": 1},
            "packets": [
                {"stream_index": 0, "pts_time": "0.000"},
                {"stream_index": 0, "pts_time": "1.000"},
                {"stream_index": 1, "pts_time": "0.020"},
                {"stream_index": 1, "pts_time": "1.020"},
            ],
        }
        skewed = {
            **aligned,
            "packets": [
                {"stream_index": 0, "pts_time": "0.000"},
                {"stream_index": 0, "pts_time": "1.000"},
                {"stream_index": 1, "pts_time": "0.600"},
                {"stream_index": 1, "pts_time": "1.600"},
            ],
        }
        self.assertAlmostEqual(measure(aligned), 20.0)
        self.assertAlmostEqual(measure(skewed), 600.0)

    def test_passive_syncguard_is_absent(self) -> None:
        self.assertFalse(hasattr(self.module["StreamValidator"], "_observe_av_sync"))
        self.assertNotIn("SyncGuardObserver", self.module)
        self.assertNotIn("sync_guard_active", self.module["TunerSession"].__dataclass_fields__)

    def test_syncguard_skew_is_not_global_health_authority(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = self.module["EmulatorState"](Path(directory), 1)
            tuner = state.tuners["T1"]
            tuner.status = "STREAMING"
            tuner.sync_guard_active = True
            with patch.dict(
                self.module["system_health"].__globals__,
                {"_state": state},
            ):
                self.assertEqual(self.module["system_health"](), "GREEN")
                tuner.status = "STALLED"
                self.assertEqual(self.module["system_health"](), "YELLOW")
                tuner.status = "STREAMING"
                tuner.codec_retry_at = 60
                self.assertEqual(self.module["system_health"](), "GREEN")
                tuner.status = "OUTAGE"
                self.assertEqual(self.module["system_health"](), "RED")

    def test_ffmpeg_stderr_media_health_classification(self) -> None:
        classify = self.module["_classify_ffmpeg_media_health"]
        self.assertEqual(
            classify("Non-monotonous DTS in output stream 0:1"),
            "timestamp",
        )
        self.assertEqual(
            classify("Too many packets buffered for output stream"),
            "mux-pressure",
        )
        self.assertEqual(classify("ordinary reconnect"), "")


    def test_signal_handler_is_lock_free_and_defers_cleanup(self) -> None:
        app = XCstreamApp()
        cleanup = Mock()
        handler = self.module["_deferred_signal_handler"]
        handler_globals = handler.__globals__
        with patch.dict(
            handler_globals,
            {
                "APP": app,
                "_PENDING_SIGNAL_EXIT": 0,
                "_EXITING": False,
                "ironclad_exit": cleanup,
            },
        ):
            # A Python signal can interrupt either application admission or
            # Event.wait/set while its internal condition is held. The handler
            # must touch neither lock; SystemExit unwinds both before atexit.
            with app._lock, app.shutdown_event._cond:
                with self.assertRaisesRegex(SystemExit, "143"):
                    handler(signal.SIGTERM, None)
            self.assertFalse(app.shutdown_event.is_set())
            self.assertEqual(
                handler_globals["_PENDING_SIGNAL_EXIT"],
                signal.SIGTERM,
            )
            cleanup.assert_not_called()

    def test_atexit_resolves_a_deferred_startup_signal(self) -> None:
        resolver = self.module["_effective_exit_signal"]
        with patch.dict(
            resolver.__globals__,
            {"_PENDING_SIGNAL_EXIT": signal.SIGTERM},
        ):
            self.assertEqual(resolver(None), signal.SIGTERM)
            self.assertEqual(resolver(signal.SIGINT), signal.SIGINT)


    @staticmethod
    def _placeholder(start: float = 1000.0, stop: float = 2000.0) -> dict:
        return {
            "start": start,
            "stop": stop,
            "title": "No Event Today",
            "live": False,
            "order": 0,
        }

    @staticmethod
    def _game(start: float = 1100.0, stop: float = 1300.0) -> dict:
        return {
            "start": start,
            "stop": stop,
            "title": "Cardinals @ Blue Jays",
            "live": True,
            "order": 1,
        }

    def test_overlapping_live_programme_beats_placeholder(self) -> None:
        selected = self.module["_select_programme_at"](
            [self._placeholder(), self._game()],
            1150.0,
        )
        self.assertEqual(selected["title"], "Cardinals @ Blue Jays")

    def test_placeholder_remains_valid_when_it_is_the_only_entry(self) -> None:
        selected = self.module["_select_programme_at"](
            [self._placeholder()],
            1150.0,
        )
        self.assertEqual(selected["title"], "No Event Today")

    def test_xmltv_publication_is_validated_and_canonical(self) -> None:
        engine = self.module["EPGEngine"]
        payload = (b'<?xml version="1.0"?><tv><channel id="29.MLB"/>'
                   b'<programme channel="29.MLB" start="20261104010000 +0000" '
                   b'stop="20261104020000 +0000"><title>Game</title></programme></tv>\n')
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.xml"
            destination = Path(temp_dir) / "XCstream.xml"
            source.write_bytes(payload)
            engine._publish_canonical_snapshot(source, destination)
            root = self.module['ET'].fromstring(destination.read_bytes())
            self.assertEqual(root.find('channel').get('id'), '29.MLB')

    def test_xmltv_parser_captures_live_marker_for_private_index(self) -> None:
        engine = self.module["EPGEngine"]
        lineup = self.module["UPSTREAM_LINEUP"]
        lineup.clear()
        lineup["77"] = {"tvg_id": "29.MLB"}
        xml = """<?xml version="1.0"?>
<tv>
  <programme start="19700101001640 +0000" stop="19700101003320 +0000" channel="29.MLB"><title>No Event Today</title></programme>
  <programme start="19700101001820 +0000" stop="19700101002140 +0000" channel="29.MLB"><title>Cardinals @ Blue Jays</title><live/></programme>
</tv>
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot = Path(temp_dir) / "XCstream.xml"
            snapshot.write_text(xml, encoding="utf-8")
            # The program puts a new index in its own globals. self.module is a copy, which has an earlier one.
            program = engine._refresh_display_index.__globals__
            with patch.dict(program), patch.object(self.module["time"], "time", return_value=1050.0):
                self.assertEqual(engine._refresh_display_index(snapshot), 2)
                entries = program["CURRENT_EPG"]["77"]
        self.assertTrue(next(item for item in entries if item["live"])["live"])

    def test_current_programme_cache_expires_at_an_overlapping_start(self) -> None:
        current = self.module["CURRENT_EPG"]
        cache = self.module["_current_program_cache"]
        current.clear()
        current["77"] = [self._placeholder(), self._game()]
        cache.clear()
        with patch.object(self.module["time"], "time", return_value=1050.0):
            self.assertEqual(
                self.module["get_current_program"]("77")["title"],
                "No Event Today",
            )
        self.assertEqual(cache["77"][1], 1100.0)
        with patch.object(self.module["time"], "time", return_value=1150.0):
            self.assertEqual(
                self.module["get_current_program"]("77")["title"],
                "Cardinals @ Blue Jays",
            )

    def test_pre_start_lifecycle_uses_exact_current_programme(self) -> None:
        self.module["CURRENT_EPG"].clear()
        self.module["CURRENT_EPG"]["77"] = [self._placeholder(), self._game()]
        selected = self.module["get_lifecycle_program"](
            "77", "start", when=1090.0
        )
        self.assertEqual(selected["title"], "No Event Today")

    def test_post_stop_lifecycle_does_not_extend_previous_programme(self) -> None:
        self.module["CURRENT_EPG"].clear()
        self.module["CURRENT_EPG"]["77"] = [self._placeholder(), self._game()]
        selected = self.module["get_lifecycle_program"](
            "77", "stop", when=1305.0
        )
        self.assertEqual(selected["title"], "No Event Today")

    def test_lifecycle_returns_exact_current_programme(self) -> None:
        self.module["CURRENT_EPG"].clear()
        self.module["CURRENT_EPG"]["77"] = [self._placeholder(), self._game()]
        selected = self.module["get_lifecycle_program"](
            "77", "stop", when=1311.0
        )
        self.assertEqual(selected["title"], "No Event Today")

    def test_http_framework_retains_stream_ownership(self) -> None:
        handler = self.module["XCstreamProxyHandler"]
        dispatch_source = inspect.getsource(handler.do_GET)
        stream_source = inspect.getsource(handler._handle_stream)
        self.assertNotIn("wfile.close", dispatch_source)
        self.assertNotIn("connection.close", dispatch_source)
        self.assertIn("self.close_connection = True", stream_source)

    def test_http_health_response_completes_without_final_flush_error(self) -> None:
        server_class = self.module["ThreadingHTTPServer"]
        handler_class = self.module["XCstreamProxyHandler"]
        try:
            server = server_class(("127.0.0.1", 0), handler_class)
        except PermissionError:
            self.skipTest("sandbox does not permit a loopback listener")
        stderr = io.StringIO()
        try:
            with redirect_stderr(stderr):
                server_thread = threading.Thread(target=server.handle_request)
                server_thread.start()
                with socket.create_connection(server.server_address, timeout=2) as client:
                    client.sendall(
                        b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n"
                    )
                    response = b""
                    while True:
                        block = client.recv(4096)
                        if not block:
                            break
                        response += block
                server_thread.join(timeout=2)
            self.assertIn(b"200 OK", response)
            self.assertIn(f'"version": "{EXPECTED_VERSION}"'.encode(), response)
            self.assertNotIn("ValueError", stderr.getvalue())
        finally:
            server.server_close()




if __name__ == "__main__":
    unittest.main()
