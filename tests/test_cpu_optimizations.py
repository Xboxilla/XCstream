"""Exact differential checks against the fingerprinted v0.9.13 observer."""
from fractions import Fraction
from dataclasses import replace
import random
import unittest
from unittest.mock import Mock

from cpu_oracle import baseline
from xcstream import ts_coverage as candidate
from xcstream.mux_telemetry import CommittedPacketMarker, MuxTelemetryLedger
from test_ts_coverage import _fixture, _pat, _pmt, _pes


class CadenceEquivalence(unittest.TestCase):
    def test_random_histories_wrap_jitter_reorder_resets_and_rates(self):
        rng = random.Random(191013)
        rates = [None, Fraction(0), Fraction(-5), Fraction(7,3), Fraction(25),
                 Fraction(30000,1001), Fraction(60000,1001), Fraction(50), 29.97]
        comparisons = 0
        for case in range(700):
            kind = rng.choice(('video', 'audio'))
            old, new = baseline._TrackTiming(kind), candidate._TrackTiming(kind)
            step = rng.choice((90,1000,1501,1502,1800,1920,2880,3003,3600,45000,90000))
            pts = rng.choice((0, candidate.PTS_WRAP-5000, rng.randrange(candidate.PTS_WRAP)))
            for i in range(rng.randrange(4,90)):
                if rng.random()<.06:
                    rate = rng.choice(rates);old.set_frame_rate(rate);new.set_frame_rate(rate)
                if rng.random()<.03:
                    reset = rng.choice((True,False))
                    old.reset('test discontinuity',reset_unwrap=reset)
                    new.reset('test discontinuity',reset_unwrap=reset)
                raw=(pts+rng.choice((0,0,0,1,-1,step,-step)))%candidate.PTS_WRAP
                self.assertEqual(old.observe(raw),new.observe(raw))
                self.assertEqual(old.observe_dts(raw-100),new.observe_dts(raw-100))
                expected=old.estimate();observed=new.estimate()
                self.assertEqual(expected,observed,(case,i,kind))
                self.assertIs(observed,new.estimate())
                self.assertEqual(old.last_dts,new.last_dts)
                comparisons+=1;pts+=step
        print(f'Cadence differential comparisons: {comparisons}',flush=True)


class WorkerEquivalence(unittest.TestCase):
    def workers(self, rate=Fraction(25)):
        workers=[];captures=[];ledgers=[]
        for module in (baseline,candidate):
            ledger=MuxTelemetryLedger(7);capture=[]
            def packets(g,p,capture=capture,ledger=ledger):
                capture.append(('packets',p));ledger.observe_committed_packets(g,p)
            worker=module.TSCoverageWorker(7,lambda g,v,a,capture=capture:capture.append((g,v,a)),
                                          frame_rate=rate,publish_packets=packets)
            workers.append(worker);captures.append(capture);ledgers.append(ledger)
        return workers,captures,ledgers

    def assert_worker_state(self,workers,captures,ledgers):
        self.assertEqual(captures[0],captures[1])
        self.assertEqual(workers[0].timing_boundaries(),workers[1].timing_boundaries())
        for field in ('_markers','_marker_ids','_marker_complete','_committed_markers','_fenced','_reason'):
            self.assertEqual(getattr(ledgers[0],field),getattr(ledgers[1],field),field)

    def test_full_windows_gaps_wrap_and_rate_transitions(self):
        rng=random.Random(13)
        data=_fixture(video_start=candidate.PTS_WRAP-100000,audio_start=candidate.PTS_WRAP-100000,count=1800)
        workers,captures,ledgers=self.workers()
        pos=0;jobs=0
        while pos<len(data):
            size=rng.choice((1,187,188,1024,16384,65536))
            payload=data[pos:pos+size]
            if jobs%17==0:
                rate=rng.choice((None,Fraction(25),Fraction(50),Fraction(30000,1001)))
                for w in workers:w.set_video_frame_rate(rate)
            if jobs%31!=30:
                for module,w in zip((baseline,candidate),workers):
                    w._process_bytes(module._BytesJob(7,0,pos,payload))
                self.assert_worker_state(workers,captures,ledgers)
                for c in captures:c.clear()
            pos+=len(payload);jobs+=1

    def test_same_rate_update_between_parse_and_publication(self):
        # A nominal rate close to the observed 3600 ticks changes the exact
        # frontier while staying within the original one-tick tolerance.
        workers,captures,ledgers=self.workers()
        rate=Fraction(900000,36001)
        for module,w in zip((baseline,candidate),workers):
            lock=w._observer_lock
            class TransitionLock:
                transitioned=False
                def __enter__(self):lock.acquire()
                def __exit__(self,*exc):
                    lock.release()
                    if not self.transitioned:
                        self.transitioned=True
                        w._observer.set_video_frame_rate(rate)
            w._observer_lock=TransitionLock()
            w._process_bytes(module._BytesJob(7,0,0,_fixture()))
        self.assert_worker_state(workers,captures,ledgers)
        self.assertEqual(captures[0][0][1].cadence,1/rate)

    def test_only_publication_snapshot_is_materialized(self):
        workers,_,_=self.workers()
        old,new=workers
        for module,w in zip((baseline,candidate),workers):
            original=w._observer.snapshot
            w._observer.snapshot=Mock(wraps=original)
            w._process_bytes(module._BytesJob(7,0,0,_fixture()))
        self.assertEqual(old._observer.snapshot.call_count,2)
        self.assertEqual(new._observer.snapshot.call_count,1)

    def test_marker_cache_offset_identity_completion_and_eviction(self):
        worker=self.workers()[0][1]
        marker=CommittedPacketMarker(7,'video',256,Fraction(1),None,0,None,False,'incomplete')
        first=worker._rebased_window((marker,),Fraction(0))[0]
        self.assertIs(first,worker._rebased_window((marker,),Fraction(0))[0])
        for offset in (Fraction(1),Fraction(-5,3),Fraction(0)):
            result=worker._rebased_window((marker,),offset)
            self.assertEqual(result,(marker.rebased(offset),))
        complete=replace(marker,complete=True,logical_end=188,completion_reason='complete')
        self.assertEqual(worker._rebased_window((complete,),Fraction(0)),(complete.rebased(Fraction(0)),))
        self.assertEqual(set(worker._rebased_markers),{id(complete)})
        equal_but_distinct=replace(complete)
        old=worker._rebased_markers[id(complete)][2]
        new=worker._rebased_window((equal_but_distinct,),Fraction(0))[0]
        self.assertEqual(new,old);self.assertIsNot(new,old)
        for i in range(1000):
            markers=tuple(replace(complete,logical_start=(i+j)*188) for j in range(20))
            self.assertEqual(worker._rebased_window(markers,Fraction(2)),
                             tuple(m.rebased(Fraction(2)) for m in markers))
            self.assertEqual(len(worker._rebased_markers),20)
        self.assertEqual(worker._rebased_window((),Fraction(0)),())
        self.assertFalse(worker._rebased_markers)


if __name__=='__main__':unittest.main()
