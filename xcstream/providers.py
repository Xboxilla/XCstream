"""providers: more than one provider in one XCstream.

Each further provider is another XCstream, started and stopped by this one, which has no terminal of
its own. So a provider has its own login, lineup, guide, tuners and log, and trouble with one is
never trouble for another. Players reach all of them at the ports of the first, see frontdoor.py. Everything it has is in a folder beside the settings file:

    XCstream.json                    the first provider, and the names of the others ("providers")
    providers/<folder>/XCstream.json     another one. The same settings, made with the same Setup

The terminal shows all of them. The rows of another one come from its /api/screen, which answers this
computer only. When this program ends, however it ends, the pipe to the others closes and they end too.

Standard library only."""
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from urllib.parse import quote

from xcstream import frontdoor

KEY = "XCSTREAM_PROVIDER_KEY"        # what /api/screen has to be asked with, so that a port never shows another one's screen
COUNT = "XCSTREAM_PROVIDER_COUNT"    # how many there are, because they share the memory of the computer
FIRST = "XCSTREAM_PROVIDER_FIRST"    # the settings file of the first one
CHILD = "XCSTREAM_PROVIDER"   # set for those started here: the name of the provider
INVALID = "Invalid list of providers in the settings file."
MOST = 20                     # as many as Coaxial can have. The first nine have a number key
WAITS = 5, 15, 60             # seconds before one that ended is started again
STEADY = 300                  # seconds after which the next end is a first one
# Of the first provider only. All other XC_ variables are for everyone.
OWN = re.compile(r"XC_(COAXIAL|COAXIAL_PASSWORD|M3U_PATH|XML_PATH|XMLTV_PATH|LIVE_SOURCE|EPG_SOURCE|XTREAM_\w+|PROXY_PORT|DASHBOARD_PORT|DIRECT_ENABLED|KMS_DIRECT_ENABLED|HDHOMERUN|HDHOMERUN_ENABLED|STANDARD_M3U_ENABLED|AVAILABLE_TUNERS|BUFFER_DIR|LOG_FILE|HEADLESS|PLAYER_PASSWORD)$")


def check(value):
    """The list of the settings file: [{"name", "folder"}]. ValueError if it is not one."""
    folders = set()
    if not isinstance(value, list) or len(value) >= MOST:
        raise ValueError(INVALID)
    for p in value:
        if not isinstance(p, dict) or set(p) != {"name", "folder"} or not all(isinstance(v, str) and v for v in p.values()) \
                or not re.fullmatch(r"[a-z0-9-]{1,40}", p["folder"]) or p["folder"] in folders:
            raise ValueError(INVALID)
        folders.add(p["folder"])
    return value


def clean_name(text):
    name = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if not name or len(name) > 40:
        raise ValueError("Enter a name of 1 to 40 characters.")
    return name


