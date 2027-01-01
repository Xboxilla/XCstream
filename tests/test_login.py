"""The password of each provider for players: alone, and in the real program with two providers."""
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from made_up_provider import FFMPEG, FILE
import test_players
from xcstream import frontdoor, login, providers


class Alone(unittest.TestCase):
    def test_new_ones(self):
        words = {login.new() for _ in range(300)}
        self.assertGreater(len(words), 295)
        for word in words:
            self.assertRegex(word, "^[a-hjkmnp-z2-9]{7}$")

    def test_setup_makes_it_and_nobody_types_it(self):
        from xcstream.setup import SECTIONS
        field = next(f for f in SECTIONS["Network"][1] if f.key == "player_password")
        cfg = SimpleNamespace(player_password="abc2345")
        self.assertEqual((field.parse("", cfg), field.display(cfg)), ("abc2345", "abc2345"))
        for said in ("-", "any", "Living4Room"):
            self.assertRegex(field.parse(said, cfg), "^[a-hjkmnp-z2-9]{7}$")

    def test_made_once_and_the_rest_of_the_file_stays(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "XCstream.json"
            path.write_text(json.dumps(dict(future=1, proxy_port=7)))
            word = login.keep(path, d)
            self.assertEqual(json.loads(path.read_text()), dict(future=1, proxy_port=7, player_password=word))
            self.assertEqual(login.keep(path, d), word)
            self.assertEqual([p.name for p in Path(d).iterdir()], ["XCstream.json"])
            away = Path(d) / "none.json"   # no settings file, as with variables only
            word = login.keep(away, Path(d) / "data")
            self.assertEqual((login.keep(away, Path(d) / "data"), away.exists()), (word, False))

    def test_where_it_is(self):
        cfg = SimpleNamespace(player_password="abc1234")
        for path, query, then in (("/live/u/abc1234/71.ts", {}, True), ("/live/u/abc123/71.ts", {}, False), ("/u/abc1234/71", {}, True), ("/u/x/71", {}, False),
                                  ("/movie/u/abc1234/9.mp4", {}, True), ("/series/u/%61bc1234/9.mp4", {}, True), ("/timeshift/u/x/60/2026-01-02:03-04/71.ts", {}, False),
                                  ("/player_api.php", dict(password="abc1234"), True), ("/player_api.php", {}, False), ("/get.php", dict(password="ABC1234"), False),
                                  ("/xmltv.php", dict(password=""), False), ("/streaming/timeshift.php", dict(password="abc1234"), True)):
            self.assertEqual(login.right(cfg, path, query), then, path)
        for any_one in ("any", ""):
            self.assertTrue(login.right(SimpleNamespace(player_password=any_one), "/live/a/b/1.ts", {}))


    def test_user_name_of_the_first(self):
        name = lambda first, *others: frontdoor.first_user(SimpleNamespace(provider_name=first, providers=[dict(name=o, folder=o) for o in others]))
        self.assertEqual([name("ABC", "second"), name("My Provider!"), name(""), name("Two", "two")], ["abc", "my-provider", "xcstream", "two-1"])

    def test_a_damaged_file_still_has_its_providers(self):
        with tempfile.TemporaryDirectory() as d:
            path, other = Path(d) / "XCstream.json", Path(d) / "providers/two/XCstream.json"
            other.parent.mkdir(parents=True)
            self.assertFalse(providers.listed(path))
            for damaged in (b'{"live_source": "xt', '{"providers": [{"name": "Two"}]}'.encode("utf-16")):
                path.write_bytes(damaged)
                other.unlink(missing_ok=True)
                self.assertFalse(providers.listed(path))
                other.write_text("{}")
                self.assertTrue(providers.listed(path))

    def test_a_folder_never_takes_a_chosen_name(self):
        with tempfile.TemporaryDirectory() as d, patch.object(providers, "with_users", lambda path, specs: [dict(s, user="xcstream-tv") for s in specs]):
            self.assertEqual(providers.new_folder("XCstream", Path(d) / "XCstream.json", [dict(name="C", folder="c")]), "xcstream-2")

    def test_the_first_ones_name_is_never_one_that_was_chosen(self):
        """Its name is changed to what another provider has as its user name: the links must not lead there."""
        first = SimpleNamespace(provider_name="TV", providers=[dict(name="Beta", folder="beta")])
        name = frontdoor.first_user(first, [dict(name="Beta", folder="beta", user="tv")])
        self.assertEqual(name, "tv-1")
        first.player_user = name   # as at every start
        self.assertEqual(frontdoor.first_user(first), "tv-1")

    def test_account(self):
        now = 1800000000
        said = lambda **user: login.account({"user_info": user}, now)
        self.assertEqual(said(status="Active", exp_date=str(now + 86400 * 30 + 5), max_connections="3", active_cons="1")[0], ("Status", "Active"))
        self.assertRegex(said(exp_date=str(now + 86400 * 30 + 5))[0][1], r"^2027-\d\d-\d\d \(30 days left\)$")
        self.assertTrue(said(exp_date=now - 5)[0][1].endswith("(expired)"))
        self.assertEqual(said(exp_date=None, max_connections=3, active_cons=None), [("Expires", "No date given"), ("Connections", "0 of 3 in use, says the provider")])
        self.assertEqual(login.account([])[0][0], "Account")
        self.assertEqual(said(auth=0), [("Account", login.NO_ANSWER)])

    def test_the_page(self):
        import xcstream_main as m
        link = "http://192.168.100.100:5005/p/second-provider/playlist.m3u?password=abc2345"
        with patch.dict(m._login_info, {2: (time.monotonic(), [("User name", "second-provider"), ("M3U", link)])}), patch.object(m, "_hud_page", "LIVE"):
            for columns in (40, 80, 120):
                lines = [m.strip_ansi(line) for line in m._terminal_info_lines(2, columns)]
                self.assertLessEqual(max(map(len, lines)), columns)
                self.assertIn(link, "".join(line.strip() for line in lines))   # whole, however narrow it is
            pages = []
            for key in ("I", "\x1b", "I", "I", "I", "V", "\t", "\t", "I", "\t"):
                m._hud_key(key)
                pages.append(m._hud_page)
            self.assertEqual(pages, ["INFO", "LIVE", "INFO", "LIVE", "INFO", "VOD", "CATCH-UP", "LIVE", "INFO", "LIVE"])


@unittest.skipUnless(FFMPEG, "needs FFmpeg")
class Running(unittest.TestCase):
    def test_each_provider_is_behind_its_own(self):
        class Main(test_players.XtreamSource):
            ENV = {"XC_PLAYER_PASSWORD": "first77"}   # counts for the first provider only

            @classmethod
            def source(inner):
                d = test_players.XtreamSource.source.__func__(inner)
                where = inner.dir / "providers" / "two"
                where.mkdir(parents=True)
                (where / "XCstream.json").write_text(json.dumps(dict(d, own_ports=False, buffer_dir=str(where / "buffer"), log_file=str(where / "log"), ffmpeg_path=FFMPEG,
                                                                     ffprobe_path=str(Path(FFMPEG).with_name("ffprobe")))))
                return dict(d, providers=[dict(name="Two", folder="two")])
        Main.setUpClass()
        self.addCleanup(Main.tearDownClass)
        sign_in = lambda user, word: Main.get(f"/player_api.php?username={user}&password={word}")
        read = lambda path: json.loads((Main.dir / path).read_text()).get("player_password")
        end = time.time() + 60
        while time.time() < end and not ((word := read("providers/two/XCstream.json")) and b'"auth":1' in sign_in("two", word)[1].replace(b" ", b"")):
            time.sleep(0.3)
        words = {"xcstream": "first77", "two": read("providers/two/XCstream.json")}
        self.assertNotEqual(words["xcstream"], words["two"])
        for user, word in words.items():
            other = words["two" if user == "xcstream" else "xcstream"]
            self.assertEqual(json.loads(sign_in(user, word)[1])["user_info"]["auth"], 1)
            self.assertEqual(Main.get(f"/movie/{user}/{word}/9.mp4", Range="bytes=0-9")[1], FILE[:10])
            for wrong in (other, "any", "xcstream", ""):
                self.assertEqual(json.loads(sign_in(user, wrong)[1]), {"user_info": {"auth": 0}}, (user, wrong))
                self.assertEqual(Main.get(f"/get.php?username={user}&password={wrong}")[0], 403)
            asked = len(Main.provider.asked)
            for path in (f"/live/{user}/{other}/71.ts", f"/movie/{user}/{other}/9.mp4", f"/timeshift/{user}/{other}/60/2026-01-02:03-04/71.ts"):
                self.assertEqual(Main.get(path)[0], 403, path)
            self.assertEqual(len(Main.provider.asked), asked)
            text = Main.get(f"/get.php?username={user}&password={word}")[1].decode()
            self.assertIn(f"/live/{user}/{word}/71.ts\n", text)
            self.assertNotIn(other, text)
        self.assertEqual(Main.get("/p/two/playlist.m3u")[0], 403)
        for path in ("/playlist.m3u", "/m3u", "/epg.xml"):   # the first one's are open, but not to who asks for another by a wrong name
            self.assertEqual(Main.get(f"{path}?username=tow&password={words['two']}")[0], 403)
            for right in ("", "?username=xcstream", f"?username=old&password={words['xcstream']}"):
                self.assertEqual(Main.get(path + right)[0], 200, path + right)
        self.assertEqual(Main.get(f"/p/two/playlist.m3u?password={words['two']}")[0], 200)
        log = (Main.dir / "log").read_text() + (Main.dir / "providers/two/log").read_text()
        for word in words.values():
            self.assertNotIn(word, log)


if __name__ == "__main__":
    unittest.main()
