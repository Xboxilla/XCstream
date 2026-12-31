"""Retained shared slate and MPEG-TS handoff coverage from the former recovery matrix."""
from __future__ import annotations
import unittest
import runpy
import tempfile
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch
from xcstream.continuity import ContinuityProfile
from xcstream.profile_fingerprint import audio_fingerprint, mux_fingerprint, video_fingerprint
from xcstream.ts_handoff import PCR_MODULUS, TSContinuityAdapter, _pcr, _write_pcr

class ContinuityCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(str(entry), run_name="xcstream_phase1g_test")

    def test_cached_slate_handoff_uses_output_offset_and_ts_mux(self) -> None:
        settings = self.module["SessionSettings"].from_config(
            self.module["Config"](), "ts",
        )
        with tempfile.TemporaryDirectory() as directory:
            asset = Path(directory) / "slate.mp4"
            asset.write_bytes(b"validated")
            with patch.dict(
                self.module["_cached_slate_remux_command"].__globals__,
                {"SLATE_ASSET_PATH": asset},
            ):
                command = self.module["_cached_slate_remux_command"](
                    settings,
                    output_args=self.module["Engine"]._mux_output_args(None, False),
                    timeline_args=["-output_ts_offset", "10.0"],
                )
        rendered = " ".join(command)
        self.assertIn("-stream_loop -1", rendered)
        self.assertIn("-output_ts_offset 10.0", rendered)
        self.assertEqual(command[command.index("-c:v") + 1], "copy")
        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertIn("-map 0:v:0 -map 0:a:0", rendered)
        self.assertNotIn("-an", command)
        self.assertIn("-f mpegts", rendered)
        self.assertNotIn("libx264", rendered)
        self.assertNotIn("libx265", rendered)

    def test_decoder_fingerprints_are_stable_and_field_sensitive(self) -> None:
        video = {"codec_name": "h264", "width": 1920, "height": 1080}
        audio = {"codec_name": "aac", "sample_rate": "48000", "channels": 2}
        first_video = video_fingerprint(video)
        self.assertEqual(first_video, video_fingerprint(dict(video)))
        self.assertNotEqual(first_video, video_fingerprint({**video, "width": 1280}))
        audio_hash = audio_fingerprint(audio)
        self.assertEqual(
            mux_fingerprint(container="mpegts", video_hash=first_video, audio_hash=audio_hash),
            mux_fingerprint(container="mpegts", video_hash=first_video, audio_hash=audio_hash),
        )


class TSContinuityAdapterTests(unittest.TestCase):
    @staticmethod
    def _packet(pid: int, cc: int, pcr: int, payload_byte: int) -> bytes:
        packet = bytearray([0xFF] * 188)
        packet[0] = 0x47
        packet[1] = (pid >> 8) & 0x1F
        packet[2] = pid & 0xFF
        packet[3] = 0x30 | (cc & 0x0F)
        packet[4] = 7
        packet[5] = 0x10
        _write_pcr(packet, 6, pcr)
        packet[12:] = bytes([payload_byte]) * (188 - 12)
        return bytes(packet)

    def test_handoff_preserves_payload_and_continues_cc_and_pcr(self) -> None:
        adapter = TSContinuityAdapter()
        original = self._packet(256, 7, 900_000, 0x11)
        self.assertTrue(adapter.observe_original(original))
        candidate = self._packet(256, 0, 100, 0x22)
        output = adapter.handoff(candidate, repeat_tables=False)
        self.assertIsNotNone(output)
        assert output is not None
        self.assertEqual(len(output), 188)
        self.assertEqual(output[3] & 0x0F, 8)
        self.assertEqual(output[12:], candidate[12:])
        rewritten_pcr = _pcr(bytearray(output))
        self.assertIsNotNone(rewritten_pcr)
        assert rewritten_pcr is not None
        self.assertGreater(rewritten_pcr[0], 900_000)
        self.assertTrue(output[5] & 0x80)

    def test_pcr_wrap_is_forward_progress_not_a_regression(self) -> None:
        adapter = TSContinuityAdapter()
        before_wrap = self._packet(256, 7, PCR_MODULUS - 100, 0x11)
        after_wrap = self._packet(256, 8, 50, 0x22)
        self.assertTrue(adapter.observe_original(before_wrap))
        self.assertTrue(adapter.observe_original(after_wrap))
        self.assertEqual(adapter.snapshot().last_pcr, 50)

        candidate = self._packet(256, 0, 100, 0x33)
        output = adapter.handoff(candidate, repeat_tables=False)
        self.assertIsNotNone(output)
        assert output is not None
        rewritten = _pcr(bytearray(output))
        self.assertIsNotNone(rewritten)
        assert rewritten is not None
        self.assertEqual(rewritten[0], 100)

    def test_partial_or_malformed_ts_fails_without_touching_media(self) -> None:
        adapter = TSContinuityAdapter()
        malformed = b"x" * 188
        self.assertFalse(adapter.observe_original(malformed))
        self.assertIsNone(adapter.handoff(b"x" * 187))