def slug(name):
    """A name as it is in a folder or a user name."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30]


def chosen_user(path):
    """The user name for players that was chosen for a provider, or "". Each has it in its own settings file."""
    try:
        return str(json.loads(Path(path).read_text(encoding="utf-8-sig")).get("player_user") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def with_users(config_path, specs):
    """The list with the `user` of each, as frontdoor.py wants it. It is not saved like that."""
    return [dict(p, user=chosen_user(settings(config_path, p["folder"]))) for p in specs]


def new_folder(name, config_path, specs, fresh=False, taken=()):
    """A folder that no provider has or had, so that an old one's settings never come back by accident. It is a
    user name too, so it is none of those that were chosen."""
    base = slug(name) or "provider"
    used, n, folder = {*taken, *(p["folder"] for p in specs), *(p["user"] for p in with_users(config_path, specs))}, 1, base
    while folder in used or frontdoor.automatic_names([dict(folder=folder)])[0] in used or not fresh and home(config_path, folder).exists():
        n += 1
        folder = f"{base}-{n}"
    return folder


def home(config_path, folder):
    return Path(config_path).parent / "providers" / folder


def settings(config_path, folder):
    return home(config_path, folder) / "XCstream.json"


def listed(config_path):
    """Whether a settings file names others, also when something in it is wrong, or it is no JSON at all."""
    try:
        text = Path(config_path).read_bytes().decode("utf-8-sig", "replace")
    except OSError:
        return False
    try:
        return bool(json.loads(text).get("providers"))
    except (ValueError, AttributeError):
        # It can be cut off before the list, or have another encoding: then their folders tell.
        return re.search(r'"providers"\s*:\s*\[\s*[^\s\]]', text) is not None or any(Path(config_path).parent.glob("providers/*/XCstream.json"))


def ports_of(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        ports = [d.get("proxy_port"), d.get("dashboard_port")]
    except (OSError, ValueError, AttributeError):
        return []
    return [p for p in ports if type(p) is int and 0 < p < 65536]


def used_ports(config_path, specs, own):
    return {*own, *(port for p in specs for port in ports_of(settings(config_path, p["folder"])))}


def free_ports(used, first=5004):
    port = first
    while port in used or port + 1 in used:
        port += 2
    return port, port + 1


def ports_of_first(main):
    given = [os.environ.get(name, "") for name in ("XC_PROXY_PORT", "XC_DASHBOARD_PORT")]
    return {main.proxy_port, main.dashboard_port, *(int(port) for port in given if port.isdecimal())}


def new_settings(main, config_path, folder):
    """The settings another provider begins with: of the first, what is not about the provider."""
    where = home(config_path, folder)
    used = used_ports(config_path, [p for p in main.providers if p["folder"] != folder], ports_of_first(main))
    ports = ports_of(settings(config_path, folder))   # players know those
    if len(ports) != 2 or used & set(ports):
        given = os.environ.get("XC_PROXY_PORT", "")
        ports = free_ports(used, int(given) if given.isdecimal() else main.proxy_port)  # after those of the first
    return type(main)(proxy_port=ports[0], dashboard_port=ports[1], buffer_dir=str(where / "buffer"), log_file=str(where / "XCstream.log"),
                      **{key: getattr(main, key) for key in ("server_host", "m3u_host", "use_ramdisk", "max_buffer_bytes",
                                                             "ffmpeg_path", "ffprobe_path", "upstream_user_agent")})


def make_home(config_path, folder):
    for path in (home(config_path, folder), home(config_path, folder) / "buffer"):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)


def all_settings(config_path):
    """What is in every settings file, by folder. "" is the first. Nothing for one that cannot be read."""
    def read(path):
        try:
            d = json.loads(Path(path).read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}
    first = read(config_path)
    try:
        specs = check(first.get("providers") or [])
    except ValueError:
        specs = []
    return {"": first, **{p["folder"]: read(settings(config_path, p["folder"])) for p in specs}}


def coaxial_names(found, folder):
    """Those that the others of all_settings() have in Coaxial."""
    return {str(d.get("coaxial_provider")) for f, d in found.items() if f != folder and d.get("coaxial") and d.get("coaxial_provider")}


def follow_coaxial(cfg, config_path, answer, own):
    """(the names that are other ones now, as settings of the first, what Coaxial has that is not here).
    A name that somebody typed here stays. One that came from Coaxial is in `provider_name` of that provider."""
    found, here, changes = all_settings(config_path), [own], {}
    specs, name = [dict(p) for p in cfg.providers], cfg.provider_name
    def free(new, but):
        return new.casefold() not in {n.casefold() for i, n in enumerate([name, *(s["name"] for s in specs)]) if i != but}
    if own and name in ("", cfg.coaxial_provider) and name != own.name and free(own.name, 0):
        changes["provider_name"] = name = own.name
    for i, spec in enumerate(specs, 1):
        d = found.get(spec["folder"], {})
        p = answer.of(d, coaxial_names(found, spec["folder"]))
        here.append(p)
        if p and spec["name"] == d.get("provider_name") and spec["name"] != p.name and free(p.name, i):
            path = settings(config_path, spec["folder"])
            try:
                theirs = type(cfg).load(str(path), strict=True, environment=False)
                theirs.provider_name = p.name
                theirs.write_to(path, preserve_unknown=True)
            except (OSError, ValueError):
                continue
            spec["name"] = p.name
            changes["providers"] = specs
    return changes, [p.name for p in answer.providers if p not in here]


class Provider:
    """One that this program started."""

    def __init__(self, number, spec, config_path):
        self.number, self.name = number, spec["name"]
        self.home, self.settings = home(config_path, spec["folder"]), settings(config_path, spec["folder"])
        self.process, self.state, self.lines, self.why = None, "Starting", "", ""
        self.door, self.private = None, {}   # where its streams are, and its ports when it has none of its own
        self.address, self.key, self.missed = None, secrets.token_urlsafe(24), 0

    def ask(self, path, timeout=3):
        connection = http.client.HTTPConnection(*self.address, timeout=timeout)
        try:
            connection.request("GET", f"{path}&key={self.key}")
            answer = connection.getresponse()
            data = answer.read()
            if answer.status != 200:
                raise OSError(answer.status)
            return data, answer.headers
        finally:
            connection.close()


class Providers:
    """All but the first. `command` starts this program, without its options."""

    def __init__(self, config_path, specs, command, *, tools=(), ports=(), log=lambda message, level: None):
        self.first = str(Path(config_path).absolute())
        self.command, self.tools, self.log, self.stopping = command, tools, log, threading.Event()
        self.used = lambda: used_ports(config_path, specs, ports)
        self.all = [Provider(i, spec, config_path) for i, spec in enumerate(specs, 2)]
        self.threads = [threading.Thread(target=self.keep, args=(p,), daemon=True, name=f"provider-{p.number}") for p in self.all]
        for thread in self.threads:
            thread.start()

    def environment(self, p):
        env = {k: v for k, v in os.environ.items() if not OWN.match(k)}
        where = str(p.home)
        if self.tools:   # given to this one as options
            env.update(zip(("XC_FFMPEG_PATH", "XC_FFPROBE_PATH"), map(str, self.tools)))
        env.update({CHILD: p.name, FIRST: self.first, KEY: p.key, COUNT: str(len(self.all) + 1), "HOME": where, "USERPROFILE": where, "LOCALAPPDATA": where, "XDG_DATA_HOME": str(p.home / "data"),
                    "XDG_RUNTIME_DIR": str(p.home / "run"), "PYINSTALLER_RESET_ENVIRONMENT": "1", **p.private})
        return env

    def keep(self, p):
        """Starts it, looks after it, and starts it again when it ended, not too often."""
        failed = 0
        while not self.stopping.is_set():
            if not p.settings.is_file():
                p.state, p.why = "Not set up", "Open Setup, Providers, to choose its source."
                self.stopping.wait(5)
                continue
            began, p.state = time.monotonic(), "Starting"
            try:
                self.run(p)
            except Exception as exc:   # its settings can hold anything
                p.why = f"Its settings cannot be used ({type(exc).__name__})."
            if self.stopping.is_set():
                return
            failed = 1 if time.monotonic() - began > STEADY else failed + 1
            wait = WAITS[min(failed, len(WAITS)) - 1]
            p.state, p.lines = "Stopped", ""
            self.log(f"{p.name}: stopped, starting again in {wait} s" + (f" ({p.why})" if p.why else ""), "WARN")
            self.stopping.wait(wait)

    def run(self, p):
        d = json.loads(p.settings.read_text(encoding="utf-8"))
        host = os.environ.get("XC_SERVER_HOST") or d.get("server_host") or "0.0.0.0"
        p.private = {}
        if not frontdoor.own(d):   # the first one's ports lead to it, see frontdoor.py
            host, d["proxy_port"], d["dashboard_port"] = "127.0.0.1", *frontdoor.private_ports(str(p.settings), self.used())
            p.private = {"XC_SERVER_HOST": host, "XC_PROXY_PORT": str(d["proxy_port"]), "XC_DASHBOARD_PORT": str(d["dashboard_port"])}
        p.address = ("127.0.0.1" if host == "0.0.0.0" else "::1" if host == "::" else host), int(d.get("dashboard_port") or 5005)
        p.door = p.address[0], int(d.get("proxy_port") or 5004)
        for folder in ("data", "run"):
            (p.home / folder).mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(p.home / "output.txt", "w+b") as output:   # what it says before it has a log
            p.process = subprocess.Popen([*self.command, "--headless", "--config", str(p.settings)], env=self.environment(p), cwd=str(p.home),
                                         stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT,
                                         **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}))
            try:
                while p.process.poll() is None and not self.stopping.wait(1 if p.state != "Running" else 2):
                    try:
                        p.lines = p.ask("/api/screen?lines=1")[0].decode()
                        p.state, p.why, p.missed = "Running", "", 0
                    except (OSError, http.client.HTTPException, ValueError):
                        p.missed += 1   # it is busy, or not that far yet
                        if p.state == "Running" and p.missed > 3:
                            p.state, p.lines, p.why = "No answer", "", "It runs, and does not answer."
                if p.process.poll() is not None:
                    output.seek(0)
                    said = [l for l in re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", output.read()[-4000:].decode("utf-8", "replace")).splitlines() if l.strip()]
                    p.why = "".join(c if c.isprintable() else " " for c in (said[-1] if said else f"exit {p.process.returncode}"))[:200]
            finally:
                self.end(p)

    @staticmethod
    def end(p):
        """Asks it to end, by closing its input, and waits for that. Its streams and FFmpegs end with it."""
        if p.process is None:
            return
        try:
            p.process.stdin.close()
        except OSError:
            pass
        for wait, then in ((6, p.process.terminate), (2, p.process.kill), (5, lambda: None)):   # Docker waits for 10 s
            try:
                p.process.wait(wait)
                break
            except subprocess.TimeoutExpired:
                then()

    def stop(self):
        self.stopping.set()
        for thread in self.threads:
            thread.join(40)

    def screen(self, number, columns, page):
        """The text of another provider's terminal, to be written as it is."""
        p = self.all[number - 2]
        if p.state == "Running":
            try:
                return p.ask(f"/api/screen?columns={int(columns)}&page={quote(page)}")[0].decode("utf-8", "replace")
            except (OSError, http.client.HTTPException, ValueError):
                return "\r\033[2K\n\r\033[2K  Waiting for an answer…\n"
        return f"\r\033[2K\n\r\033[2K  {p.name}: {p.state}\n\r\033[2K  {p.why}\n"


def end_with_parent(stop):
    """In one that was started by another: ends when that one does, also when it was killed."""
    def wait():
        try:
            while os.read(0, 1024):
                pass
        except OSError:
            pass
        stop()
    threading.Thread(target=wait, daemon=True, name="parent").start()


def command():
    return [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "xcstream_main.py")]
