"""Generation-boundary translation uses committed clocks, never progress."""
import unittest

from test_ts_coverage import _pat, _pmt, _pes
from xcstream.publication_timeline import PublicationTimeline, BoundaryError


def packet(pid, pts, cc=0, *, video=True, dts=None, pcr=None):
    data = _pes(pid, pts, cc, video=video, dts=dts)
    if pcr is None:
        return data
    base, ext = divmod(pcr % ((1 << 33) * 300), 300)
    encoded = bytes(((base >> 25) & 255, (base >> 17) & 255,
                     (base >> 9) & 255, (base >> 1) & 255,
                     ((base & 1) << 7) | 0x7e | (ext >> 8), ext & 255))
    return data[:3] + bytes((data[3] | 0x20, 7, 0x10)) + encoded + data[4:180]


def sample(video=90000, audio=90000, dts=None, cc=0):
    return (_pat(cc) + _pmt(cc) + packet(256, video, cc, dts=dts,
            pcr=(video if dts is None else dts) * 300) +
            packet(257, audio, cc, video=False))


def aac_packet(pts, frames=1):
    pes = packet(257, pts, video=False)[4:18]
    adts = bytes((255, 241, 0x4c, 0x80, 1, 0x1f, 0xfc, 0))
    body = pes + adts*frames
    return b'\x47\x41\x01\x10'+body+b'\xff'*(184-len(body))


