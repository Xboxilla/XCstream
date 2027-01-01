"""Coaxial as the source: its answer, Setup, and the real program with a made-up Coaxial in front of made-up providers."""
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from made_up_provider import FFMPEG, FILE, ROOT, Provider, Program, free_port
from test_setup_fullscreen import Config, Fixture, SizedOutput
from test_providers import SetupTests as Keys
from xcstream import coaxial, providers


def entry(*rows, **more):
    """What /api/settings of Coaxial answers. Nothing with "secret" in it may ever be kept or shown here."""
    return {"player": {"user": "me", "password": "", "password_set": True}, "ui": {"port": 8195, "log_level": "normal"},
            "vpn": {"vpn_service_provider": "secret-vpn", "extra": {}},
            "providers": [dict(name=name, url="http://secret.test", user="secret-user", password="", password_set=True, port=port, connections=lines, live_tv="ts", advanced={})
                          for name, port, lines in rows], **more}


class Page(http.server.ThreadingHTTPServer):
    """Coaxial's page. `says` is its answer: a dictionary, or bytes as they are."""
    daemon_threads = True

    def __init__(self, says, port=0):
        page = self

        class Answer(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                page.asked.append(self.path)
                body = page.says if isinstance(page.says, bytes) else json.dumps(page.says).encode()
                self.send_response(page.status)
                for k, v in (("Content-Length", len(body)), *page.headers):
                    self.send_header(k, str(v))
                self.end_headers()
                time.sleep(page.slow)
                self.wfile.write(body)
        super().__init__(("127.0.0.1", port), Answer)
        self.says, self.status, self.headers, self.slow, self.asked = says, 200, (), 0, []
        self.where = "127.0.0.1:%d" % self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, *a):
        pass

    def end(self):
        self.shutdown()
        self.server_close()


class AnswerTests(unittest.TestCase):
    def page(self, says):
        page = Page(says)
        self.addCleanup(page.end)
        return page

    def test_addresses(self):
        for text, then in (("nas", "nas:8195"), (" NAS:81 ", "nas:81"), ("http://nas:81/", "nas:81"), ("http://nas", "nas:8195"), ("10.0.0.5", "10.0.0.5:8195"),
                           ("my_coaxial", "my_coaxial:8195"), ("fd00::5", "[fd00::5]:8195"), ("[fd00::5]:81", "[fd00::5]:81"), ("http://[fd00:0::5]/", "[fd00::5]:8195")):
            self.assertEqual(coaxial.address(text), then)
            self.assertEqual(coaxial.address(then), then)
        for bad in ("", " ", "https://nas", "ftp://nas", "http://me:word@nas", "nas/page", "nas?a=1", "nas#a", "nas:0", "nas:99999", "nas:x", "a b", "300.1.1.1", "1.2.3", "fe80::1%eth0", "-a", "a\nb"):
            with self.assertRaises(ValueError, msg=bad) as failed:
                coaxial.address(bad)
            self.assertEqual(str(failed.exception), coaxial.TYPE_IT)

    def test_what_it_says(self):
        for lines, then in ((3, 3), ("3", 3), ("", 0), (None, 0), (0, 0), (999, 999)):
            a = coaxial.ask(self.page(entry(("One", 8095, lines), ("Two", 8096, 1))).where)
            self.assertEqual(a.providers[0].connections, then, lines)
            self.assertEqual(a.fields(a.providers[0], "w")["coaxial_tuners"], min(then, 64))
        self.assertNotIn("secret", repr(vars(a)))
        self.assertEqual(a.fields(a.providers[1], "w"), dict(live_source="xtream", coaxial=a.where, coaxial_provider="Two", coaxial_tuners=1, xtream_server="http://127.0.0.1:8096",
                                                             xtream_username="me", xtream_password="w"))
        self.assertEqual(coaxial.ask(self.page(entry(("One", "8095", 1))).where).providers[0].port, 8095)

    def test_what_cannot_be_used(self):
        good = ("One", 8095, 1)
        for says, why in ((b"<html>", coaxial.NOT_IT), (b"[1]", coaxial.NOT_IT), (b"[" * 60000, coaxial.NOT_IT), (b"", coaxial.NOT_IT), ({"app": "other", "providers": []}, coaxial.NOT_IT),
                          ({"providers": [], "player": {}}, coaxial.NOT_IT), (b" " * (1 << 20) + json.dumps(entry(good)).encode(), coaxial.NOT_IT), (entry(good, providers={}), coaxial.NOT_IT),
                          (entry(good, player=None), coaxial.NOT_IT), (entry(mode="socks5"), coaxial.SOCKS5), (entry(), coaxial.EMPTY), (entry(good, providers=["x"]), coaxial.ODD),
                          (entry(good, player={"user": ""}), coaxial.ODD), (entry(good, player={"user": "x\n"}), coaxial.ODD),
                          *((entry(row), coaxial.ODD) for row in (("", 1, 1), ("a\x1b", 1, 1), ("x" * 41, 1, 1), (5, 1, 1), ("a", 0, 1), ("a", 65536, 1), ("a", "", 1), ("a", True, 1),
                                                                  ("a", 1, -1), ("a", 1, "many"), ("a", 1, 1.5), ("a", 1, True))),
                          (entry(good, ("one", 2, 1)), coaxial.ODD), (entry(good, ("Two", 8095, 1)), coaxial.ODD)):
            with self.assertRaises(ValueError, msg=says) as failed:
                coaxial.ask(self.page(says).where)
            self.assertEqual(str(failed.exception), why, str(says)[:80])

    def test_an_old_one_and_a_redirect(self):
        other = self.page(entry(("One", 1, 1)))
        for status, headers in ((404, ()), (302, [("Location", f"http://{other.where}/api/settings")])):
            page = self.page(entry(("One", 1, 1)))
            page.status, page.headers = status, headers
            with self.assertRaisesRegex(ValueError, "not the page of Coaxial"):
                coaxial.ask(page.where)
        self.assertEqual(other.asked, [])

    def test_nothing_there_or_silent(self):
        page = self.page(entry(("One", 1, 1)))
        page.slow = 3
        with patch.object(coaxial, "SECONDS", 1):
            for where in (page.where, "127.0.0.1:%d" % free_port()):
                began = time.monotonic()
                with self.assertRaises(ValueError) as failed:
                    coaxial.ask(where)
                self.assertEqual(str(failed.exception), coaxial.SILENT_HERE)
                self.assertLess(time.monotonic() - began, 2)


