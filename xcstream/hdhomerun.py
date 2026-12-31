"""Optional HDHomeRun HTTP projection over XCstream's authoritative lineup.

The persisted state in this module is an identity ledger only.  It never
contains a playable URL or a second channel lineup; current names, URLs and
availability always come from the caller's compiled M3U snapshot.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import quote


_STATE_VERSION = 1
_GUIDE_NUMBER_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?\Z")
_DEVICE_CHECKSUM = (0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB,
                    0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0)
_ALIAS_LIMIT = 8


class HDHomeRunIdentityError(RuntimeError):
    """The stable projection identity ledger could not be proven durable."""


@dataclass(frozen=True)
class HDHomeRunChannel:
    guide_number: str
    guide_name: str
    channel_id: str


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _normalized(value: object) -> str:
    return unicodedata.normalize("NFKC", _text(value)).casefold()


def _fingerprint(kind: str, value: object) -> str:
    normalized = _normalized(value)
    if not normalized:
        return ""
    return hashlib.sha256(f"{kind}\0{normalized}".encode("utf-8")).hexdigest()


def _url_fingerprint(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return hashlib.sha256(f"url\0{text}".encode("utf-8")).hexdigest()


def _new_device_id() -> str:
    """Create an eight-digit HDHomeRun-compatible ID with a valid checksum."""
    first = [secrets.randbelow(16) for _ in range(7)]
    last = (
        _DEVICE_CHECKSUM[first[0]] ^ first[1]
        ^ _DEVICE_CHECKSUM[first[2]] ^ first[3]
        ^ _DEVICE_CHECKSUM[first[4]] ^ first[5]
        ^ _DEVICE_CHECKSUM[first[6]]
    )
    return "".join(f"{nibble:X}" for nibble in (*first, last))


def _guide_sort_key(value: str) -> tuple[tuple[int, object], ...]:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"([0-9]+)", value)
        if part
    )


class HDHomeRunProjection:
    """Generation-neutral HDHR identities plus one current lineup snapshot."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state_path: Path | None = None
        self._state: dict[str, object] | None = None
        self._active: dict[str, HDHomeRunChannel] = {}

    @staticmethod
    def _empty_state() -> dict[str, object]:
        return {
            "version": _STATE_VERSION,
            "device_id": _new_device_id(),
            "next_guide_number": 1,
            "identities": [],
        }

    @staticmethod
    def _validated_state(raw: object) -> dict[str, object]:
        if not isinstance(raw, dict) or raw.get("version") != _STATE_VERSION:
            raise HDHomeRunIdentityError("unsupported identity-ledger format")
        device_id = str(raw.get("device_id", "")).upper()
        if not re.fullmatch(r"[0-9A-F]{8}", device_id):
            raise HDHomeRunIdentityError("invalid persisted device identity")
        identities = raw.get("identities")
        if not isinstance(identities, list):
            raise HDHomeRunIdentityError("invalid persisted channel identities")
        clean: list[dict[str, object]] = []
        guides: set[str] = set()
        for item in identities:
            if not isinstance(item, dict):
                raise HDHomeRunIdentityError("invalid persisted channel identity")
            guide = str(item.get("guide_number", ""))
            if not _GUIDE_NUMBER_RE.fullmatch(guide) or guide in guides:
                raise HDHomeRunIdentityError("invalid or duplicate GuideNumber")
            guides.add(guide)
            record: dict[str, object] = {"guide_number": guide}
            for key in (
                "tvg_keys", "channel_number_keys", "name_keys", "url_keys",
            ):
                values = item.get(key, [])
                if not isinstance(values, list) or not all(
                    isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                    for value in values
                ):
                    raise HDHomeRunIdentityError("invalid identity alias")
                record[key] = list(dict.fromkeys(values))[-_ALIAS_LIMIT:]
            clean.append(record)
        try:
            next_number = max(1, int(raw.get("next_guide_number", 1)))
        except (TypeError, ValueError) as exc:
            raise HDHomeRunIdentityError("invalid GuideNumber allocator") from exc
        return {
            "version": _STATE_VERSION,
            "device_id": device_id,
            "next_guide_number": next_number,
            "identities": clean,
        }

    def _load(self, path: Path) -> None:
        expanded = path.expanduser().absolute()
        if expanded.is_symlink():
            raise HDHomeRunIdentityError("identity ledger cannot be a symlink")
        resolved = expanded.resolve(strict=False)
        if self._state_path == resolved and self._state is not None:
            return
        if resolved.exists():
            try:
                raw = json.loads(resolved.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError) as exc:
                raise HDHomeRunIdentityError("identity ledger is unreadable") from exc
            state = self._validated_state(raw)
        else:
            state = self._empty_state()
        self._state_path = resolved
        self._state = state
        self._active = {}

    @staticmethod
    def _write(path: Path, state: dict[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink():
            raise HDHomeRunIdentityError("identity ledger cannot be a symlink")
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
            if hasattr(os, "O_DIRECTORY"):
                directory_fd = -1
                try:
                    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    os.fsync(directory_fd)
                except OSError:
                    pass
                finally:
                    if directory_fd >= 0:
                        try:
                            os.close(directory_fd)
                        except OSError:
                            pass
        except Exception as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(exc, HDHomeRunIdentityError):
                raise
            raise HDHomeRunIdentityError("identity ledger could not be saved") from exc

    @staticmethod
    def _metadata(channel_id: str, item: Mapping[str, object]) -> dict[str, str]:
        raw_attrs = item.get("raw_attrs")
        attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
        channel_number = _text(attrs.get("tvg-chno", ""))
        tvg_id = _text(item.get("tvg_id", "") or attrs.get("tvg-id", ""))
        return {
            "channel_id": str(channel_id),
            "name": _text(item.get("name", "")) or str(channel_id),
            "tvg_key": _fingerprint("tvg", tvg_id),
            "channel_number": channel_number,
            "channel_number_key": _fingerprint("chno", channel_number),
            "name_key": _fingerprint("name", item.get("name", "")),
            "url_key": _url_fingerprint(item.get("url", "")),
        }

    @staticmethod
    def _claim_unique(
        current: list[dict[str, str]],
        records: list[dict[str, object]],
        assigned: dict[int, int],
        current_key: str,
        record_key: str,
    ) -> None:
        current_by_token: dict[str, list[int]] = {}
        record_by_token: dict[str, list[int]] = {}
        claimed_records = set(assigned.values())
        for index, item in enumerate(current):
            token = item.get(current_key, "")
            if index not in assigned and token:
                current_by_token.setdefault(token, []).append(index)
        for index, record in enumerate(records):
            if index in claimed_records:
                continue
            for token in record.get(record_key, []):
                record_by_token.setdefault(str(token), []).append(index)
        for token, current_indexes in current_by_token.items():
            record_indexes = record_by_token.get(token, [])
            if (
                len(current_indexes) == 1
                and len(record_indexes) == 1
                and record_indexes[0] not in assigned.values()
            ):
                assigned[current_indexes[0]] = record_indexes[0]

    @staticmethod
    def _claim_name_url_pairs(
        current: list[dict[str, str]],
        records: list[dict[str, object]],
        assigned: dict[int, int],
    ) -> None:
        claimed_records = set(assigned.values())
        for current_index, item in enumerate(current):
            if current_index in assigned or not item["name_key"] or not item["url_key"]:
                continue
            matches = [
                record_index
                for record_index, record in enumerate(records)
                if record_index not in claimed_records
                and item["name_key"] in record.get("name_keys", [])
                and item["url_key"] in record.get("url_keys", [])
            ]
            if len(matches) == 1:
                assigned[current_index] = matches[0]
                claimed_records.add(matches[0])

    @staticmethod
    def _add_alias(record: dict[str, object], key: str, value: str) -> None:
        if not value:
            return
        values = [str(item) for item in record.get(key, []) if str(item) != value]
        values.append(value)
        record[key] = values[-_ALIAS_LIMIT:]

    @staticmethod
    def _allocate_guide(
        desired: str,
        used: set[str],
        next_number: int,
    ) -> tuple[str, int]:
        if _GUIDE_NUMBER_RE.fullmatch(desired) and desired not in used:
            return desired, next_number
        candidate = max(1, next_number)
        while str(candidate) in used:
            candidate += 1
        return str(candidate), candidate + 1

    def reconcile(
        self,
        lineup: Mapping[str, Mapping[str, object]],
        state_path: Path,
    ) -> tuple[HDHomeRunChannel, ...]:
        """Atomically publish identities for one already-compiled M3U snapshot."""
        current = [self._metadata(str(channel_id), item) for channel_id, item in lineup.items()]
        with self._lock:
            previous = self._state_path, self._state, self._active
            self._load(state_path)
            assert self._state is not None
            original = json.dumps(self._state, sort_keys=True, separators=(",", ":"))
            pending = json.loads(original)
            records = pending["identities"]
            assert isinstance(records, list)
            assigned: dict[int, int] = {}
            self._claim_unique(current, records, assigned, "tvg_key", "tvg_keys")
            self._claim_unique(
                current, records, assigned,
                "channel_number_key", "channel_number_keys",
            )
            self._claim_name_url_pairs(current, records, assigned)
            self._claim_unique(current, records, assigned, "url_key", "url_keys")
            self._claim_unique(current, records, assigned, "name_key", "name_keys")

            used = {str(record["guide_number"]) for record in records}
            next_number = int(self._state["next_guide_number"])
            for current_index, item in enumerate(current):
                record_index = assigned.get(current_index)
                if record_index is None:
                    guide, next_number = self._allocate_guide(
                        item["channel_number"], used, next_number,
                    )
                    record = {
                        "guide_number": guide,
                        "tvg_keys": [],
                        "channel_number_keys": [],
                        "name_keys": [],
                        "url_keys": [],
                    }
                    records.append(record)
                    record_index = len(records) - 1
                    assigned[current_index] = record_index
                    used.add(guide)
                record = records[record_index]
                self._add_alias(record, "tvg_keys", item["tvg_key"])
                self._add_alias(
                    record, "channel_number_keys", item["channel_number_key"],
                )
                self._add_alias(record, "name_keys", item["name_key"])
                self._add_alias(record, "url_keys", item["url_key"])
            pending["next_guide_number"] = next_number

            updated = json.dumps(pending, sort_keys=True, separators=(",", ":"))
            if updated != original or not Path(state_path).exists():
                try:
                    self._write(Path(state_path), pending)
                except Exception as exc:
                    self._state_path, self._state, self._active = previous
                    if isinstance(exc, HDHomeRunIdentityError): raise
                    raise HDHomeRunIdentityError("identity ledger could not be saved") from exc

            active = {
                str(records[record_index]["guide_number"]): HDHomeRunChannel(
                    guide_number=str(records[record_index]["guide_number"]),
                    guide_name=item["name"],
                    channel_id=item["channel_id"],
                )
                for current_index, item in enumerate(current)
                for record_index in (assigned[current_index],)
            }
            self._state = pending
            self._active = active
            return tuple(sorted(active.values(), key=lambda item: _guide_sort_key(item.guide_number)))

    def clear_active(self) -> None:
        with self._lock:
            self._active = {}

    def resolve(self, guide_number: str) -> HDHomeRunChannel | None:
        with self._lock:
            return self._active.get(str(guide_number))

    def channels(self) -> tuple[HDHomeRunChannel, ...]:
        with self._lock:
            return tuple(
                sorted(self._active.values(), key=lambda item: _guide_sort_key(item.guide_number))
            )

    def device_id(self) -> str:
        with self._lock:
            return str(self._state.get("device_id", "")) if self._state else ""

    def lineup_payload(self, base_url: str) -> list[dict[str, str]]:
        base = str(base_url).rstrip("/")
        return [
            {
                "GuideNumber": channel.guide_number,
                "GuideName": channel.guide_name,
                "URL": f"{base}/auto/v{quote(channel.guide_number, safe='.')}",
            }
            for channel in self.channels()
        ]
