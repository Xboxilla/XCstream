"""More than one provider: the list, Setup, and the real program with two made-up providers."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from made_up_provider import FFMPEG, Provider, Program as Base, free_port
from test_players import XtreamSource
from test_setup_fullscreen import Config, Fixture, SetupApplication, SizedOutput
from prompt_toolkit.input import create_pipe_input
from xcstream import providers


class ListTests(unittest.TestCase):
    def test_what_is_a_list_of_providers(self):
        good = [dict(name="Two", folder="two"), dict(name="Three", folder="three-2")]
        self.assertEqual(providers.check(good), good)
        for bad in ({}, "x", [1], [{}], [dict(name="", folder="a")], [dict(name="A", folder="../a")], [dict(name="A", folder="a/b")],
                    [dict(name="A", folder="a", more=1)], [good[0], good[0]], [dict(name="A", folder=f"a{i}") for i in range(20)]):
            with self.assertRaises(ValueError, msg=bad):
                providers.check(bad)

    def test_folders_are_new_and_safe(self):
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "XCstream.json"
            self.assertEqual(providers.new_folder("My Têst / Provider!", config, []), "my-t-st-provider")
            self.assertEqual(providers.new_folder("日本", config, []), "provider")
            (Path(d) / "providers" / "two").mkdir(parents=True)   # one that was removed. Its login must not come back
            self.assertEqual(providers.new_folder("Two", config, []), "two-2")
            self.assertEqual(providers.new_folder("Two", config, [dict(name="Two", folder="two-2")]), "two-3")

    def test_names_and_ports(self):
        self.assertEqual(providers.clean_name("  My \x1b[2J  one "), "My [2J one")
        for bad in ("", "  ", "\n", "x" * 41):
            with self.assertRaises(ValueError):
                providers.clean_name(bad)
        self.assertEqual(providers.free_ports({5004, 5005}), (5006, 5007))
        self.assertEqual(providers.free_ports({5004, 5005, 5007}), (5008, 5009))

    def test_settings_of_the_first_are_not_for_the_others(self):
        with patch.dict(os.environ, {"XC_XTREAM_PASSWORD": "word", "XC_PROXY_PORT": "5004", "XC_M3U_PATH": "/a", "XC_BUFFER_DIR": "/b", "XC_M3U_HOST": "nas", "XC_STANDARD_M3U_ENABLED": "false", "XC_HDHOMERUN": "1"}), \
                patch.object(providers.Providers, "keep"):
            all_ = providers.Providers("/c/XCstream.json", [dict(name="Two", folder="two")], ["x"])
            env = all_.environment(all_.all[0])
        self.assertEqual({k: v for k, v in env.items() if k.startswith("XC_")}, {"XC_M3U_HOST": "nas"})
        self.assertEqual((env["XCSTREAM_PROVIDER"], env["HOME"]), ("Two", str(Path("/c/providers/two"))))

    def one(self, code, settings="{}", **env):
        """A provider whose program is `code`, until it stopped once or runs."""
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        where = Path(d) / "providers" / "two"
        where.mkdir(parents=True)
        (where / "XCstream.json").write_text(settings)
        with patch.dict(os.environ, env):
            all_ = providers.Providers(Path(d) / "XCstream.json", [dict(name="Two", folder="two")], [sys.executable, "-c", code])
            p, end = all_.all[0], time.time() + 20
            while p.state == "Starting" and time.time() < end:
                time.sleep(0.05)
            state, why, address = p.state, p.why, p.address
            all_.stop()
        return state, why, address

    def test_why_one_stopped(self):
        state, why, _ = self.one("print('port 5 is in use'); print(chr(27) + '[?25h' + chr(27) + '[2J' + chr(27) + '[H', end='')")
        self.assertEqual((state, why), ("Stopped", "port 5 is in use"))
        for bad in ("[1]", "nothing", '{"dashboard_port": "many"}'):
            state, why, _ = self.one("", bad)
            self.assertEqual(state, "Stopped", bad)
            self.assertIn("settings", why)

    def test_address_from_the_environment(self):
        self.assertEqual(self.one("", '{"dashboard_port": 7}', XC_SERVER_HOST="127.0.0.2")[2], ("127.0.0.2", 7))

    def test_media_tools_given_as_options(self):
        with patch.object(providers.Providers, "keep"):
            all_ = providers.Providers("/c/XCstream.json", [dict(name="Two", folder="two")], ["x"], tools=("/a/ffmpeg", "/a/ffprobe"))
        self.assertEqual([all_.environment(all_.all[0])[k] for k in ("XC_FFMPEG_PATH", "XC_FFPROBE_PATH")], ["/a/ffmpeg", "/a/ffprobe"])

    def test_tabs_fit_and_keys(self):
        from types import SimpleNamespace
        import xcstream_main as m
        others = [SimpleNamespace(number=i, name=f"Provider number {i} " + "x" * 20, lines="0/5", state="Running") for i in range(2, 10)]
        with patch.object(m, "_PROVIDERS", SimpleNamespace(all=others)), patch.object(m, "CFG", m.Config(provider_name="Mine"), create=True), \
                patch.object(m, "_lines_in_use", lambda: "1/5"), patch.object(m, "_hud_provider", 1), patch.object(m, "_hud_page", "LIVE"):
            for m._hud_provider in (1, 9):
                for columns in (90, 120, 400):
                    text = m._provider_tabs(columns)
                    self.assertLessEqual(m._terminal_width(text), columns)
                    self.assertIn(" 9 ", m.strip_ansi(text))
                    self.assertIn("\x1b[7m\x1b[97m " + str(m._hud_provider) + " " + ("Mine" if m._hud_provider == 1 else "Pro"), text)
            m._hud_provider = 1
            keys = iter(["\x1b[C\x1b[Cv"])
            with patch.object(m, "_terminal_protection", SimpleNamespace(key=lambda s: next(keys, "")), create=True), patch.object(m, "_hud_keys", True):
                self.assertFalse(m._hud_wait(1))
            self.assertEqual((m._hud_provider, m._hud_page), (3, "VOD"))
            m._hud_key("\x1b[D"), m._hud_key("\x1b[D"), m._hud_key("\x1b[D")
            self.assertEqual(m._hud_provider, 9)

    def test_twenty_tabs(self):
        from types import SimpleNamespace
        import xcstream_main as m
        for busy in ("0/5", "12/64", "Not in Coaxial any more"):
            others = [SimpleNamespace(number=i, name=f"Provider {i}", lines=busy, state="Running") for i in range(2, 21)]
            with patch.object(m, "_PROVIDERS", SimpleNamespace(all=others)), patch.object(m, "CFG", m.Config(provider_name="Mine"), create=True), \
                    patch.object(m, "_lines_in_use", lambda: "1/5"), patch.object(m, "_hud_provider", 1):
                for number in range(1, 21):
                    self.assertEqual(m._hud_provider, number)
                    for columns in (60, 80, 120, 250):
                        text = m._provider_tabs(columns)
                        self.assertLessEqual(m._terminal_width(text), columns, (number, columns))
                        self.assertIn(f"\x1b[7m\x1b[97m {number} " + ("Mine" if number == 1 else "Pro"), text)
                    m._hud_key("\x1b[C")
                self.assertEqual(m._hud_provider, 1)   # around

    def test_setup_does_not_open_empty_over_other_providers(self):
        import argparse
        import xcstream_main as m
        others = [dict(name="Two", folder="two")]
        with tempfile.TemporaryDirectory() as d, patch.object(m, "terminal_setup") as opened:
            path = Path(d) / "XCstream.json"
            for settings in (dict(providers=[dict(others[0], more=1)]), dict(providers=others, proxy_port="many")):
                for setup in (True, False):
                    path.write_text(json.dumps(settings))
                    with self.assertRaises(ValueError) as failed:
                        m._load_launch_config(argparse.Namespace(config=str(path), headless=False, setup=setup), interactive=True)
                    self.assertIn("providers", str(failed.exception))
            good = json.dumps(dict(providers=others), indent=2)
            for text in (good.replace("]", "],,"), good[:-3], "\ufeff" + good):
                path.write_text(text)
                for setup in (True, False):
                    with self.assertRaises(ValueError):
                        m._load_launch_config(argparse.Namespace(config=str(path), headless=False, setup=setup), interactive=True)
                self.assertEqual(path.read_text(), text)
            self.assertFalse(opened.called)
            for text in ("", "{,", '{"providers": [],,}'):   # nothing to lose
                path.write_text(text)
                opened.side_effect = lambda *a, **k: None
                m._load_launch_config(argparse.Namespace(config=str(path), headless=False, setup=True), interactive=True)
            self.assertEqual(opened.call_count, 3)

    def test_one_that_was_just_added_and_not_saved_is_dropped(self):
        import xcstream_main as m
        for before in (False, True):
            with tempfile.TemporaryDirectory() as d:
                main = Path(d) / "XCstream.json"
                main.write_text(json.dumps(dict(providers=[dict(name="Two", folder="two"), dict(name="Three", folder="three")])))
                with patch.object(m, "terminal_setup"):
                    at = m._setup_other_provider(main, "Two", "two", {}, added=not before)
                self.assertEqual([p["name"] for p in json.loads(main.read_text())["providers"]], ["Two", "Three"] if before else ["Three"])
                self.assertEqual((at["message"], (main.parent / "providers").exists()), ("", True) if before else ("Two was not added.", False))

    def test_a_damaged_file_is_named_and_kept(self):
        import argparse
        import xcstream_main as m
        from prompt_toolkit.input import DummyInput
        from xcstream.setup import SetupSession
        for text, setup in (("{,", True), ("{,", False), (json.dumps(dict(proxy_port="many")), False)):
            with tempfile.TemporaryDirectory() as d, patch.object(m, "terminal_setup", side_effect=KeyboardInterrupt) as opened:
                path = Path(d) / "XCstream.json"
                path.write_text(text)
                self.assertRaises(KeyboardInterrupt, m._load_launch_config, argparse.Namespace(config=str(path), headless=False, setup=setup), interactive=True)
                said = opened.call_args.kwargs["unread"]
                self.assertEqual(said, f"XCstream.json cannot be read. Saving here replaces it. {'Q' if setup else 'Ctrl+C'} leaves it as it is.")
                session = SetupSession(Config(), path, lambda c: None)
                ui = SetupApplication(session, first_run=True, unread=said, terminal_input=DummyInput(), terminal_output=SizedOutput())
                ui.back()
                self.assertEqual((ui.message, path.read_text()), (said, text))
                ui.commit(session.candidate)
                kept, = Path(d).glob("XCstream.json.bak-*")
                self.assertEqual((kept.read_text(), json.loads(path.read_text())["proxy_port"]), (text, 5004))
                ui.worker.shutdown(wait=False)

    def test_one_with_a_wrong_value_keeps_its_ports(self):
        import xcstream_main as m
        with tempfile.TemporaryDirectory() as d, patch.object(m, "terminal_setup") as opened:
            main = Path(d) / "XCstream.json"
            main.write_text(json.dumps(dict(providers=[dict(name="Two", folder="two")])))
            path = Path(d) / "providers" / "two" / "XCstream.json"
            path.parent.mkdir(parents=True)
            for ports, kept in (((7006, 7007), (7006, 7007)), ((5004, 7), (5006, 5007)), (([1], 7), (5006, 5007))):
                path.write_text(json.dumps(dict(proxy_port=ports[0], dashboard_port=ports[1], available_tuners="many")))
                m._setup_other_provider(main, "Two", "two", {})
                current = opened.call_args.args[0]
                self.assertEqual((current.proxy_port, current.dashboard_port), kept)

    def test_ports_follow_those_of_the_first(self):
        import xcstream_main as m
        for settings, env, then in ((dict(), {}, (5006, 5007)), (dict(proxy_port=6004, dashboard_port=6005), {}, (6006, 6007)), (dict(), dict(XC_PROXY_PORT="7004", XC_DASHBOARD_PORT="7005"), (7006, 7007))):
            with tempfile.TemporaryDirectory() as d, patch.object(m, "terminal_setup") as opened, patch.dict(os.environ, env):
                main = Path(d) / "XCstream.json"
                main.write_text(json.dumps(dict(settings, providers=[dict(name="Two", folder="two")])))
                m._setup_other_provider(main, "Two", "two", {})
                self.assertEqual((opened.call_args.args[0].proxy_port, opened.call_args.args[0].dashboard_port), then)

    def test_a_bad_list_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "a.json"
            path.write_text(json.dumps(dict(providers=[dict(name="A", folder="../..")])))
            with self.assertRaises(ValueError):
                Config.load(str(path), strict=True)


class SetupTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def keys(self, *keys, others=True, **more):
        with create_pipe_input() as pipe:
            ui = SetupApplication(self.session, terminal_input=pipe, terminal_output=SizedOutput(), others=others, **more)
            run = asyncio.create_task(ui.app.run_async())
            await asyncio.sleep(0.3)
            for key in keys:
                pipe.send_text(key)
                for _ in range(100):
                    await asyncio.sleep(0.02)
                    if run.done() or not (ui.task and not ui.task.done()):
                        break
                await asyncio.sleep(0.15)
            if not run.done():
                ui.app.exit()
            await run
            ui.worker.shutdown(wait=False)
        return ui

    async def test_add_rename_and_remove(self):
        ui = await self.keys()
        self.assertEqual((ui.screen.name, [row[0] for row in ui.entries()][-2:]), ("Setup", ["Add Provider", "Initial Setup"]))   # one provider: its menu
        ui = await self.keys("6", "Second\r")
        self.assertEqual(ui.other, dict(name="Second", folder="second"))
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["providers"], [ui.other])
        self.session.original = self.session.candidate
        ui = await self.keys()   # several: the list of them, and no menu that looks as if it counted for all
        self.assertEqual((ui.screen.name, [row[0] for row in ui.entries()]), ("Providers", ["Provider 1", "Second", "Add Provider", "Initial Setup"]))
        ui = await self.keys("1", "1", "Main\r")
        self.assertEqual((ui.screen.name, self.session.candidate.provider_name), ("Provider", "Main"))
        ui = await self.keys("3", "main\r")
        self.assertIsNone(ui.other)   # the name is taken
        ui = await self.keys("2")   # what was changed for the first is saved on the way to the other
        self.assertEqual((ui.other["name"], json.loads(self.path.read_text())["provider_name"]), ("Second", "Main"))

    def other(self, added=False):
        """Setup of a second provider, whose name was typed a moment ago or longer ago."""
        self.main = self.root / "XCstream.json"
        Config(provider_name="One", providers=[dict(name="Two", folder="two")]).write_to(self.main)
        self.session.path = self.path = providers.settings(self.main, "two")
        self.entry = dict(main=Config.load(str(self.main)), main_path=self.main, folder="two", added=added)
        return dict(others=False, provider="Two", entry=self.entry)

    async def test_every_provider_has_the_same_page(self):
        names = ["Name", "Source", "Guide", "Tuners", "User name", "Password", "Advanced"]
        self.session.candidate = Config(**{**vars(self.session.candidate), "providers": [dict(name="Two", folder="two")]})
        ui = await self.keys("1")
        self.assertEqual([row[0] for row in ui.entries()], names)
        ui = await self.keys("1", "2", "2", str(self.m3u) + "\r")
        self.assertEqual(ui.screen.name, "Provider")   # back on it
        ui = await self.keys("1", "3", "3")
        self.assertEqual((ui.screen.name, ui.message), ("Provider", "Guide: None"))
        ui = await self.keys("1", "7")
        self.assertEqual((ui.screen.name, ui.message), ("Setup", "These are the settings of Provider 1."))
        more = self.other()
        ui = await self.keys(**more)
        self.assertEqual([row[0] for row in ui.entries()], [*names, "Remove"])
        for keys in (("7", "\x1b"), ("2", "\x1b"), ("4", "3\r")):
            self.assertEqual((await self.keys(*keys, **more)).screen.name, "Provider")
        before = self.main.read_bytes()
        ui = await self.keys("1", "Other\r", "5", "Second_One\r", "6", **more)
        word = ui.cfg.player_password
        self.assertRegex(word, "^[a-z2-9]{7}$")
        self.assertEqual([row[1] for row in ui.entries()][4:6], ["second_one", word])
        self.assertEqual((self.main.read_bytes(), self.path.exists()), (before, False))   # not before it is saved
        ui = await self.keys("1", "Other\r", "s", "\r", **more)
        self.assertTrue(ui.saved)
        self.assertEqual(json.loads(self.main.read_text())["providers"], [dict(name="Other", folder="two")])
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved["player_user"], saved["player_password"]), ("second_one", word))
        self.assertTrue((await self.keys("8", **more)).removed)

    async def test_user_names_that_are_taken(self):
        from xcstream import frontdoor
        more = self.other()
        for bad in ("one", "xcstream", "a", "live", "a b", "x" * 31):
            ui = await self.keys("5", bad + "\r", **more)
            self.assertEqual((ui.warning, self.session.candidate.player_user), (True, ""), bad)
        await self.keys("5", "tv\r", "5", "-\r", **more)
        self.assertEqual(self.session.candidate.player_user, "")
        for bad in ("two", "tv"):   # the first cannot have either name of the second
            self.assertRaises(ValueError, frontdoor.typed_user, bad, self.entry["main"], [dict(name="Two", folder="two", user="tv")])
        self.assertEqual(providers.new_folder("TV", self.main, [], taken=("tv",)), "tv-2")

    async def test_password_and_links_of_one_that_is_not_saved(self):
        ui = await self.keys("7", "2", **self.other(True), endpoint_urls=lambda c: [("M3U", "http://h")])
        text = "".join(t for _, t in ui.body())
        self.assertIn("Password: made when you save", text)
        self.assertNotIn("http://h", text)

    async def test_leaving_one_that_was_just_added(self):
        for key in ("\x1b", "q"):
            ui = await self.keys(**self.other(True))
            self.assertIn("Q Cancel", ui.footer_parts())
            with patch.object(SetupApplication, "request_quit", autospec=True, side_effect=SetupApplication.request_quit) as left:
                ui = await self.keys(key, **self.other(True))
            self.assertEqual((left.call_count, ui.screen.name, ui.saved), (1, "Provider", False))   # at once, without a question

    async def test_folders_it_was_given_are_not_custom(self):
        self.session.path = self.root / "providers/two/XCstream.json"
        where = self.session.path.parent
        self.session.candidate = Config(buffer_dir=str(where / "buffer"), log_file=str(where / "XCstream.log"), player_password="abc1234", proxy_port=5006, dashboard_port=5007)
        await self.keys(others=False, provider="Two")
        said = self.session.summaries()
        self.assertEqual((said["Network"], said["Advanced"]), ("Default", "Default"))
        self.session.candidate.log_file = "/other"
        self.assertEqual(self.session.summaries()["Advanced"], "Custom")

    async def test_only_the_first_has_others(self):
        ui = await self.keys(others=False)
        self.assertNotIn("Providers", [row[0] for row in ui.entries()])


@unittest.skipUnless(FFMPEG, "needs FFmpeg")
class RunningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.two, cls.ports = Provider(b""), (free_port(), free_port())

        class Main(XtreamSource):
            @classmethod
            def source(inner):
                where = inner.dir / "providers" / "two"
                where.mkdir(parents=True)
                (where / "XCstream.json").write_text(json.dumps(dict(
                    player_password="any", proxy_port=cls.ports[0], dashboard_port=cls.ports[1], available_tuners=3, buffer_dir=str(where / "buffer"), log_file=str(where / "log"),
                    ffmpeg_path=FFMPEG, ffprobe_path=str(Path(FFMPEG).with_name("ffprobe")), live_source="xtream", xtream_server=cls.two.here,
                    xtream_username="me", xtream_password="word", epg_source="xtream")))
                return dict(XtreamSource.source.__func__(inner), provider_name="One", providers=[dict(name="Two", folder="two")])
        cls.main, cls.make = Main, staticmethod(lambda inner: Main.__dict__["source"].__func__(inner))
        cls.addClassCleanup(cls.two.server_close)
        cls.addClassCleanup(cls.two.shutdown)
        Main.setUpClass()
        cls.addClassCleanup(Main.tearDownClass)
        cls.wait(lambda: cls.lines() == "0/3")

    @classmethod
    def lines(cls):
        try:
            tuners = json.loads(Base.get("/api/status.json", cls.ports[1])[1])["tuners"]
            return f"{sum(t['status'] not in ('IDLE', 'DEAD') for t in tuners)}/{len(tuners)}"
        except OSError:
            return ""

    @staticmethod
    def wait(what, seconds=60):
        end = time.time() + seconds
        while not what():
            if time.time() > end:
                raise AssertionError("it did not happen")
            time.sleep(0.3)

    def test_each_has_its_own_and_one_that_ends_comes_back(self):
        c, r = Base.open("/movie/a/b/9.mp4", self.ports[1])
        self.assertEqual((r.status, self.lines()), (200, "1/3"))
        self.assertFalse(self.main.provider.asked)
        for port in (self.ports[1], self.main.web):
            for query in ("", "?lines=1", "?key=", "?columns=100&page=VOD&key=wrong"):
                self.assertEqual(Base.get("/api/screen" + query, port)[0], 404)   # for the first one only, which has the key
        r.close(), c.close()
        import psutil
        kid = next(p for p in psutil.Process(self.main.program.pid).children() if "--headless" in p.cmdline())
        kid.kill()
        self.wait(lambda: self.lines() == "")
        self.assertEqual(self.main.get("/player_api.php?username=a&password=b")[0], 200)   # no matter to the first
        self.wait(lambda: self.lines() == "0/3")

    def test_others_end_with_the_first_even_when_it_is_killed(self):
        import psutil

        class Again(XtreamSource):
            source = classmethod(self.make)
        ports, type(self).ports = self.ports, (free_port(), free_port())
        try:
            Again.setUpClass()
            self.wait(lambda: self.lines() == "0/3")
            kids = [p for p in psutil.Process(Again.program.pid).children(recursive=True) if "--headless" in p.cmdline()]
            self.assertEqual(len(kids), 1)
            Again.program.kill()
            self.assertFalse(psutil.wait_procs(kids, 40)[1])
        finally:
            type(self).ports = ports
            Again.tearDownClass()


if __name__ == "__main__":
    unittest.main()