class StartTests(unittest.TestCase):
    """What a start makes of the settings, without the program."""

    def setUp(self):
        import xcstream_main as m
        self.m, folder = m, tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "XCstream.json"
        self.page = Page(entry(("One", 8095, 3)))
        self.addCleanup(self.page.end)
        self.addCleanup(setattr, m, "_COAXIAL_GONE", False)

    def config(self, port=8095, **more):
        return self.m.Config(**{**dict(live_source="xtream", coaxial=self.page.where, coaxial_provider="One", coaxial_tuners=3, xtream_server=f"http://127.0.0.1:{port}",
                                       xtream_username="old", xtream_password="known"), **more})

    def start(self, cfg, save=True):
        if save:
            cfg.write_to(self.path)
        return self.m._use_coaxial(cfg, self.path), (json.loads(self.path.read_text()) if save else None), " ".join(text for _, text in self.m._COAXIAL_SAID)

    def test_its_lines_count_and_what_was_chosen_here_is_kept(self):
        for lines, now in ((3, 3), ("2", 2), (999, 64), ("", 7), (None, 7)):
            self.page.says = entry(("One", 8095, lines))
            cfg, saved, _ = self.start(self.config(available_tuners=7, upstream_user_agent="Mine"))
            self.assertEqual((cfg.available_tuners, cfg.upstream_user_agent), (now, ""), lines)
            self.assertEqual((saved["available_tuners"], saved["upstream_user_agent"]), (7, "Mine"))
            self.assertEqual((cfg.xtream_username, saved["xtream_username"], saved["xtream_password"]), ("me", "me", "known"))
        self.page.end()
        cfg, _, said = self.start(self.config(available_tuners=7))
        self.assertEqual((cfg.available_tuners, cfg.xtream_username), (3, "old"))   # the last known
        self.assertIn("Going on with the last known", said)
        self.assertNotIn("known.", said)
        back = self.config(available_tuners=7, upstream_user_agent="Mine", **{**coaxial.LEFT})   # another source
        self.assertIs(self.m._use_coaxial(back, self.path), back)

    def test_renamed_keeps_its_place_and_a_typed_name_stays(self):
        self.page.says = entry(("Uno", 8095, 3), ("Two", 8096, 1))
        for name, then in (("", "Uno"), ("One", "Uno"), ("Mine", "Mine")):
            cfg, saved, said = self.start(self.config(provider_name=name))
            self.assertEqual((cfg.provider_name, saved["provider_name"], cfg.coaxial_provider), (then, then, "Uno"))
            self.assertIn("Coaxial also has Two.", said)
            self.assertEqual(cfg.providers, [])

    def test_others_renamed(self):
        self.page.says = entry(("One", 8095, 3), ("Zwei", 8096, 1), ("Drei", 8097, 1))
        listed = [dict(name="Two", folder="two"), dict(name="Mine", folder="three")]
        for folder, name, port in (("two", "Two", 8096), ("three", "Three", 8097)):
            self.config(port, coaxial_provider=name, provider_name=name).write_to(providers.settings(self.path, folder))
        cfg, saved, said = self.start(self.config(provider_name="One", providers=listed))
        self.assertEqual(saved["providers"], [dict(name="Zwei", folder="two"), dict(name="Mine", folder="three")])
        self.assertEqual(cfg.providers, saved["providers"])
        self.assertNotIn("also has", said)

    def test_removed_there(self):
        for rows in ((("Two", 8096, 1),), (("Two", 8095, 1),), ()):   # also when one that is here as well has its port now, or nothing is left
            self.page.says = entry(*rows)
            self.config(8096, coaxial_provider="Two").write_to(providers.settings(self.path, "two"))
            cfg, saved, said = self.start(self.config(providers=[dict(name="Two", folder="two")]))
            self.assertTrue(self.m._COAXIAL_GONE, rows)
            self.assertIn("One: Not in Coaxial any more", said)
            self.assertEqual((cfg.xtream_server, saved["xtream_server"], saved["xtream_username"]), ("http://127.0.0.1:8095", "http://127.0.0.1:8095", "old"))
            self.assertEqual(self.m._lines_in_use(), coaxial.GONE)

    def test_from_the_environment_alone(self):
        self.page.says = entry(("One", 8095, 2), ("Two", 8096, 1))
        with patch.dict(os.environ, {"XC_COAXIAL": self.page.where, "XC_COAXIAL_PASSWORD": "word", "XC_AVAILABLE_TUNERS": "9"}):
            cfg = self.m.Config.load(str(self.path), strict=True)
            cfg, _, said = self.start(cfg, save=False)
        self.assertEqual((cfg.live_source, cfg.coaxial_provider, cfg.available_tuners, cfg.xtream_username, cfg.xtream_password), ("xtream", "One", 2, "me", "word"))
        self.assertFalse(self.path.exists())
        self.assertIn("also has Two", said)
        with patch.dict(os.environ, {"XC_COAXIAL": self.page.where}):
            # The password of some other login is not sent there
            with self.assertRaisesRegex(ValueError, "XC_COAXIAL_PASSWORD"):
                coaxial.at_start(self.m.Config.load(str(self.path), strict=True))
            self.config(xtream_server="http://provider.test", coaxial="").write_to(self.path)
            with self.assertRaisesRegex(ValueError, "XC_COAXIAL_PASSWORD"):
                coaxial.at_start(self.m.Config.load(str(self.path), strict=True))
        with patch.dict(os.environ, {"XC_COAXIAL_PASSWORD": "other"}):
            self.config().write_to(self.path)
            cfg, saved, _ = self.start(self.m.Config.load(str(self.path), strict=True), save=False)
            self.assertEqual((cfg.xtream_password, json.loads(self.path.read_text())["xtream_password"]), ("other", "known"))
        with patch.dict(os.environ, {"XC_XTREAM_SERVER": "http://other"}):
            self.config().write_to(self.path)
            self.assertFalse(coaxial.used(self.m.Config.load(str(self.path), strict=True)))

    def test_a_login_of_another_server_is_not_what_was_known(self):
        self.page.end()
        with patch.object(coaxial, "WAIT", 0), self.assertRaises(ValueError):   # it would go around the VPN
            coaxial.at_start(self.config(xtream_server="http://provider.test:80"), password="word")

    def test_both_started_at_once(self):
        self.page.says = entry()
        with patch.object(coaxial.time, "sleep", lambda s: setattr(self.page, "says", entry(("One", 8095, 1)))):
            self.assertEqual(coaxial.at_start(self.config(coaxial_provider="", xtream_server=""), password="word")[1].name, "One")

    def test_not_handed_to_the_others(self):
        self.assertTrue(providers.OWN.match("XC_COAXIAL") and providers.OWN.match("XC_COAXIAL_PASSWORD"))

    def test_what_waits(self):
        m, busy = self.m, [False]
        with patch.object(coaxial, "QUIET", 1), patch.object(m, "_COAXIAL_QUIET", coaxial.Quiet(lambda: busy[0], threading.Event())), patch.object(m, "UPSTREAM_LINEUP", {"a": 1}):
            self.assertFalse(m._downloads_wait("m3u"))
            busy[0] = True
            self.assertTrue(m._downloads_wait("m3u") and m._downloads_wait("xml"))
            m.UPSTREAM_LINEUP = {}
            self.assertEqual((m._downloads_wait("m3u"), m._downloads_wait("xml")), (False, True))   # no lineup at all
            busy[0] = False
            time.sleep(1.1)
            self.assertFalse(m._downloads_wait("xml"))
        self.assertFalse(m._downloads_wait("m3u"))   # other sources


    def test_catch_up_right_after_a_moment_of_live(self):
        from types import SimpleNamespace
        from xcstream import players

        def waited(cfg, played, pause=0, number="71"):
            with tempfile.TemporaryDirectory() as d:
                p = players.Players(cfg, d, "http://e", take=lambda name: 1, give=lambda t: None, rename=lambda t, n: None, free=lambda: True, guide=None)
                p.source, p.numbers, p.streams = SimpleNamespace(hide=str, title=lambda *a: ""), {"71": "a", "5": "b"}, {"a": "A", "b": "B"}
                clock, slept = [100.0], []
                with patch.object(players, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=slept.append)), patch.object(players, "pass_through"):
                    with p.engine("http://e/engine/a?A"):
                        clock[0] += played
                    clock[0] += pause
                    handler = SimpleNamespace(client_address=("10.0.0.1", 1), headers={"Host": "x"}, path="/", send_header=None, wfile=None)
                    p.play(handler, "catch-up", number + " 2026-01-02:03-04", "http://provider")
                return round(sum(slept), 1)
        cfg = self.config()
        self.assertEqual((waited(cfg, 0.5), waited(cfg, 0.5, 0.4)), (0.6, 0.2))
        for more in (dict(played=0.5, pause=1), dict(played=7), dict(played=0.5, number="5")):
            self.assertEqual(waited(cfg, **more), 0, more)
        self.assertEqual(waited(self.config(coaxial=""), 0.5), 0)   # other sources

    def test_names_of_groups_wait_too(self):
        from types import SimpleNamespace
        from xcstream import players
        asked, busy = [], threading.Event()
        busy.set()
        with tempfile.TemporaryDirectory() as d:
            p = players.Players(SimpleNamespace(), d, "http://e", take=None, give=None, rename=None, free=None, guide=None, wait=busy.is_set)
            p.source = SimpleNamespace(ask=lambda action: asked.append(action) or [])
            with patch.object(players, "RENAMED", 0.1), patch.object(players, "time", SimpleNamespace(sleep=lambda s: time.sleep(0.05))):
                p.learn_groups()
                time.sleep(0.5)
                self.assertEqual(len(asked), 1)   # the first at the start does not wait
                busy.clear()
                time.sleep(0.5)
                self.assertGreater(len(asked), 1)
                busy.set()   # the thread stays, and asks nobody any more
                time.sleep(0.2)


