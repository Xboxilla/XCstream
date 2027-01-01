"""Session-owned, bounded *generation-boundary* MPEG-TS clock alignment.

No media decoding, recovery decisions, clock smoothing or gap repair. One
translation is latched at a producer boundary, then applied unchanged to its
PES PTS/DTS and PCR. Elementary payload, packet order and A/V differences stay
unchanged. Only acknowledged public writes advance the committed frontier.
The caller serializes feed/commit/begin_generation with its ownership lock.
"""
from __future__ import annotations

TS = 188
WRAP = 1 << 33
PCR_WRAP = WRAP * 300
MAX_PENDING = 2 * 1024 * 1024
AV_TYPES = {1, 2, 3, 4, 0x0f, 0x10, 0x11, 0x1b, 0x24, 0x42, 0x81, 0x87}


class BoundaryError(ValueError):
    """Publication cannot prove a bounded generation boundary; never guess."""


def _decode_pts(field):
    if len(field) != 5 or not all(field[i] & 1 for i in (0, 2, 4)):
        raise BoundaryError('invalid PES clock markers')
    return (((field[0] >> 1) & 7) << 30 | field[1] << 22 |
            (field[2] >> 1) << 15 | field[3] << 7 | field[4] >> 1)


def _encode_pts(field, value):
    value %= WRAP
    return bytes(((field[0] & 0xf0) | ((value >> 30) << 1) | 1,
                  (value >> 22) & 255, ((value >> 15) & 127) * 2 + 1,
                  (value >> 7) & 255, (value & 127) * 2 + 1))


