import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

class LineupEventsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m=runpy.run_path(str(Path(__file__).resolve().parents[1]/'xcstream_main.py'))

    def test_m3u_episode_details_and_rearm(self):
        failure=self.m['_record_m3u_refresh_failure'];restore=self.m['_record_m3u_refresh_restored']
        logger=Mock();state=Mock()
        with patch.dict(failure.__globals__,log=logger,_state=state):
            active=failure('detail one',False);active=failure('detail two',active)
            active=restore(active);restore(active);failure('detail three',active)
        self.assertEqual(logger.call_args_list[0].kwargs['display_msg'],'M3U update failed — keeping previous lineup')
        self.assertTrue(logger.call_args_list[1].kwargs['hud_silent'])
        self.assertIn('display_msg',logger.call_args_list[2].kwargs)
        state.append_log.assert_called_once_with('M3U update restored — lineup refreshed','INFO',queue_it=False)

    def run_loop(self,kind):
        engine=self.m['EPGEngine'];g=engine.refresh_cache_loop.__globals__
        cycle=[0];events=[];logs=[];published=[];indexed=[]
        def wait(_):cycle[0]+=1;return cycle[0]>=4
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);m3u=root/'input.m3u';xml=root/'input.xml';out=root/'XCstream.xml'
            for p in (m3u,xml,out):p.touch()
            def resolve(k,refresh_failure=None,*,diagnostics=None):
                if kind=='cached' and k=='xml' and cycle[0] in (1,2):refresh_failure('remote refresh failed')
                return m3u if k=='m3u' else xml
            def publish(*args):
                if kind=='xml' and cycle[0] in (1,2):raise ValueError('bad XML')
                published.append(cycle[0]);return 100
            def load(*args):
                if kind=='m3u' and cycle[0] in (1,2):raise ValueError('bad playlist')
                return {'a':{},'b':{}}
            state=SimpleNamespace(append_log=lambda msg,*a,**kw:events.append((cycle[0],msg)))
            with patch.dict(g,APP=SimpleNamespace(shutdown_event=SimpleNamespace(is_set=lambda:False),wait=wait),
                    CFG=SimpleNamespace(file_settle_secs=0,file_settle_poll=0,file_settle_max_wait=1,epg_poll_interval=1),
                    APP_DATA_DIR=root,UPSTREAM_LINEUP={'a':{}},_state=state,
                    has_guide=lambda c:kind!='m3u',_resolve_provider_input=resolve,
                    _source_file_signature=lambda p:(p.name,cycle[0]),wait_for_file_settle=lambda *a:True,
                    load_m3u=load,generate_and_write_xcstream_m3u=Mock(),
                    log=lambda msg,*a,**kw:logs.append((cycle[0],msg,kw))), \
                    patch.object(engine,'_publish_canonical_snapshot',side_effect=publish), \
                    patch.object(engine,'_refresh_display_index',side_effect=lambda *a:indexed.append(cycle[0]) or 1):
                engine.refresh_cache_loop()
        return events,logs,published,indexed

    def test_old_xml_index_rebuilt_for_m3u_never_restores_failed_xml(self):
        events,logs,published,indexed=self.run_loop('xml')
        self.assertIn(1,indexed);self.assertIn(2,indexed)
        self.assertNotIn(1,published);self.assertNotIn(2,published)
        self.assertEqual(events,[(3,'XMLTV update restored — NOW AIRING refreshed')])
        warnings=[row for row in logs if row[2].get('display_msg','').startswith('XMLTV update failed')]
        self.assertEqual(len(warnings),1)

    def test_remote_cached_xml_cannot_restore(self):
        events,logs,published,indexed=self.run_loop('cached')
        self.assertEqual(events,[(3,'XMLTV update restored — NOW AIRING refreshed')])

    def test_m3u_failures_restore_only_after_refresh(self):
        events,logs,_,_=self.run_loop('m3u')
        self.assertEqual(events,[(3,'M3U update restored — lineup refreshed')])
        warnings=[r for r in logs if r[2].get('display_msg','').startswith('M3U update failed')]
        self.assertEqual(len(warnings),1)
        self.assertTrue(any(r[0]==2 and r[2].get('hud_silent') for r in logs))

    def test_healthy_refreshes_and_same_count_changes_remain_silent(self):
        events,logs,_,_=self.run_loop('healthy')
        self.assertEqual(events,[])
        changes=[r for r in logs if r[2].get('display_msg','').startswith('LINEUP CHANGED')]
        self.assertEqual(changes[0][2]['display_msg'],'LINEUP CHANGED — 2 channels (+1)')
        self.assertFalse(changes[0][2]['hud_silent'])
        self.assertTrue(all(r[2]['hud_silent'] for r in changes[1:]))

if __name__=='__main__':unittest.main()