# The screens that are reached by the menu, as with one provider. With several they are the same, on the page of each.
BY_MENU = patch("xcstream.setup_tui.SetupApplication.root", lambda self: None)


class SetupTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def keys(self, *keys, provider="", first_run=False):
        from xcstream.setup_tui import SetupApplication as Application
        with patch("test_providers.SetupApplication", lambda *a, **k: Application(*a, **{**k, "provider": provider, "first_run": first_run})):
            return await Keys.keys(self, *keys)

    def setUp(self):
        super().setUp()
        self.providers = [Provider(b""), Provider(b""), Provider(b"")]
        self.ports = [p.server_address[1] for p in self.providers]
        self.page = Page(self.says(3))
        for server in self.providers:
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.addCleanup(self.page.end)

    def says(self, count, **more):
        return entry(*zip(("One", "Two", "Three"), self.ports[:count], (3, "2", "")), **more)

    def rows(self, ui):
        return {row[0]: row[1] for row in ui.entries()}

    def text(self, ui):
        return "".join(t for _, t in ui.body()) + "".join(t for _, t in ui.status())

    async def test_one_address_is_all(self):
        self.session.candidate = self.cfg = Config(available_tuners=7, upstream_user_agent="Mine", buffer_dir=str(self.root), log_file=str(self.root / "log"))
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "word\r")
        c = self.session.candidate
        self.assertEqual(ui.message, "Source: Verified. Providers: One, Two, Three.")
        self.assertEqual(self.rows(ui), {"Xtream Codes": "", "File": "", "URL": "", "Coaxial": "✓"})
        self.assertEqual((c.live_source, c.coaxial, c.coaxial_provider, c.xtream_username, c.epg_source, c.provider_name), ("xtream", self.page.where, "One", "me", "xtream", "One"))
        self.assertEqual([p["name"] for p in c.providers], ["Two", "Three"])
        self.assertFalse((self.root / "providers").exists() or self.path.exists())   # not before it is saved
        self.assertNotIn("word", self.text(ui))
        self.session.candidate = self.cfg
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "word\r", "\x1b", "\x1b", "s", "\r")
        self.assertTrue(ui.saved)
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved["available_tuners"], saved["upstream_user_agent"], saved["coaxial_tuners"]), (7, "Mine", 3))
        two, three = (json.loads(providers.settings(self.path, f).read_text()) for f in ("two", "three"))
        self.assertEqual((two["proxy_port"], three["proxy_port"], two["coaxial_tuners"], three["coaxial_tuners"]), (5006, 5008, 2, 0))
        self.assertEqual((two["xtream_server"], two["epg_source"], two["server_host"]), (f"http://127.0.0.1:{self.ports[1]}", "xtream", "0.0.0.0"))
        self.assertTrue(two["log_file"].startswith(str(self.root / "providers" / "two")) and Path(two["buffer_dir"]).is_dir())
        # Again: nothing twice, nothing changed
        before = {f: providers.settings(self.path, f).read_bytes() for f in ("two", "three")}
        await self.keys("1", "4", "4", "\r", "\r", "\x1b", "\x1b", "s", "\r")
        self.assertEqual(json.loads(self.path.read_text())["providers"], saved["providers"])
        self.assertEqual(before, {f: providers.settings(self.path, f).read_bytes() for f in before})

    async def test_twenty(self):
        self.page.says = entry(("P1", self.ports[0], 1), *((f"P{i}", 20000 + i, 1) for i in range(2, 21)))
        with patch.object(SizedOutput, "rows", 24):
            await self.keys("1", "4", "4", self.page.where + "\r", "word\r", "\x1b", "\x1b", "s", "\r")
            saved = json.loads(self.path.read_text())["providers"]
            self.assertEqual([p["name"] for p in saved], [f"P{i}" for i in range(2, 21)])
            self.assertEqual(len({port for p in saved for port in providers.ports_of(providers.settings(self.path, p["folder"]))}), 38)
            self.session.original = self.session.candidate
            for down in (0, 9, 14, 19):
                ui = await self.keys(*["\x1b[B"] * down)
                lines = self.text(ui).splitlines()
                self.assertTrue(any(line.startswith(f"{down + 1}  P{down + 1}") for line in lines), lines)
                self.assertLessEqual(4 + len("".join(t for _, t in ui.body()).splitlines()) + ui.status_height() + ui.footer_height(), 24)
            ui = await self.keys(*["\x1b[B"] * 14, "\r")
            self.assertEqual(ui.other["name"], "P15")
            self.page.says["providers"].append(dict(self.page.says["providers"][1], name="P21", port=20021))
            ui = await self.keys("1", "2", "4", "\r", "\r")
            self.assertEqual(len(self.session.candidate.providers), 19)

    async def test_only_new_ones_are_added(self):
        self.page.says = self.says(1)
        await self.keys("1", "4", "4", self.page.where + "\r", "word\r")
        self.assertEqual(self.session.candidate.providers, [])
        self.page.says = self.says(2)
        ui = await self.keys("1", "4", "4", "\r", "\r")
        self.assertEqual(ui.message, "Source: Verified. Providers: One, Two.")

    @BY_MENU
    async def test_what_coaxial_sets_cannot_be_set_here(self):
        await self.keys("1", "4", "4", self.page.where + "\r", "word\r")
        ui = await self.keys("3", "1")
        self.assertEqual(self.rows(ui), {"Tuner Count": "3 · Set in Coaxial"})
        self.assertIsNone(ui.editor)
        self.assertEqual(ui.message, coaxial.THERE)
        ui = await self.keys("4", "5")
        self.assertEqual(self.rows(ui)["Upstream User-Agent"], "Automatic · Set in Coaxial")
        self.assertIsNone(ui.editor)
        ui = await self.keys("4", "3")
        self.assertIsNotNone(ui.editor)   # its own ports
        self.session.candidate.coaxial_tuners = 0
        ui = await self.keys("3")
        self.assertIn("no number of connections", self.text(ui))
        ui = await self.keys("3", "1", "4\r")
        self.assertEqual(self.session.candidate.available_tuners, 4)

    @BY_MENU
    async def test_another_source_again(self):
        self.session.candidate.available_tuners, self.session.candidate.upstream_user_agent = 7, "Mine"
        await self.keys("1", "4", "4", self.page.where + "\r", "word\r")
        ui = await self.keys("1", "4", "2", str(self.m3u) + "\r", "\x1b", "\x1b", "3", "1")
        c = self.session.candidate
        self.assertEqual((ui.editor.current, c.coaxial, c.xtream_password, c.coaxial_tuners, c.upstream_user_agent, c.live_source), ("7", "", "", 0, "Mine", "m3u"))
        await self.keys("1", "4", "4", self.page.where + "\r", "word\r")
        ui = await self.keys("1", "4", "1")
        self.assertEqual((ui.editor.label, ui.editor.current), ("Server URL", ""))   # not Coaxial's

    @BY_MENU
    async def test_the_guide_can_be_chosen(self):
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "word\r")
        ui = await self.keys("2")
        self.assertEqual(self.rows(ui), {"Coaxial": "✓", "File": "", "URL": "", "None": ""})
        ui = await self.keys("2", "4")
        self.assertEqual(ui.message, "Guide: None")
        await self.keys("1", "4", "4", "\r", "\r")
        self.assertEqual(self.session.candidate.epg_source, "none")   # it stays as it was chosen
        ui = await self.keys("2", "1")
        self.assertEqual((ui.message, self.session.candidate.epg_source), ("Guide: Verified", "xtream"))

    async def test_choosing_in_another_provider(self):
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "word\r", provider="Second")
        self.assertEqual((ui.screen.name, list(self.rows(ui))), ("Coaxial", ["One", "Two", "Three"]))
        self.assertEqual(self.session.candidate.coaxial, "")
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "word\r", "2", provider="Second")
        c = self.session.candidate
        self.assertEqual((ui.screen.name, c.coaxial_provider, c.coaxial_tuners, c.providers, c.provider_name), ("Source", "Two", 2, [], ""))
        ui = await self.keys("1", "4", "4", "\r", "\r", provider="Second")
        self.assertEqual(self.rows(ui), {"One": "", "Two": "✓", "Three": ""})

    async def test_first_start(self):
        self.session.candidate = Config(buffer_dir=str(self.root), log_file=str(self.root / "log"))
        ui = await self.keys(" ", "4", self.page.where + "\r", "word\r", " ", first_run=True)
        self.assertEqual((ui.screen.name, self.rows(ui)["Coaxial"], len(self.session.candidate.providers)), ("Guide", "✓", 2))

    async def again(self, *keys):
        """Initial Setup with the settings that are saved."""
        from xcstream.setup_tui import SetupApplication as Application
        saved = self.session.original
        self.session.candidate = Config(buffer_dir=str(self.root), log_file=str(self.root / "log"))
        self.session.original = Config()
        with patch("test_providers.SetupApplication", lambda *a, **k: Application(*a, **{**k, "first_run": True, "fresh": saved})):
            return await Keys.keys(self, *keys)

    async def test_initial_setup_without_settings_cannot_be_left(self):
        self.session.candidate = self.session.original = Config(buffer_dir=str(self.root), log_file=str(self.root / "log"))
        for keys in (("\x1b",), ("\x04",), (" ", "\x1b", "\x1b")):
            ui = await self.keys(*keys, first_run=True)
            self.assertEqual((ui.screen.name, ui.message[:26]), ("Integration", "There are no settings yet,"), keys)
            self.assertNotIn("Quit", " ".join(ui.footer_parts()))
            self.assertNotIn("Exit", " ".join(ui.footer_parts()))

    async def test_initial_setup_with_settings_can_be_left_anywhere(self):
        self.session.original.write_to(self.session.path)
        before = self.session.path.read_bytes()
        for keys in ((), (" ",), (" ", "4", self.page.where + "\r", "word\r"), (" ", "4", self.page.where + "\r", "word\r", " ", " ")):
            ui = await self.again(*keys)
            self.assertIn("Q Quit", ui.footer_parts(), keys)
            ui = await self.again(*keys, "q")
            self.assertEqual(ui.screen.name, "Discard changes?")
        self.assertEqual(self.session.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.session.path.parent.glob("*.bak*")], [])

    async def test_initial_setup_again_is_in_the_menu(self):
        ui = await self.keys()
        self.assertEqual(list(self.rows(ui))[-1], "Initial Setup")
        self.session.candidate = replace(self.session.candidate, available_tuners=9)
        ui = await self.keys(str(len(ui.entries())))
        self.assertEqual((ui.again, ui.message), (False, "Save your changes first, or quit without saving."))

    async def test_what_goes_wrong_changes_nothing(self):
        before = dict(vars(self.session.candidate))
        for says, why in ((b"no", coaxial.NOT_IT), (entry(mode="socks5"), coaxial.SOCKS5), (entry(), coaxial.EMPTY)):
            self.page.says = says
            ui = await self.keys("1", "4", "4", self.page.where + "\r")
            self.assertEqual((ui.message, ui.warning, ui.editor.label), (why, True, "Address"))
        ui = await self.keys("1", "4", "4", "a b\r", "\x1b")
        self.assertIsNone(ui.editor)
        self.assertEqual(vars(self.session.candidate), before)

    @BY_MENU
    async def test_the_password_of_players(self):
        class Strict(self.providers[0].RequestHandlerClass):
            def do_GET(inner):
                if "password=word" in inner.path:
                    return super().do_GET()
                asked.append(inner.path)
                inner.give(b'{"user_info": {"auth": 0}}')
        asked, before = [], dict(vars(self.session.candidate))
        self.providers[0].RequestHandlerClass = Strict
        ui = await self.keys("1", "4", "4", self.page.where + "\r")
        self.assertEqual((ui.editor.label, ui.editor.secret, ui.editor.help), ("Coaxial player password", True, coaxial.PASSWORD))
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "\r")
        self.assertEqual((ui.message, asked), ("Enter a password.", []))
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "wrong\r")
        self.assertEqual((ui.message, ui.editor.label, len(asked)), (coaxial.REFUSED, "Coaxial player password", 1))   # asked once: the provider sees each try
        self.assertEqual(vars(self.session.candidate), before)
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "wrong\r", "\r")
        self.assertEqual(ui.screen.name, "Source unavailable")
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "wrong\r", "\x15word\r")
        self.assertEqual(ui.message, "Source: Verified. Providers: One, Two, Three.")
        ui = await self.keys("1", "4", "4", "\r", "\x1b")
        self.assertEqual(ui.editor.label, "Address")

    @BY_MENU
    async def test_a_new_password_is_for_all_of_them(self):
        await self.keys("1", "4", "4", self.page.where + "\r", "word\r", "\x1b", "\x1b", "s", "\r")
        self.session.original = self.session.candidate
        await self.keys("1", "4", "4", "\r", "new\r", "\x1b", "\x1b", "s", "\r")
        for path in (self.path, *(providers.settings(self.path, f) for f in ("two", "three"))):
            self.assertEqual(json.loads(path.read_text())["xtream_password"], "new")

    async def test_notices(self):
        self.page.says = self.says(1)
        self.page.says["providers"][0]["live_tv"] = "hls"
        ui = await self.keys("1", "4", "4", self.page.where + "\r", "word\r")
        self.assertEqual(ui.message, "Source: Verified. On Coaxial's page, set live TV to MPEG-TS: One.")
        self.page.says = entry(("One", free_port(), 1))
        ui = await self.keys("1", "4", "4", "\r", "\r")
        self.assertEqual(ui.screen.name, "Source unavailable")
        self.assertIn(coaxial.VPN, ui.message)


