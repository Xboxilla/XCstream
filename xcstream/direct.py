"""Direct admission values only; no tuner, media or recovery authority."""
from dataclasses import dataclass, field
import hashlib
import re
import unicodedata
from urllib.parse import unquote, urlsplit

from .privacy import redact_sensitive_text


@dataclass(frozen=True)
class StreamSource:
    source_id: str
    name: str
    url: str = field(repr=False)
    xmltv_id: str = field(default="", repr=False)
    proxy_url: str = field(default="", repr=False)


def _header(headers, name: str, *, required: bool = False) -> str:
    values = headers.get_all(name, [])
    if len(values) > 1 or (required and not values):
        raise ValueError("Invalid Direct request headers")
    value = values[0] if values else ""
    if not value.isascii():  # names are sent as UTF-8, and headers are read as Latin-1
        try: value = value.encode("latin-1").decode("utf-8")
        except UnicodeError: pass
    if (len(value) > 4096 or any(unicodedata.category(c).startswith("C") for c in value)
            or (required and not value.strip())):
        raise ValueError("Invalid Direct request headers")
    return value.strip()


def _media_uri(value: str, *, proxy: bool = False) -> str:
    # HTTP(S) is the existing provider/HDHomeRun input contract. Never allow
    # local-file, pipe, concat, nested-protocol or command-like inputs here.
    schemes = {"http", "https", "socks5"} if proxy else {"http", "https"}
    try:
        parsed = urlsplit(value)
        if (parsed.scheme.lower() not in schemes or not parsed.hostname
                or parsed.fragment or parsed.port == 0
                or any(c.isspace() for c in value)
                or any(ord(c) < 32 or ord(c) == 127 for c in unquote(value))
                or "\\" in value or re.search(r'%(?![0-9a-fA-F]{2})', value)
                or (proxy and (parsed.path not in ("", "/") or parsed.query))):
            raise ValueError()
        # Invalid brackets/ports are rejected by urlsplit / parsed.port.
        parsed.port
    except (ValueError, TypeError):
        raise ValueError("Invalid Direct proxy URI" if proxy else "Invalid Direct source URI") from None
    return value


def source_from_headers(headers) -> StreamSource:
    url = _media_uri(_header(headers, "XCstream-Source", required=True))
    proxy = _header(headers, "XCstream-Proxy")
    if proxy:
        proxy = _media_uri(proxy, proxy=True)
    name = _header(headers, "XCstream-Name")
    name = " ".join(redact_sensitive_text(name).split())[:256] or "Direct Stream"
    xmltv = _header(headers, "XCstream-XMLTV-ID")
    return StreamSource("direct-" + hashlib.sha256(url.encode()).hexdigest(), name, url, xmltv, proxy)