class PublicationTimeline:
    def __init__(self, *, max_pending=MAX_PENDING):
        self.max_pending = max_pending
        self.frontier_27mhz = None
        self.audio_end_27mhz = None
        self._committed_cc = {}
        self.source_codec = None
        self.generation = 0
        self.last_boundary = None
        self.prepared = b''
        self.begin_generation(0)

    def begin_generation(self, generation, *, origin_us=0, source=True):
        self.generation = generation
        self.origin_27mhz = origin_us * 27
        self.shift_90khz = None
        self.prepared = b''
        self._prepared_frontier = None
        self._prepared_fields = []
        self._written = 0
        self._pending = bytearray()
        self._scanned = 0
        self._fields = []
        self._counter_fields = []
        self._counter_offsets = {}
        self._prepared_counters = []
        self._sections = {}
        self._headers = {}
        self._aac_pids = set()
        self._aac = {}
        self._pmts = set()
        self._expected = set()
        self._observed = set()
        self._pcr_pid = None
        self._pcr_seen = False
        self._clocks = {}
        self._source = source
        self._video_codec = None
        self._error = None
        self._boundary_frontier = (None if self.frontier_27mhz is None else
                                   max(self.frontier_27mhz + 300, self.audio_end_27mhz or 0))

    def _field(self, pid, kind, coordinates, raw):
        key = (pid, kind)
        previous = self._clocks.get(key, self.origin_27mhz)
        # Nearest 33-bit epoch, preserving ordinary B-frame reordering. No
        # correction of a source regression inside the generation is made.
        value = raw + ((previous - raw + PCR_WRAP // 2) // PCR_WRAP) * PCR_WRAP
        self._clocks[key] = value
        self._fields.append((coordinates, kind, value, pid))
        if kind == 'pcr':
            if pid == self._pcr_pid:
                self._pcr_seen = True
        else:
            self._observed.add(pid)

    def _section(self, pid, payload, start):
        if start:
            if not payload:
                return
            pointer = payload[0]
            payload = payload[1 + pointer:]
            self._sections[pid] = bytearray()
        section = self._sections.get(pid)
        if section is None:
            return
        section.extend(payload)
        if len(section) < 3:
            return
        size = 3 + ((section[1] & 15) << 8 | section[2])
        if size > 4096:
            raise BoundaryError('PSI section exceeds bound')
        if len(section) < size:
            return
        self._sections.pop(pid, None)
        section = section[:size]
        if pid == 0 and section[0] == 0 and size >= 12:
            for pos in range(8, size - 4, 4):
                if int.from_bytes(section[pos:pos+2], 'big'):
                    self._pmts.add((section[pos+2] & 31) << 8 | section[pos+3])
            if len(self._pmts) > 16:
                raise BoundaryError('too many transport programs')
        elif pid in self._pmts and section[0] == 2 and size >= 16:
            self._pcr_pid = (section[8] & 31) << 8 | section[9]
            pos = 12 + ((section[10] & 15) << 8 | section[11])
            expected = set()
            audio = set()
            while pos + 5 <= size - 4:
                kind = section[pos]
                if kind in (0x1b, 0x24):
                    self._video_codec = 'h264' if kind == 0x1b else 'hevc'
                stream_pid = (section[pos+1] & 31) << 8 | section[pos+2]
                if kind == 0x0f:
                    self._aac_pids.add(stream_pid)
                length = (section[pos+3] & 15) << 8 | section[pos+4]
                descriptors = section[pos+5:pos+5+length]
                private_audio = kind == 6 and any(x in descriptors for x in (b'AC-3', b'EAC3'))
                if private_audio or kind in (3, 4, 0x0f, 0x11, 0x81, 0x87):
                    audio.add(stream_pid)
                elif kind in AV_TYPES:
                    expected.add(stream_pid)
                pos += 5 + length
            if audio:  # more tracks can be silent, and a boundary must not wait for those
                expected.add(min(audio))
            if len(expected) + len(audio) > 32:
                raise BoundaryError('too many elementary streams')
            self._expected.update(expected)

    def _aac_payload(self, pid, payload, positions):
        """Count complete ADTS access units, without decoding or changing them.

        PES PTS marks the first sample, not the end of its AAC access units.
        A boundary inside the last 1024-sample unit is an actual audio overlap.
        ADTS supplies exact sample rate/block count; no guessed guard/cadence.
        """
        state = self._aac.get(pid)
        if state is None or state['pts'] is None:
            return
        rates = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
                 16000, 12000, 11025, 8000, 7350)
        pos = 0
        while pos < len(payload):
            if state['remaining']:
                count = min(state['remaining'], len(payload)-pos)
                state['remaining'] -= count; pos += count
                if state['remaining']:
                    continue
                state['samples'] += state['blocks'] * 1024
                end = state['pts'] + (state['samples']*27000000 + state['rate']-1)//state['rate']
                self._fields.append(([positions[pos-1]], 'aac_end', end, pid))
                state['header'].clear()
            else:
                header = state['header']
                count = min(7-len(header), len(payload)-pos)
                header.extend(payload[pos:pos+count]); pos += count
                if len(header) < 7:
                    continue
                index = (header[2] >> 2) & 15
                size = ((header[3] & 3) << 11) | (header[4] << 3) | (header[5] >> 5)
                if header[0] != 255 or (header[1] & 0xf6) != 0xf0 or index >= len(rates) or size <= 7:
                    self._aac.pop(pid, None)
                    return  # Missing structural duration stays unknown.
                if state['rate'] not in (None, rates[index]):
                    self._aac.pop(pid, None)
                    return
                state['rate'] = rates[index]
                state['blocks'] = 1 + (header[6] & 3)
                state['remaining'] = size - 7

    def _packet(self, start):
        b = self._pending
        if b[start] != 0x47:
            raise BoundaryError('unaligned transport packet')
        pid = (b[start+1] & 31) << 8 | b[start+2]
        pusi = bool(b[start+1] & 0x40)
        control = (b[start+3] >> 4) & 3
        if not control or b[start+1] & 0x80 or b[start+3] & 0xc0:
            raise BoundaryError('invalid or scrambled public transport packet')
        counter = b[start+3] & 15
        if pid not in self._counter_offsets:
            previous_cc = self._committed_cc.get(pid)
            expected = (previous_cc + (control in (1, 3))) if previous_cc is not None else counter
            self._counter_offsets[pid] = (expected - counter) & 15
        self._counter_fields.append((start+3, pid, (counter+self._counter_offsets[pid]) & 15))
        cursor = start + 4
        if control in (2, 3):
            size = b[cursor]
            if cursor + size + 1 > start + TS:
                raise BoundaryError('invalid adaptation field')
            if size >= 7 and b[cursor+1] & 0x10:
                p = cursor + 2
                base = b[p] << 25 | b[p+1] << 17 | b[p+2] << 9 | b[p+3] << 1 | b[p+4] >> 7
                extension = (b[p+4] & 1) << 8 | b[p+5]
                if extension >= 300:
                    raise BoundaryError('invalid PCR extension')
                self._field(pid, 'pcr', list(range(p, p+6)), base * 300 + extension)
            cursor += size + 1
        if control == 2 or cursor >= start + TS:
            return
        payload = b[cursor:start+TS]
        if pid == 0 or pid in self._pmts:
            self._section(pid, payload, pusi)
            return
        if pusi:
            if payload[:3] != b'\0\0\1'[:min(3, len(payload))]:
                return
            self._headers[pid] = (bytearray(), [])
            self._aac.pop(pid, None)
        header = self._headers.get(pid)
        if header is None:
            self._aac_payload(pid, payload, list(range(cursor, start+TS)))
            return
        values, coordinates = header
        take = min(264 - len(values), len(payload))
        values.extend(payload[:take]); coordinates.extend(range(cursor, cursor+take))
        if len(values) < 9:
            return
        if values[:3] != b'\0\0\1':
            raise BoundaryError('invalid split PES start')
        flags = values[7] >> 6
        count = 19 if flags == 3 else 14 if flags == 2 else 9
        count = max(count, 9+values[8])
        if len(values) < count:
            return
        if flags in (2, 3):
            self._field(pid, 'pts', coordinates[9:14], _decode_pts(values[9:14])*300)
        if flags == 3:
            self._field(pid, 'dts', coordinates[14:19], _decode_pts(values[14:19])*300)
        if pid in self._aac_pids:
            self._aac[pid] = dict(pts=self._clocks.get((pid, 'pts')), header=bytearray(),
                                  remaining=0, samples=0, blocks=0, rate=None)
            self._aac_payload(pid, values[count:]+payload[take:],
                              coordinates[count:]+list(range(cursor+take, start+TS)))
        self._headers.pop(pid, None)

    def feed(self, generation, data):
        if generation != self.generation:
            return b''
        if self._error is not None:
            raise self._error
        try:
            return self._feed(generation, data)
        except BoundaryError as exc:
            self._error = exc
            raise

    def _feed(self, generation, data):
        if generation != self.generation:
            return b''
        if self.prepared:
            raise BoundaryError('prior publication batch not committed')
        if len(self._pending) + len(data) > self.max_pending:
            raise BoundaryError('initial clock evidence exceeds publication bound')
        self._pending.extend(data)
        while self._scanned + TS <= len(self._pending):
            self._packet(self._scanned)
            self._scanned += TS
        if self._headers:
            return b''
        if self.shift_90khz is None:
            if self._boundary_frontier is not None and (
                    not self._expected or not self._expected <= self._observed or not self._pcr_seen):
                return b''
            minimum = min((value for _, kind, value, _ in self._fields if kind != 'aac_end'), default=0)
            self.shift_90khz = (0 if self._boundary_frontier is None else
                               max(0, (self._boundary_frontier - minimum + 299) // 300))
            self.last_boundary = dict(generation=generation,
                previous_frontier_27mhz=self.frontier_27mhz,
                input_min_27mhz=minimum,
                first_min_27mhz=minimum+self.shift_90khz*300,
                shift_90khz=self.shift_90khz)
        output = self._pending[:self._scanned]
        values = []
        for coordinates, kind, value, pid in self._fields:
            shifted = value + self.shift_90khz * 300
            values.append(shifted)
            if not self.shift_90khz or kind == 'aac_end':
                continue
            original = bytes(output[p] for p in coordinates)
            if kind == 'pcr':
                base, ext = divmod(shifted % PCR_WRAP, 300)
                encoded = bytes(((base >> 25) & 255, (base >> 17) & 255,
                    (base >> 9) & 255, (base >> 1) & 255,
                    ((base & 1) << 7) | (original[4] & 0x7e) | (ext >> 8), ext & 255))
            else:
                encoded = _encode_pts(original, shifted // 300)
            for pos, value in zip(coordinates, encoded):
                output[pos] = value
        for pos, pid, counter in self._counter_fields:
            output[pos] = (output[pos] & 0xf0) | counter
        self.prepared = bytes(output)
        self._prepared_frontier = max(values) if values else None
        self._prepared_fields = [(max(positions)+1, value+self.shift_90khz*300, kind)
                                 for positions, kind, value, pid in self._fields]
        self._prepared_counters = list(self._counter_fields)
        self._written = 0
        del self._pending[:self._scanned]
        self._scanned = 0
        self._fields.clear()
        self._counter_fields.clear()
        return self.prepared

    def commit(self, generation):
        self.commit_bytes(generation, len(self.prepared) - self._written)

    @property
    def remaining(self):
        return self.prepared[self._written:]

    @property
    def partial_commit_pending(self):
        return bool(self._written and self.remaining)

    def commit_bytes(self, generation, count):
        if generation != self.generation or not self.prepared:
            return
        self._written += count
        if not 0 <= self._written <= len(self.prepared):
            raise BoundaryError('invalid committed byte count')
        for end, value, kind in self._prepared_fields:
            if end <= self._written:
                if kind == 'aac_end':
                    self.audio_end_27mhz = max(self.audio_end_27mhz or value, value)
                else:
                    self.frontier_27mhz = value if self.frontier_27mhz is None else max(self.frontier_27mhz, value)
        for pos, pid, counter in self._prepared_counters:
            if pos + (TS - 3) <= self._written:
                self._committed_cc[pid] = counter
        if self._source and self._video_codec is not None and self._written:
            self.source_codec = self._video_codec
        if self._written == len(self.prepared):
            self.prepared = b''
            self._prepared_frontier = None
            self._prepared_fields = []
            self._prepared_counters = []
            self._written = 0
