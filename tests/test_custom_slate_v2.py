"""Custom-only CPU bounds, failure evidence, provenance and event isolation."""
import ast
from contextlib import ExitStack, redirect_stdout
from dataclasses import asdict, replace
import io
import json
import os
from pathlib import Path
import queue
import runpy
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from xcstream import custom_slate as custom, slate_resources as resources
from xcstream.matched_slate import (MatchedSlateCache, SlateBuildError, SlateFailure,
    SlateProfile, SlateSelection, SyntheticSlateBuilder)
from xcstream.runtime import XCstreamApp
from test_matched_slate import profile

ROOT = Path(__file__).resolve().parents[1]


class ResourceTests(unittest.TestCase):
    def test_normative_counts(self):
        for count, expected in zip((1,2,3,4,5,6,7,8,16,None), (1,1,2,2,2,3,3,4,4,1)):
            self.assertEqual(resources.encoder_budget(count), expected)

    def test_affinity_and_quota_minimum_unknown_fails_conservative(self):
        fake = SimpleNamespace(process_cpu_count=lambda:32, cpu_count=lambda:64,
                               sched_getaffinity=lambda _:set(range(6)))
        with patch.object(resources, 'os', fake), patch.object(resources.sys, 'platform', 'linux'):
            for quota, expected in ((float('inf'),6), (3,3), (1,1), (None,None)):
                with patch.object(resources,'linux_quota_limit',return_value=quota):
                    self.assertEqual(resources.available_processors(),expected)
        with patch.object(resources,'os',SimpleNamespace(cpu_count=lambda:None)):
            self.assertIsNone(resources.available_processors())

    def test_cgroup_v2_ancestor_fractional_and_invalid_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); mount=root/'cgroup'; child=mount/'child'; child.mkdir(parents=True)
            (root/'cgroup-info').mkdir(); proc=root/'cgroup-info'
            (proc/'cgroup').write_text('0::/child\n')
            (proc/'mountinfo').write_text(f'1 2 0:1 / {mount} rw - cgroup2 cgroup rw\n')
            (mount/'cpu.max').write_text('300000 100000')
            (child/'cpu.max').write_text('max 100000')
            self.assertEqual(resources.linux_quota_limit(proc),3)
            (child/'cpu.max').write_text('150000 100000')
            self.assertEqual(resources.linux_quota_limit(proc),1)
            (child/'cpu.max').write_text('broken')
            self.assertIsNone(resources.linux_quota_limit(proc))
            (proc/'cgroup').write_text('0::/../../host\n')
            self.assertIsNone(resources.linux_quota_limit(proc))

    def test_cgroup_v1_cpu_and_unknown_mount(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); mount=root/'cpu'; mount.mkdir()
            (root/'cgroup').write_text('2:cpu,cpuacct:/\n')
            (root/'mountinfo').write_text(f'1 2 0:1 / {mount} rw - cgroup cgroup rw,cpu,cpuacct\n')
            (mount/'cpu.cfs_quota_us').write_text('500000')
            (mount/'cpu.cfs_period_us').write_text('100000')
            self.assertEqual(resources.linux_quota_limit(root),5)
            (root/'mountinfo').write_text('')
            self.assertIsNone(resources.linux_quota_limit(root))

    def test_actual_custom_commands_only_video_threads_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/'private.mov'; src.write_bytes(b'input')
            path,signature=custom.source_signature(src)
            for codec in ('h264','hevc'):
                p=custom.CustomProfile(**asdict(profile(video_codec=codec)),source_path=path,source_version=signature)
                for count,budget in ((1,1),(3,2),(6,3),(16,4),(None,1)):
                    builder=custom.CustomVideoBuilder('ffmpeg','ffprobe',[])
                    with patch.object(custom,'validate_video',return_value=(path,8,signature)), \
                         patch.object(custom,'available_processors',return_value=count), \
                         patch.object(custom.shutil,'which',return_value='/usr/bin/nice'), \
                         patch.object(builder,'_run') as execute, patch.object(builder,'validate'):
                        builder(p,Path(tmp)/'out',threading.Event())
                    cmd=execute.call_args.args[0]
                    self.assertEqual(cmd[:3],['/usr/bin/nice','-n','19'])
                    self.assertEqual(execute.call_args.args[2],120)
                    self.assertTrue(execute.call_args.kwargs['low_priority'])
                    self.assertEqual(cmd[cmd.index('-threads')+1],'1')
                    self.assertLess(cmd.index('-threads'),cmd.index('-i'))
                    self.assertEqual(cmd[cmd.index('-threads:v')+1],str(budget))
                    self.assertGreater(cmd.index('-threads:v'),cmd.index('-i'))
                    self.assertEqual(cmd[cmd.index('-threads:a')+1],'1')
                    self.assertEqual(cmd[cmd.index('-filter_threads')+1],'1')
                    self.assertEqual(cmd[cmd.index('-bf')+1],'0')
                    self.assertEqual(cmd[cmd.index('-r')+1],p.frame_rate)
                    if codec=='hevc':
                        self.assertEqual(cmd[cmd.index('-x265-params')+1],
                            f'pools={budget}:frame-threads=1:repeat-headers=1:scenecut=0:open-gop=0')
                    original=p.base().command('ffmpeg',Path(tmp)/'out',[])
                    for option in ('-pix_fmt','-g','-keyint_min','-c:a','-ar','-ac','-channel_layout','-video_track_timescale'):
                        self.assertEqual(cmd[cmd.index(option)+1],original[original.index(option)+1])
                    self.assertEqual(original[original.index('-threads')+1],'2')

    def test_missing_background_priority_is_one_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'input';source.write_bytes(b'in');path,sig=custom.source_signature(source)
            p=custom.CustomProfile(**asdict(profile()),source_path=path,source_version=sig)
            builder=custom.CustomVideoBuilder('ffmpeg','ffprobe',[])
            with patch.object(custom,'validate_video',return_value=(path,1,sig)), \
                 patch.object(custom.shutil,'which',return_value=None), \
                 patch.object(custom,'available_processors',side_effect=AssertionError('must not use full budget')), \
                 patch.object(builder,'_run') as execute, patch.object(builder,'validate'):
                builder(p,Path(tmp)/'out',threading.Event())
            cmd=execute.call_args.args[0]
            self.assertEqual(cmd[cmd.index('-threads:v')+1],'1')
            self.assertFalse(execute.call_args.kwargs['low_priority'])

    def test_windows_background_flag_preserves_process_group(self):
        from xcstream import matched_slate
        builder=SyntheticSlateBuilder('f','p',[])
        proc=Mock(returncode=0);proc.communicate.return_value=(b'',b'')
        with patch.object(matched_slate,'os',SimpleNamespace(name='nt')), \
             patch.object(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0x4000,create=True), \
             patch.object(matched_slate.ManagedProcess,'spawn_group_kwargs',side_effect=lambda:{'creationflags':0x200}), \
             patch.object(matched_slate.ManagedProcess,'terminate_tree',return_value=SimpleNamespace(exited=True)), \
             patch.object(subprocess,'Popen',return_value=proc) as spawn:
            builder._run(['owned'],threading.Event(),120,low_priority=True)
            self.assertEqual(spawn.call_args.kwargs['creationflags'],0x4200)
            builder._run(['owned'],threading.Event(),120)
            self.assertEqual(spawn.call_args.kwargs['creationflags'],0x200)