class Running(Program, unittest.TestCase):
    """The real program. Its provider is behind a made-up Coaxial, and ten minutes are three seconds."""
    RUN = [sys.executable, "-B", "-c", f"import sys, runpy; sys.path.insert(0, {str(ROOT)!r}); from xcstream import coaxial, players; coaxial.QUIET = 3; "
           f"sys.argv[0] = {str(ROOT / 'xcstream_main.py')!r}; runpy.run_path(sys.argv[0], run_name='__main__')"]
    READY = "/player_api.php?username=a&password=b"
    TUNERS = 9

    @classmethod
    def source(cls):
        cls.two = Provider(cls.provider.live)
        cls.counted = []
        for p in (cls.provider, cls.two):
            p.RequestHandlerClass = cls.counting(p.RequestHandlerClass)
        cls.page = Page(None)
        cls.says()
        cls.ports = free_port(), free_port()
        folder = cls.dir / "providers" / "two"
        folder.mkdir(parents=True)
        common = dict(live_source="xtream", coaxial=cls.page.where, xtream_server="http://127.0.0.1:1", xtream_username="old", xtream_password="word", epg_source="none", epg_poll_interval=5)
        (folder / "XCstream.json").write_text(json.dumps(dict(common, coaxial_provider="Two", provider_name="Two", player_password="any", proxy_port=cls.ports[0], dashboard_port=cls.ports[1], buffer_dir=str(folder / "buffer"),
                                                              log_file=str(folder / "log"), ffmpeg_path=FFMPEG,
                                                              ffprobe_path=str(Path(FFMPEG).with_name("ffprobe")))))
        return dict(common, coaxial_provider="One", provider_name="One", providers=[dict(name="Two", folder="two")])

    @classmethod
    def counting(cls, handler):
        class Counted(handler):
            def do_GET(self):
                if self.path.startswith("/player_api.php"):
                    cls.counted.append((self.server, self.path))
                super().do_GET()
        return Counted

    @classmethod
    def says(cls, **more):
        cls.page.says = entry(("One", cls.provider.server_address[1], 2), ("Two", cls.two.server_address[1], "1"), **more)

    @classmethod
    def tearDownClass(cls):
        cls.page.end()
        cls.two.shutdown()
        cls.two.server_close()
        super().tearDownClass()

    def again(self):
        self.program.terminate()
        self.program.wait(30)
        type(self).start()

    def log(self):
        time.sleep(1)
        return (self.dir / "log").read_text()

    def settings(self):
        return json.loads((self.dir / "XCstream.json").read_text())

    def test_live_movie_and_account(self):
        self.assertEqual(len(json.loads(self.get("/api/status.json")[1])["tuners"]), 2)   # Coaxial's number, not the 9 here
        self.assertEqual(self.settings()["available_tuners"], 9)
        c, r = self.open("/live/a/b/71.ts")
        self.assertEqual(r.read(188 * 500)[::188], b"G" * 500)
        r.close(), c.close()
        self.assertEqual(self.get("/movie/a/b/9.mp4")[1], FILE)
        self.assertIn(b"The Show", self.get("/xmltv.php?username=a&password=b")[1])   # the provider's, though no guide is set here
        end = time.time() + 30   # the second one starts after the first
        while True:
            try:
                if self.get(self.READY, self.ports[1])[0] == 200 or time.time() > end:
                    break
            except OSError:
                if time.time() > end:
                    raise
            time.sleep(0.2)
        self.assertEqual(self.get("/movie/a/b/9.mp4", self.ports[1], Range="bytes=0-9")[1], FILE[:10])

    def test_account_details_go_through(self):
        account = dict(auth=1, status="Active", exp_date="1900000000", active_cons="1", max_connections="2")
        reply = json.dumps({"user_info": account, "server_info": {"timezone": "UTC"}}).encode()
        handler = self.provider.RequestHandlerClass
        with patch.object(handler, "do_GET", lambda h: h.give(reply)):
            got = json.loads(self.get("/player_api.php?username=a&password=b")[1])["user_info"]
        self.assertEqual({k: got[k] for k in account}, account)

    def test_lists_wait_while_somebody_watches(self):
        lists = lambda: sum(p is self.provider for p, path in self.counted if "get_live_streams" in path)
        before = lists()
        self.until(lambda: lists() > before, 20)   # every 5 seconds here
        c, r = self.open("/live/a/b/71.ts")
        end, before = time.time() + 14, None
        while time.time() < end:
            r.read1(65536)
            if before is None and time.time() > end - 13:   # one that had begun
                before = lists()
        self.assertEqual(lists(), before)
        r.close(), c.close()
        self.until(lambda: lists() > before, 25)

    def test_restarts(self):
        # Another port and login there
        moved = Provider(self.provider.live)
        self.addCleanup(moved.server_close)
        self.addCleanup(moved.shutdown)
        self.page.says = entry(("Uno", self.provider.server_address[1], 1), ("Two", moved.server_address[1], "1"), ("New", 9, 1), player={"user": "new-user"})
        self.again()
        saved = self.settings()
        self.assertEqual((saved["xtream_username"], saved["coaxial_provider"], saved["provider_name"], saved["coaxial_tuners"]), ("new-user", "Uno", "Uno", 1))
        self.assertIn("Coaxial also has New.", self.log())
        self.until(lambda: json.loads((self.dir / "providers" / "two" / "XCstream.json").read_text())["xtream_server"] == moved.here, 30)
        # It is away: on with what was known
        port = self.page.server_address[1]
        self.page.end()
        self.again()
        self.assertIn("Going on with the last known", self.log())
        self.assertEqual(self.get("/movie/a/b/9.mp4", Range="bytes=0-9")[1], FILE[:10])
        # Removed there, and Two has its port: nothing is asked for
        type(self).page = Page(entry(("Two", self.provider.server_address[1], 1)), port)
        self.program.terminate()
        self.program.wait(30)
        count = len(self.provider.asked)
        with patch.object(type(self), "READY", "/api/status.json"):
            type(self).start()
        self.assertIn("Uno: Not in Coaxial any more", self.log())
        self.assertEqual(self.get("/movie/a/b/9.mp4")[0], 404)
        self.assertEqual(len(self.provider.asked), count)
        self.assertEqual(self.settings()["providers"], [dict(name="Two", folder="two")])
        everything = "".join(p.read_text(errors="replace") for p in self.dir.rglob("*") if p.is_file() and p.suffix in ("", ".txt", ".json", ".bak"))
        self.assertNotIn("secret", everything)
        self.says()
        self.again()


if __name__ == "__main__":
    unittest.main()