class PublicationTimelineTests(unittest.TestCase):
    def publish(self, timeline, generation, data):
        output = timeline.feed(generation, data)
        if output:
            timeline.commit(generation)
        return output

    def test_first_generation_is_byte_exact(self):
        t = PublicationTimeline(); t.begin_generation(1)
        data = sample()
        self.assertEqual(self.publish(t, 1, data), data)
        self.assertEqual(t.frontier_27mhz, 90000 * 300)

    def test_only_commit_advances_frontier(self):
        t = PublicationTimeline(); t.begin_generation(1)
        self.assertTrue(t.feed(1, sample()))
        self.assertIsNone(t.frontier_27mhz)
        t.commit(1)
        self.assertEqual(t.frontier_27mhz, 27000000)

    def test_slate_priming_and_bframe_decode_lead_are_measured(self):
        for pts, audio, dts in ((0, -1920, 0), (1920, 0, -16080)):
            with self.subTest(dts=dts):
                t = PublicationTimeline(); t.begin_generation(1)
                self.publish(t, 1, sample(900000, 910000))
                old = t.frontier_27mhz
                t.begin_generation(2)
                out = self.publish(t, 2, sample(pts, audio, dts))
                self.assertEqual(len(out), 752)
                self.assertGreater(t.last_boundary['first_min_27mhz'], old)
                self.assertEqual(t.shift_90khz, 910001 - min(pts, audio, dts))

    def test_reordered_pts_highwater_not_last_packet_is_frontier(self):
        t = PublicationTimeline(); t.begin_generation(1)
        self.publish(t, 1, sample(990000, 900000, 880000))
        self.publish(t, 1, packet(256, 910000, 1, dts=900000))
        self.assertEqual(t.frontier_27mhz, 990000 * 300)
        t.begin_generation(2)
        self.publish(t, 2, sample())
        self.assertEqual(t.last_boundary['first_min_27mhz'], 990001 * 300)

    def test_delayed_audio_retains_all_prefix_bytes_without_readiness(self):
        t = PublicationTimeline(); t.begin_generation(1)
        self.publish(t, 1, sample())
        t.begin_generation(2)
        prefix = _pat() + _pmt() + packet(256, 0, pcr=0)
        self.assertEqual(t.feed(2, prefix), b'')
        out = self.publish(t, 2, packet(257, -1920, video=False))
        self.assertEqual(len(out), len(prefix) + 188)

    def test_byte_chunk_boundaries_preserve_all_packets(self):
        data = sample()
        for size in (1, 17, 187, 188, 189, 65536):
            t = PublicationTimeline(); t.begin_generation(1)
            output = bytearray()
            for start in range(0, len(data), size):
                output.extend(self.publish(t, 1, data[start:start+size]))
            self.assertEqual(bytes(output), data)

    def test_translation_is_fixed_and_preserves_internal_gaps_regressions(self):
        t = PublicationTimeline(); t.begin_generation(1)
        self.publish(t, 1, sample(900000, 900000))
        t.begin_generation(2)
        self.publish(t, 2, sample())
        shift = t.shift_90khz
        for pts in (1800000, 1801000, 92000):
            self.publish(t, 2, packet(256, pts, 1, pcr=pts*300))
            self.assertEqual(t.shift_90khz, shift)

    def test_wrap_uses_clock_epoch_not_huge_backward_shift(self):
        t = PublicationTimeline(); t.begin_generation(1, origin_us=((1 << 33)-90000)*1000000//90000)
        self.publish(t, 1, sample((1 << 33)-90000, (1 << 33)-90000))
        self.publish(t, 1, packet(256, 90000, 1, pcr=90000*300))
        self.assertEqual(t.frontier_27mhz, ((1 << 33)+90000)*300)

    def test_stale_generation_cannot_prepare_or_commit(self):
        t = PublicationTimeline(); t.begin_generation(1)
        t.feed(1, sample()); t.begin_generation(2)
        self.assertEqual(t.feed(1, sample()), b'')
        t.commit(1)
        self.assertIsNone(t.frontier_27mhz)

    def test_pending_write_survives_writer_recreation(self):
        t = PublicationTimeline(); t.begin_generation(1)
        out = t.feed(1, sample())
        self.assertEqual(t.prepared, out)
        self.assertIsNone(t.frontier_27mhz)
        t.commit(1)
        self.assertEqual(t.prepared, b'')

    def test_boundary_buffer_is_bounded_and_never_silently_discards(self):
        t = PublicationTimeline(max_pending=752); t.begin_generation(1)
        self.publish(t, 1, sample()); t.begin_generation(2)
        with self.assertRaises(BoundaryError):
            t.feed(2, _pat() + _pmt() + packet(256, 0, pcr=0)*4)
        self.assertEqual(t.frontier_27mhz, 90000*300)

    def test_first_generation_does_not_wait_for_delayed_elementary_stream(self):
        t = PublicationTimeline(); t.begin_generation(1)
        data = _pat()+_pmt()+packet(256, 90000, pcr=27000000)
        self.assertEqual(self.publish(t, 1, data), data)

    def test_partial_write_frontier_and_retry_are_exact(self):
        t = PublicationTimeline(); t.begin_generation(1)
        out = t.feed(1, sample(90000, 180000))
        t.commit_bytes(1, 3*188)
        self.assertEqual(t.frontier_27mhz, 90000*300)
        self.assertEqual(t.remaining, out[3*188:])
        t.commit(1)
        self.assertEqual(t.frontier_27mhz, 180000*300)
        self.assertEqual(t.remaining, b'')

    def test_split_pes_clock_header_is_not_lost_or_reordered(self):
        t = PublicationTimeline(); t.begin_generation(1)
        original = packet(256, 90000, dts=84000)
        payload = original[4:23]
        # One byte of PES start code in the first packet; the remainder follows.
        first = original[:3]+b'\x30'+bytes([182, 0])+b'\xff'*181+payload[:1]
        second = b'\x47\x01\x00\x11'+payload[1:]+b'\xff'*(184-len(payload[1:]))
        data = _pat()+_pmt()+first+second+packet(257, 90000, video=False)
        out = self.publish(t, 1, data)
        self.assertEqual(out, data)
        self.assertEqual(t.frontier_27mhz, 90000*300)

    def test_generation_counter_translation_preserves_later_source_gap(self):
        t = PublicationTimeline(); t.begin_generation(1)
        self.publish(t, 1, sample(cc=7))
        t.begin_generation(2)
        out = self.publish(t, 2, sample(cc=0))
        self.assertTrue(all((out[i+3]&15)==8 for i in range(0, len(out), 188)))
        # A genuine incoming CC jump by three remains a jump by three.
        out = self.publish(t, 2, packet(256, 100000, 3, pcr=30000000))
        self.assertEqual(out[3]&15, 11)

    def test_slate_does_not_overwrite_committed_source_codec(self):
        t = PublicationTimeline(); t.begin_generation(1)
        # PMT stream_type is transport metadata, not sampled codec guessing.
        pmt = bytearray(_pmt()); pmt[17] = 0x24
        self.publish(t, 1, _pat()+bytes(pmt)+sample()[376:])
        self.assertEqual(t.source_codec, 'hevc')
        t.begin_generation(2, source=False)
        self.publish(t, 2, sample())
        self.assertEqual(t.source_codec, 'hevc')

    def test_faulted_boundary_does_not_accumulate_retried_input(self):
        t = PublicationTimeline(max_pending=752); t.begin_generation(1)
        self.publish(t, 1, sample()); t.begin_generation(2)
        for _ in range(5):
            with self.assertRaises(BoundaryError):
                t.feed(2, _pat()+_pmt()+packet(256, 0, pcr=0)*4)
        self.assertLessEqual(len(t._pending), 752)

    def test_complete_aac_sample_extent_not_just_start_pts_is_covered(self):
        t = PublicationTimeline(); t.begin_generation(1)
        self.publish(t, 1, _pat()+_pmt()+packet(256, 90000, pcr=27000000)+aac_packet(90000))
        self.assertEqual(t.frontier_27mhz, 27000000)
        self.assertEqual(t.audio_end_27mhz, 27576000)
        t.begin_generation(2)
        self.publish(t, 2, sample(0, 0))
        self.assertEqual(t.last_boundary['first_min_27mhz'], 27576000)

    def test_multiple_aac_access_units_in_one_pes_are_all_accounted(self):
        t = PublicationTimeline(); t.begin_generation(1)
        self.publish(t, 1, _pat()+_pmt()+aac_packet(90000, frames=3))
        self.assertEqual(t.audio_end_27mhz, 27000000+3*576000)

    def test_uncommitted_aac_duration_does_not_advance_frontier(self):
        t = PublicationTimeline(); t.begin_generation(1)
        t.feed(1, _pat()+_pmt()+aac_packet(90000))
        self.assertIsNone(t.audio_end_27mhz)
        t.commit_bytes(1, 2*188+4+14)
        self.assertIsNone(t.audio_end_27mhz)
        t.commit(1)
        self.assertEqual(t.audio_end_27mhz, 27576000)


if __name__ == '__main__':
    unittest.main()
