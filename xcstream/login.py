"""login: the password that players sign in with. Each provider has one of its own.

It is made once, at random, and kept as `player_password` in the settings file. "any" accepts every
password. The user name says which provider it is, see frontdoor.py. Standard library only."""
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import string
import tempfile
import time
from urllib.parse import unquote

LETTERS = "".join(c for c in string.ascii_lowercase + string.digits if c not in "01ilo")   # none that look like another
FORM = re.compile(r"[A-Za-z0-9]{4,64}")
LENGTH = 7
ANY = "any"
HELP = "What players sign in with. Letters and numbers; any accepts every password; - makes a new one."
NO_ANSWER = "The provider did not answer or refused the login. Check Source in Setup."
USER = "xcstream"   # in place of a password when any counts


def new():
    return "".join(secrets.choice(LETTERS) for _ in range(LENGTH))


def typed(text):
    """What somebody chose in Setup. "-" makes a new one."""
    if text == "-":
        return new()
    if text != ANY and not FORM.fullmatch(text):
        raise ValueError("Use 4 to 64 letters and numbers, without spaces or symbols.")
    return text


def word_in(cfg):
    """The password that counts, or "" when every one does."""
    word = getattr(cfg, "player_password", "")
    return "" if word == ANY else word


def right(cfg, path, query):
    """Whether a request has it. `query` is what was asked or posted."""
    word, parts = word_in(cfg), path.split("/")
    if not word:
        return True
    if "password" in query or path.endswith(".php"):
        said = query.get("password", "")
    else:   # /live/USER/PASSWORD/71.ts, or without "live"
        said = unquote(parts[3 if parts[1] in ("live", "movie", "series", "timeshift") else 2])
    return hmac.compare_digest(said.encode("utf-8", "replace"), word.encode("utf-8", "replace"))


def account(said, now=None):
    """[(label, text)] from the provider's answer to signing in."""
    user = said.get("user_info") if isinstance(said, dict) else None
    if not isinstance(user, dict):
        return [("Account", "The provider gave no details")]
    if str(user.get("auth", 1)) in ("0", "False"):
        return [("Account", NO_ANSWER)]
    rows = [("Status", str(user["status"]))] if user.get("status") else []
    until = str(user.get("exp_date") or "")
    if until.isdigit() and int(until):
        now = time.time() if now is None else now
        try:
            at, days = time.localtime(int(until)), int((int(until) - now) // 86400)
            rows.append(("Expires", time.strftime("%Y-%m-%d", at) + (f" ({days} days left)" if days >= 0 else " (expired)")))
        except (OverflowError, ValueError, OSError):
            rows.append(("Expires", until))
    else:
        rows.append(("Expires", until or "No date given"))
    if user.get("max_connections") not in (None, ""):
        rows.append(("Connections", f"{user.get('active_cons') or 0} of {user['max_connections']} in use, says the provider"))
    return rows


def keep(path, folder):
    """The password of a settings file that has none yet. It is written there, or in `folder` when that cannot be."""
    path, other = Path(path), Path(folder) / "player-password"
    try:
        d = json.loads(path.read_text(encoding="utf-8-sig"))
        if d.get("player_password"):
            return str(d["player_password"])
        d["player_password"] = word = new()
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=2)
                f.write("\n")
            os.chmod(name, 0o600)
            os.replace(name, path)
        except BaseException:
            os.unlink(name)
            raise
        return word
    except (OSError, ValueError, AttributeError):
        pass
    try:
        word = other.read_text(encoding="utf-8").strip()
        if word:
            return word
    except OSError:
        pass
    word = new()
    try:
        other.parent.mkdir(parents=True, exist_ok=True)
        other.touch(0o600)
        other.write_text(word, encoding="utf-8")
    except OSError:
        pass   # then it is another one after the next start
    return word
