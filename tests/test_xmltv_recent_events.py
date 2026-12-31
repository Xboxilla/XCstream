from __future__ import annotations

import inspect
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


class XMLTVRecentEventsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        entry = Path(__file__).resolve().parents[1] / "xcstream_main.py"
        cls.module = runpy.run_path(
            str(entry),
            run_name="xcstream_xmltv_recent_events_test",
        )

    def test_first_failure_is_visible_and_repeats_are_disk_only(self) -> None:
        record = self.module["_record_xmltv_refresh_failure"]
        logger = Mock()
        with patch.dict(record.__globals__, {"log": logger}):
            active = record("original XML failure detail one", False)
            active = record("original XML failure detail two", active)
        self.assertTrue(active)
        self.assertEqual(
            logger.call_args_list[0].args,
            ("original XML failure detail one", "WARN"),
        )
        self.assertEqual(
            logger.call_args_list[0].kwargs["display_msg"],
            "XMLTV update failed — NOW AIRING may be stale or unavailable; "
            "streaming unaffected",
        )
        self.assertEqual(
            logger.call_args_list[1].args,
            ("original XML failure detail two", "WARN"),
        )
        self.assertTrue(logger.call_args_list[1].kwargs["hud_silent"])

    def test_restoration_is_recent_only_and_rearms_the_warning(self) -> None:
        restore = self.module["_record_xmltv_refresh_restored"]
        with tempfile.TemporaryDirectory() as temp_dir:
            state = self.module["EmulatorState"](Path(temp_dir), 1)
            queue = Mock()
            with patch.dict(
                restore.__globals__,
                {"_state": state, "LOG_QUEUE": queue},
            ):
                self.assertFalse(restore(True))
                self.assertFalse(restore(False))
        self.assertEqual(len(state.log_history), 1)
        self.assertEqual(state.log_history[0]["level"], "INFO")
        self.assertEqual(
            state.log_history[0]["msg"],
            "XMLTV update restored — NOW AIRING refreshed",
        )
        queue.put.assert_not_called()

    def test_refresh_loop_routes_all_xmltv_failure_surfaces_through_episode_gate(self) -> None:
        source = inspect.getsource(self.module["EPGEngine"].refresh_cache_loop)
        self.assertNotIn("xml_not_found_once", source)
        self.assertGreaterEqual(
            source.count("_record_xmltv_refresh_failure("),
            5,
        )
        self.assertIn("_record_xmltv_refresh_restored(", source)


if __name__ == "__main__":
    unittest.main()
