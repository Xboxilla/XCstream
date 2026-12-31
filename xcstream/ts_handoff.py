"""Bounded MPEG-TS container handoff for recovery producer changes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


TS_PACKET = 188
PCR_MODULUS = (1 << 33) * 300
PCR_HALF_MODULUS = PCR_MODULUS // 2


@dataclass(frozen=True)
class TSHandoffSnapshot:
    packet_count: int
    tracked_pids: int
    last_pcr: Optional[int]
    pcr_offset: int


def _pcr(packet: bytearray) -> Optional[tuple[int, int]]:
    control = (packet[3] >> 4) & 0x3
    if control not in (2, 3):
        return None
    length = packet[4]
    if length < 7 or 5 + length > TS_PACKET or not (packet[5] & 0x10):
        return None
    offset = 6
    base = (
        (packet[offset] << 25)
        | (packet[offset + 1] << 17)
        | (packet[offset + 2] << 9)
        | (packet[offset + 3] << 1)
        | (packet[offset + 4] >> 7)
    )
    extension = ((packet[offset + 4] & 0x1) << 8) | packet[offset + 5]
    return base * 300 + extension, offset


def _write_pcr(packet: bytearray, offset: int, value: int) -> None:
    normalized = int(value) % PCR_MODULUS
    base, extension = divmod(normalized, 300)
    packet[offset] = (base >> 25) & 0xFF
    packet[offset + 1] = (base >> 17) & 0xFF
    packet[offset + 2] = (base >> 9) & 0xFF
    packet[offset + 3] = (base >> 1) & 0xFF
    packet[offset + 4] = ((base & 0x1) << 7) | 0x7E | ((extension >> 8) & 0x1)
    packet[offset + 5] = extension & 0xFF


def _pcr_is_forward(previous: int, current: int) -> bool:
    """Compare fixed-width PCR values using the standard half-wrap rule."""
    distance = (int(current) - int(previous)) % PCR_MODULUS
    return 0 < distance < PCR_HALF_MODULUS


def _pat_pmt_pid(packet: bytes) -> Optional[int]:
    if len(packet) != TS_PACKET or ((packet[1] & 0x1F) << 8 | packet[2]) != 0:
        return None
    control = (packet[3] >> 4) & 0x3
    if control not in (1, 3) or not (packet[1] & 0x40):
        return None
    offset = 4
    if control == 3:
        offset += 1 + packet[4]
    if offset >= TS_PACKET:
        return None
    pointer = packet[offset]
    offset += 1 + pointer
    if offset + 12 > TS_PACKET or packet[offset] != 0x00:
        return None
    section_length = ((packet[offset + 1] & 0x0F) << 8) | packet[offset + 2]
    end = min(TS_PACKET, offset + 3 + section_length - 4)
    cursor = offset + 8
    while cursor + 4 <= end:
        program = (packet[cursor] << 8) | packet[cursor + 1]
        pid = ((packet[cursor + 2] & 0x1F) << 8) | packet[cursor + 3]
        if program:
            return pid
        cursor += 4
    return None


class TSContinuityAdapter:
    """Rewrite TS-header continuity and PCR only; PES payload stays opaque."""

    def __init__(self, *, pmt_pid: Optional[int] = None) -> None:
        self.pmt_pid = None if pmt_pid is None else int(pmt_pid)
        self._last_cc: dict[int, int] = {}
        self._last_pcr: Optional[int] = None
        self._pcr_offset = 0
        self._pcr_offset_known = False
        self._pat_packet: Optional[bytes] = None
        self._pmt_packet: Optional[bytes] = None
        self._packet_count = 0
        self._handoff_seen_pids: set[int] = set()

    @staticmethod
    def _pid(packet: bytes | bytearray) -> int:
        return ((packet[1] & 0x1F) << 8) | packet[2]

    def observe_original(self, data: bytes) -> bool:
        if len(data) % TS_PACKET:
            return False
        for offset in range(0, len(data), TS_PACKET):
            packet = data[offset : offset + TS_PACKET]
            if packet[0] != 0x47:
                return False
            pid = self._pid(packet)
            control = (packet[3] >> 4) & 0x3
            if control in (1, 3):
                self._last_cc[pid] = packet[3] & 0x0F
            observed_pcr = _pcr(bytearray(packet))
            if observed_pcr is not None:
                value, _ = observed_pcr
                if (
                    self._last_pcr is None
                    or _pcr_is_forward(self._last_pcr, value)
                ):
                    self._last_pcr = value
            if pid == 0:
                self._pat_packet = bytes(packet)
                discovered = _pat_pmt_pid(packet)
                if discovered is not None:
                    self.pmt_pid = discovered
            elif self.pmt_pid is not None and pid == self.pmt_pid:
                self._pmt_packet = bytes(packet)
            self._packet_count += 1
        return True

    def handoff(self, data: bytes, *, repeat_tables: bool = True) -> Optional[bytes]:
        if len(data) % TS_PACKET:
            return None
        output = bytearray()
        if repeat_tables:
            if self._pat_packet is not None:
                output.extend(self._rewrite_packet(bytearray(self._pat_packet), table_repeat=True))
            if self._pmt_packet is not None:
                output.extend(self._rewrite_packet(bytearray(self._pmt_packet), table_repeat=True))
        for offset in range(0, len(data), TS_PACKET):
            packet = bytearray(data[offset : offset + TS_PACKET])
            if packet[0] != 0x47:
                return None
            output.extend(self._rewrite_packet(packet))
        return bytes(output)

    def _rewrite_packet(self, packet: bytearray, *, table_repeat: bool = False) -> bytes:
        pid = self._pid(packet)
        control = (packet[3] >> 4) & 0x3
        has_payload = control in (1, 3)
        previous = self._last_cc.get(pid)
        if previous is not None:
            counter = (previous + 1) & 0x0F if has_payload else previous
            packet[3] = (packet[3] & 0xF0) | counter
        self._last_cc[pid] = packet[3] & 0x0F

        observed = _pcr(packet)
        if observed is not None:
            value, offset = observed
            if not self._pcr_offset_known:
                if (
                    self._last_pcr is not None
                    and not _pcr_is_forward(self._last_pcr, value)
                ):
                    self._pcr_offset = (
                        self._last_pcr + 1 - value
                    ) % PCR_MODULUS
                self._pcr_offset_known = True
            rewritten = (value + self._pcr_offset) % PCR_MODULUS
            if (
                self._last_pcr is not None
                and not _pcr_is_forward(self._last_pcr, rewritten)
            ):
                rewritten = (self._last_pcr + 1) % PCR_MODULUS
            _write_pcr(packet, offset, rewritten)
            self._last_pcr = rewritten

        # A discontinuity bit can only be set without changing payload when an
        # adaptation field already has at least one flags byte. Never shift PES
        # payload merely to manufacture the flag.
        first_handoff_packet = pid not in self._handoff_seen_pids
        if not table_repeat:
            self._handoff_seen_pids.add(pid)
        if (
            not table_repeat
            and first_handoff_packet
            and control in (2, 3)
            and packet[4] >= 1
        ):
            packet[5] |= 0x80
        self._packet_count += 1
        return bytes(packet)

    def snapshot(self) -> TSHandoffSnapshot:
        return TSHandoffSnapshot(
            self._packet_count,
            len(self._last_cc),
            self._last_pcr,
            self._pcr_offset,
        )


class TSContinuityStreamAdapter:
    """Chunk-boundary-safe wrapper around the bounded 188-byte adapter."""

    def __init__(self, *, pmt_pid: Optional[int] = None) -> None:
        self.adapter = TSContinuityAdapter(pmt_pid=pmt_pid)
        self._observe_carry = bytearray()
        self._handoff_carry = bytearray()
        self._first_handoff = True

    @staticmethod
    def _packets(carry: bytearray, data: bytes) -> bytes:
        carry.extend(data)
        length = len(carry) - (len(carry) % TS_PACKET)
        if length <= 0:
            return b""
        payload = bytes(carry[:length])
        del carry[:length]
        return payload

    def observe(self, data: bytes) -> bool:
        payload = self._packets(self._observe_carry, data)
        return True if not payload else self.adapter.observe_original(payload)

    def handoff(self, data: bytes) -> Optional[bytes]:
        payload = self._packets(self._handoff_carry, data)
        if not payload:
            return b""
        result = self.adapter.handoff(
            payload,
            repeat_tables=self._first_handoff,
        )
        if result is not None:
            self._first_handoff = False
        return result