class FailureTests(unittest.TestCase):
    def test_worker_start_failure_has_one_structured_record_and_original_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports=[];cache=MatchedSlateCache(tmp,XCstreamApp(),Mock(),failure=reports.append)
            try:
                with patch('threading.Thread.start',side_effect=RuntimeError('private detail')):
                    with self.assertRaises(RuntimeError):cache.request(profile(),context='T1: Owned')
                self.assertEqual(len(reports),1)
                self.assertEqual((reports[0].kind,reports[0].stage,reports[0].cause),
                    ('ORIGINAL_MATCHED','worker lifecycle','cause unavailable'))
                self.assertFalse(cache._claims);self.assertFalse(cache._pending)
                self.assertIsNone(cache._worker)
                source=(ROOT/'xcstream_main.py').read_text()
                self.assertNotIn('Matched Slate unavailable; fixed Slate remains ready',source)
            finally:cache.shutdown()

    def test_failure_matrix_stage_and_safe_cause_once_per_attempt(self):
        for failure,stage,cause in (
            (SlateBuildError('timed out (120s)'), 'media generation','timed out (120s)'),
            (SlateBuildError('media tool exited with code 1'),'media generation','media tool exited with code 1'),
            (SlateBuildError('codec/profile mismatch','media probe/decode validation'),'media probe/decode validation','codec/profile mismatch'),
            (SlateBuildError('source changed','source validation'),'source validation','source changed'),
            (SlateBuildError('asset exceeds 32 MiB','size/budget'),'size/budget','asset exceeds 32 MiB'),
            (RuntimeError('secret /private/source?token=private'),'media generation','cause unavailable'),
        ):
            with self.subTest(cause=cause),tempfile.TemporaryDirectory() as tmp:
                reports=[]
                def build(p,out,stop):out.write_bytes(b'partial');raise failure
                cache=MatchedSlateCache(tmp,XCstreamApp(),build,failure=reports.append)
                try:
                    cache.request(profile(),context='T2: Channel');end=time.monotonic()+3
                    while not reports and time.monotonic()<end:time.sleep(.005)
                    self.assertEqual(len(reports),1)
                    self.assertEqual((reports[0].kind,reports[0].stage,reports[0].cause),('ORIGINAL_MATCHED',stage,cause))
                    self.assertIsNone(cache.lookup(profile()))
                    self.assertFalse(list(cache.root.glob('*.mp4')))
                    self.assertNotIn('secret',repr(reports));self.assertNotIn('/private',repr(reports))
                finally:cache.shutdown()

    def test_storage_publication_failure_cleans_partial_and_warns_outside_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports=[]
            def build(p,out,stop):out.write_bytes(b'valid')
            def report(record):
                self.assertTrue(cache._lock.acquire(False));cache._lock.release();reports.append(record)
            cache=MatchedSlateCache(tmp,XCstreamApp(),build,failure=report)
            try:
                with patch('xcstream.matched_slate.os.replace',side_effect=OSError('private full disk')):
                    cache.request(profile());end=time.monotonic()+3
                    while not reports and time.monotonic()<end:time.sleep(.005)
                self.assertEqual(len(reports),1)
                self.assertEqual((reports[0].stage,reports[0].cause),('cache publication/storage','storage/publication failed'))
                self.assertFalse(list(cache.root.glob('*.mp4')));self.assertFalse(list(cache.root.glob('*.partial.*')))
            finally:cache.shutdown()

    def test_routine_cancellation_suppresses_warn_and_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports=[];entered=threading.Event()
            def build(p,out,stop):
                out.write_bytes(b'partial');entered.set();stop.wait(3)
                raise SlateBuildError('cancelled',cancelled=True)
            cache=MatchedSlateCache(tmp,XCstreamApp(),build,failure=reports.append)
            cache.request(profile());self.assertTrue(entered.wait(1));self.assertTrue(cache.shutdown())
            self.assertEqual(reports,[]);self.assertFalse(list(cache.root.glob('*.mp4')))

    def test_timeout_exit_cancel_are_observed_and_process_is_reaped(self):
        builder=SyntheticSlateBuilder('f','p',[])
        for mode in ('timeout','exit','cancel'):
            stop=threading.Event(); proc=Mock(returncode=7)
            if mode=='cancel':
                def communicate(**kwargs): stop.set();raise subprocess.TimeoutExpired('owned',.2)
                proc.communicate.side_effect=communicate
            else: proc.communicate.return_value=(b'',b'')
            with patch('xcstream.matched_slate.subprocess.Popen',return_value=proc), \
                 patch('xcstream.matched_slate.ManagedProcess.terminate_tree',return_value=SimpleNamespace(exited=True)) as reap:
                with self.assertRaises(SlateBuildError) as caught:
                    builder._run(['owned'],stop,0 if mode=='timeout' else 120)
            self.assertEqual(caught.exception.cause,{'timeout':'timed out (0s)','exit':'media tool exited with code 7','cancel':'cancelled'}[mode])
            self.assertEqual(caught.exception.cancelled,mode=='cancel');reap.assert_called_once_with(proc,1.0)

    def test_native_owned_cancel_reaps_real_child(self):
        builder=SyntheticSlateBuilder('f','p',[]);stop=threading.Event(); processes=[]
        real=subprocess.Popen
        def spawn(*args,**kwargs):
            child=real(*args,**kwargs);processes.append(child);stop.set();return child
        with patch('xcstream.matched_slate.subprocess.Popen',side_effect=spawn):
            with self.assertRaises(SlateBuildError) as caught:
                builder._run([sys.executable,'-c','import time; time.sleep(30)'],stop,120)
        self.assertTrue(caught.exception.cancelled)
        self.assertTrue(all(p.poll() is not None for p in processes))

    def test_probe_mismatch_decode_and_invalid_json_keep_observed_stage(self):
        builder=SyntheticSlateBuilder('f','p',[])
        for outputs,cause in (([b'broken'],'invalid media probe output'),
                ([b'{"streams":[]}'],'codec/profile mismatch')):
            with patch.object(builder,'_run',side_effect=outputs):
                with self.assertRaises(SlateBuildError) as caught:builder.validate(profile(),Path('out'),threading.Event())
            self.assertEqual(caught.exception.cause,cause)
            self.assertEqual(caught.exception.stage,'media probe/decode validation')
        with patch.object(builder,'_run',side_effect=[b'{}',SlateBuildError('media tool exited with code 2')]), \
             patch.object(SlateProfile,'validate_probe'):
            with self.assertRaises(SlateBuildError) as caught:builder.validate(profile(),Path('out'),threading.Event())
        self.assertEqual(caught.exception.cause,'media tool exited with code 2')
        self.assertEqual(caught.exception.stage,'media probe/decode validation')

    def test_original_custom_failure_context_single_warning_fallback_and_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'private.mov';source.write_bytes(b'in');reported=[];order=[]
            def builder(p,out,stop):
                order.append(type(p))
                if isinstance(p,custom.CustomProfile):raise SlateBuildError('timed out (120s)')
                out.write_bytes(b'qualified')
            cache=custom.CustomSlateCache(tmp,XCstreamApp(),builder,custom_video=str(source),failure=reported.append)
            try:
                cache.request(profile(),context='T3: Sports')
                deadline=time.monotonic()+3
                while not reported and time.monotonic()<deadline:time.sleep(.005)
                self.assertEqual(order,[SlateProfile,custom.CustomProfile])
                self.assertEqual(len(reported),1)
                failure=reported[0]
                self.assertEqual((failure.kind,failure.context,failure.stage,failure.cause),
                    ('CUSTOM_MATCHED','T3: Sports','media generation','timed out (120s)'))
                selected=cache.select(profile())
                self.assertEqual(selected.kind,'ORIGINAL_MATCHED');self.assertEqual(cache.lookup(profile()),selected.path)
                self.assertFalse(list(cache.root.glob('*.partial.*')))
                self.assertNotIn(str(source),repr(failure))
            finally: self.assertTrue(cache.shutdown())

    def test_source_duration_boundaries_missing_and_unknown_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'in';source.write_bytes(b'in')
            for duration,decoded,valid in ((.2,.2,True),(10,10,True),(10.01,10.01,False),(19,19,False),
                    ('N/A',10,True),('N/A',10.000001,False),('N/A',10.01,False),('NaN',1,False),(None,0,False)):
                payload=json.dumps({'streams':[{'codec_type':'video','duration':duration}]}).encode()
                with patch.object(SyntheticSlateBuilder,'_run',side_effect=[payload,f'out_time_us={int(decoded*1e6)}'.encode()]) as run:
                    if valid:
                        self.assertLessEqual(custom.validate_video(source,('f','p'))[1],10)
                    else:
                        with self.assertRaises(ValueError):custom.validate_video(source,('f','p'))
                    if isinstance(duration,(int,float)) and duration>10:self.assertEqual(run.call_count,1)

    def test_old_overlong_cached_source_cannot_reenter_or_encode(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'in';source.write_bytes(b'in');path,sig=custom.source_signature(source)
            p=custom.CustomProfile(**asdict(profile()),source_path=path,source_version=sig)
            builder=custom.CustomVideoBuilder('f','p',[])
            payload=b'{"streams":[{"codec_type":"video","duration":"19"}]}'
            for action in (builder.validate,builder):
                with patch.object(SyntheticSlateBuilder,'_run',return_value=payload) as run:
                    with self.assertRaises(SlateBuildError) as caught:action(p,Path(tmp)/'old',threading.Event())
                self.assertEqual(caught.exception.stage,'source validation')
                self.assertEqual(caught.exception.cause,'source video exceeds 10 seconds')
                self.assertEqual(run.call_count,1);self.assertIn('-show_streams',run.call_args.args[0])

    def test_missing_source_diagnostic_once_original_still_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports=[]
            def build(p,out,stop):out.write_bytes(b'valid')
            cache=custom.CustomSlateCache(tmp,XCstreamApp(),build,custom_video=tmp+'/missing',failure=reports.append)
            try:
                for _ in range(10):cache.request(profile(),context='T4: Owned')
                end=time.monotonic()+3
                while cache.lookup(profile()) is None and time.monotonic()<end:time.sleep(.005)
                self.assertIsNotNone(cache.lookup(profile()))
                self.assertEqual(len(reports),1)
                self.assertEqual((reports[0].kind,reports[0].stage,reports[0].cause),
                    ('CUSTOM_MATCHED','source validation','source unavailable'))
            finally:cache.shutdown()

    def test_corrupt_restart_revalidation_reported_once_regeneration_remains_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            class Builder:
                def __call__(self,p,out,stop):out.write_bytes(b'valid')
                def validate(self,p,out,stop):
                    if out.read_bytes()!=b'valid':raise SlateBuildError('codec/profile mismatch','media probe/decode validation')
            p=profile();builder=Builder();cache=MatchedSlateCache(tmp,XCstreamApp(),builder)
            cache.request(p);end=time.monotonic()+3
            while cache.lookup(p) is None and time.monotonic()<end:time.sleep(.005)
            asset=cache.lookup(p);self.assertIsNotNone(asset);self.assertTrue(cache.shutdown())
            asset.write_bytes(b'corrupt')
            reports=[];cache=MatchedSlateCache(tmp,XCstreamApp(),builder,failure=reports.append)
            try:
                self.assertIsNone(cache.lookup(p));cache.request(p,context='T1: Current programme')
                end=time.monotonic()+3
                while not reports and time.monotonic()<end:time.sleep(.005)
                self.assertEqual(len(reports),1)
                self.assertEqual((reports[0].kind,reports[0].stage,reports[0].cause),
                    ('ORIGINAL_MATCHED','cache revalidation','codec/profile mismatch'))
                self.assertEqual(cache.lookup(p),asset);self.assertEqual(asset.read_bytes(),b'valid')
            finally:self.assertTrue(cache.shutdown())

    def test_source_mutation_after_encode_rejects_before_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/'in';src.write_bytes(b'in');path,sig=custom.source_signature(src)
            p=custom.CustomProfile(**asdict(profile()),source_path=path,source_version=sig)
            builder=custom.CustomVideoBuilder('f','p',[])
            with patch.object(custom,'validate_video',return_value=(path,1,sig)), \
                 patch.object(builder,'_run',side_effect=lambda *a,**k:src.write_bytes(b'changed')), \
                 patch.object(builder,'validate') as validate:
                with self.assertRaises(SlateBuildError) as caught:builder(p,Path(tmp)/'out',threading.Event())
                self.assertEqual((caught.exception.stage,caught.exception.cause),('source validation','source changed'))
                validate.assert_not_called()


class OperatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m=runpy.run_path(str(ROOT/'xcstream_main.py'))
        cls.g=cls.m['Engine'].start_stream.__globals__

    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.root=Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.state=self.m['EmulatorState'](self.root,1);self.app=XCstreamApp();self.disk=queue.Queue()
        self.cfg=self.m['Config'](available_tuners=1,validator_enabled=False)
        self.stack.enter_context(patch.dict(self.g,CFG=self.cfg,_state=self.state,APP=self.app,
            BUFFER_DIR=self.root,LOG_QUEUE=self.disk,CURRENT_EPG={},_XMLTV_EPG={},_current_program_cache={},UPSTREAM_LINEUP={}))
        self.t=self.state.tuners['T1'];self.t.status='OUTAGE';self.t.backend_mode='SLATE'
        self.t.session_gen=4;self.t.writer_gen=9;self.t.channel_name='Owned';self.t.secured=True
        self.t.lifecycle=self.m['StreamState'].RUNNING

    def test_activation_all_kinds_only_current_owner_and_secured(self):
        for kind,label in (('CUSTOM_MATCHED','Custom Match Slate'),('ORIGINAL_MATCHED','Default Match Slate'),('FIXED_DEFAULT','Default Slate')):
            self.t.slate_provenance=(4,9,kind,'')
            self.m['_log_slate_activation']('T1',self.t,4,9)
            self.assertEqual(self.disk.get_nowait()[1],f'T1: Owned  SLATE ACTIVE → {label}')
        self.assertEqual(self.state.log_history,[])
        for changes in ({'writer_gen':10},{'session_gen':5},{'secured':False},{'backend_mode':'UPSTREAM'},
                        {'cleanup_scheduled':True},{'status':'DEAD'},{'slate_provenance':None}):
            with patch.multiple(self.t,**changes):self.m['_log_slate_activation']('T1',self.t,4,9)
            self.assertTrue(self.disk.empty())

    def test_spawn_command_provenance_and_failed_or_stale_spawn_never_activates(self):
        engine=self.m['Engine'];p=profile();self.t.matched_slate_profile=p
        self.t.settings=self.m['SessionSettings'].from_config(self.cfg,'ts')
        paths={kind:self.root/(kind+'.mp4') for kind in ('CUSTOM_MATCHED','ORIGINAL_MATCHED','FIXED_DEFAULT')}
        for path in paths.values():path.write_bytes(b'fixture')
        proc=SimpleNamespace(stdout=None,stderr=None,poll=lambda:None)
        with patch.object(engine,'_mux_output_args',return_value=['-f','mpegts','pipe:1']), \
             patch.object(engine,'_segment_alignment_args',return_value=[]), \
             patch.object(engine,'_publish_setup_failure'), patch('threading.Thread'):
            for kind in paths:
                self.t.status='OUTAGE';self.t.secured=False;self.t.ffmpeg_proc=None
                bypass = ('Custom Match Slate unavailable: no valid Custom Match Slate asset for this profile'
                          if kind=='ORIGINAL_MATCHED' else '')
                selected=None if kind=='FIXED_DEFAULT' else SlateSelection(paths[kind],kind,bypass)
                with patch.dict(self.g,MATCHED_SLATE_CACHE=SimpleNamespace(select=lambda p:selected),
                        SLATE_ASSET_PATH=paths['FIXED_DEFAULT']), \
                     patch.dict(self.g,_spawn_ffmpeg_process=Mock(return_value=proc)):
                    self.assertTrue(engine._spawn_backend_owned('T1',mode='SLATE',
                        expected_session_gen=self.t.session_gen,expected_writer_gen=self.t.writer_gen))
                    command=self.g['_spawn_ffmpeg_process'].call_args.args[0]
                    self.assertEqual(command[command.index('-i')+1],str(paths[kind]))
                    reason = ('no compatible matched asset available: no valid matched asset for this profile'
                              if kind == 'FIXED_DEFAULT' else bypass)
                    self.assertEqual(self.t.slate_provenance,(self.t.session_gen,self.t.writer_gen,kind,reason))
                    self.m['_log_slate_activation']('T1',self.t,self.t.session_gen,self.t.writer_gen)
                    self.assertFalse(any('SLATE ACTIVE' in x[1] for x in list(self.disk.queue)))
                    self.t.secured=True
                    self.m['_log_slate_activation']('T1',self.t,self.t.session_gen,self.t.writer_gen)
                    self.assertEqual(sum('SLATE ACTIVE' in x[1] for x in list(self.disk.queue)),1)
                    active = next(x[1] for x in list(self.disk.queue) if 'SLATE ACTIVE' in x[1])
                    label = self.g['SLATE_KINDS'][kind] + (f' — {reason}' if reason else '')
                    self.assertIn('SLATE ACTIVE → '+label, active)
                    while not self.disk.empty():self.disk.get()
            self.t.ffmpeg_proc=None
            with patch.dict(self.g,MATCHED_SLATE_CACHE=None,SLATE_ASSET_PATH=paths['FIXED_DEFAULT'],
                            _spawn_ffmpeg_process=Mock(side_effect=OSError('test failure'))):
                self.assertFalse(engine._spawn_backend_owned('T1',mode='SLATE',
                    expected_session_gen=self.t.session_gen,expected_writer_gen=self.t.writer_gen))
                self.assertIsNone(self.t.slate_provenance)
                self.t.secured=True
                self.m['_log_slate_activation']('T1',self.t,self.t.session_gen,self.t.writer_gen)
                self.assertFalse(any('SLATE ACTIVE' in x[1] for x in list(self.disk.queue)))
            selected=SlateSelection(paths['CUSTOM_MATCHED'],'CUSTOM_MATCHED')
            def disappear(p): paths['CUSTOM_MATCHED'].unlink();return selected
            with patch.dict(self.g,MATCHED_SLATE_CACHE=SimpleNamespace(select=disappear)):
                with self.assertRaisesRegex(RuntimeError,'validated outage Slate is unavailable'):
                    engine._spawn_backend_owned('T1',mode='SLATE',expected_session_gen=self.t.session_gen,
                                                expected_writer_gen=self.t.writer_gen)
                self.assertIsNone(self.t.slate_provenance)
            def replaced(p):self.t.session_gen+=1;return None
            with patch.dict(self.g,MATCHED_SLATE_CACHE=SimpleNamespace(select=replaced),SLATE_ASSET_PATH=paths['FIXED_DEFAULT'],
                            _spawn_ffmpeg_process=Mock()) as ignored:
                self.assertFalse(engine._spawn_backend_owned('T1',mode='SLATE',expected_session_gen=self.t.session_gen,
                                                            expected_writer_gen=self.t.writer_gen))
                self.g['_spawn_ffmpeg_process'].assert_not_called()
                self.assertIsNone(self.t.slate_provenance)

    def test_failure_reports_use_observed_cause_not_fallback_readiness_and_keep_private_data_out(self):
        def build(p,out,stop):out.write_bytes(b'valid')
        cache=MatchedSlateCache(self.root, self.app, build);self.addCleanup(cache.shutdown)
        fixed=self.root/'fixed.mp4';fixed.write_bytes(b'validated fixed')
        record=SlateFailure('CUSTOM_MATCHED',profile(),'T1: Owned','media generation','timed out (120s)')
        with patch.dict(self.g,MATCHED_SLATE_CACHE=cache,_FIXED_SLATE_SIGNATURES={}):
            self.m['_report_slate_failure'](record)
            expected = f'T1: Owned  Custom Match Slate FAILED → {profile().description} — media generation: timed out (120s)'
            self.assertEqual(expected,self.disk.get()[1])
            self.g['_FIXED_SLATE_SIGNATURES']['h264']=(fixed,cache._signature(fixed))
            self.m['_report_slate_failure'](record)
            self.assertEqual(expected,self.disk.get()[1])
            cache.request(profile());end=time.monotonic()+3
            while cache.lookup(profile()) is None and time.monotonic()<end:time.sleep(.005)
            self.m['_report_slate_failure'](record);line=self.disk.get()[1]
            self.assertEqual(expected,line);self.assertNotIn('ACTIVE',line)
            self.assertNotIn(str(self.root),line);self.assertEqual(self.state.log_history,[])
            cache.lookup(profile()).unlink();fixed.write_bytes(b'changed')
            self.m['_report_slate_failure'](record)
            self.assertEqual(expected,self.disk.get()[1])

    def test_terminal_and_web_outcomes_only_disk_retains_attempts(self):
        # RECOVERED is only a separate event for established sessions.
        self.t.ever_secured_upstream = True
        tree=ast.parse((ROOT/'xcstream_main.py').read_text())
        calls=[n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='log']
        probes=[]
        for marker in ('Spawning Slate →','UPSTREAM OUTAGE — Spawning Slate','STALL PANIC','Fatal media error (stderr)'):
            probes.append(next(n for n in calls if marker in ast.unparse(n.args[0])))
        env=dict(self.g,t=self.t,tuner_id='T1',mode='SLATE',stall_age=50,selected_profile=profile(),
                 owned=SimpleNamespace(tuner_id='T1'))
        for i in range(7):
            for call in probes:eval(compile(ast.Expression(call),'<actual disk routing>','eval'),env)
            self.t.slate_provenance=(4,9,'CUSTOM_MATCHED','')
            self.m['_log_slate_activation']('T1',self.t,4,9)
        self.assertEqual(self.disk.qsize(),35)
        self.assertEqual(len(self.state.log_history),1)
        self.assertIn('OUTAGE — SLATE ACTIVATED', self.state.log_history[0]['display_msg'])
        self.assertEqual(len(self.m['_build_status_dict']()['recent_events']),1)
        self.t.recovery_pending=True;self.t.recovery_fault_at=time.monotonic()-3
        self.assertFalse(self.m['_record_recovery'](self.t,'not live',expected_session_gen=4,expected_writer_gen=9))
        self.assertEqual(self.state.total_recoveries,0)
        self.t.backend_mode='UPSTREAM';self.t.status='STREAMING'
        self.assertTrue(self.m['_record_recovery'](self.t,'committed gate',expected_session_gen=4,expected_writer_gen=9))
        self.assertFalse(self.m['_record_recovery'](self.t,'duplicate',expected_session_gen=4,expected_writer_gen=9))
        self.t.status='STALLED';self.t.stall_since=time.monotonic()-2;self.t.stall_writer_gen=9
        self.assertTrue(self.m['_record_absorbed_stall'](self.t,'natural output'))
        self.m['log']('Client disconnected','INFO');self.m['log']('Actionable error','FAIL')
        events=self.m['_build_status_dict']()['recent_events']
        self.assertEqual(len(events),5)
        self.assertEqual(self.state.total_recoveries,1);self.assertEqual(self.state.total_absorbed,1)
        out=io.StringIO()
        with redirect_stdout(out),patch('sys.stdout.isatty',return_value=True), \
             patch.object(self.app,'wait',return_value=True),patch('shutil.get_terminal_size',return_value=os.terminal_size((180,50))):
            self.m['terminal_hud_loop']()
        hud=out.getvalue().split('RECENT EVENTS',1)[1]
        for marker in ('Spawning Slate','SLATE ACTIVE','Initiating restart'):
            self.assertNotIn(marker,hud);self.assertNotIn(marker,str(events))
        self.assertEqual(hud.count('RECOVERED'),1);self.assertEqual(hud.count('ABSORBED'),1)
        self.assertIn('Actionable error',hud)
        # A distinct later outage is a distinct real recovery; stale/disconnected
        # owners never manufacture one. No presentation-based counter exists.
        self.t.status='DEAD';self.t.recovery_pending=True
        self.assertFalse(self.m['_record_recovery'](self.t,'disconnect',expected_session_gen=4,expected_writer_gen=9))
        self.assertEqual(self.state.total_recoveries,1)
        self.t.status='STREAMING';self.t.writer_gen=10;self.t.recovery_fault_at=time.monotonic()-4
        self.assertFalse(self.m['_record_recovery'](self.t,'retired',expected_session_gen=4,expected_writer_gen=9))
        self.assertTrue(self.m['_record_recovery'](self.t,'later committed gate',expected_session_gen=4,expected_writer_gen=10))
        self.assertEqual(self.state.total_recoveries,2)
        self.assertEqual(sum('RECOVERED' in event['msg'] for event in self.m['_build_status_dict']()['recent_events']),2)


if __name__=='__main__':unittest.main()
