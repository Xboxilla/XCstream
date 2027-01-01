"""Production prompt_toolkit Setup; disposable configs, no runtime startup.

Pipe-input tests drive actual key bindings, not the removed scrolling prompts.
The source parser and Config are the current entrypoint's real implementations.
"""
import asyncio
from contextlib import asynccontextmanager, redirect_stdout
from dataclasses import asdict, replace
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.data_structures import Size

from xcstream.setup import SetupSession, SECTIONS, validate_setup_values
from xcstream.setup_tui import SetupApplication, Editor
from xcstream.source_setup import source_key, guide_label

ROOT=Path(__file__).resolve().parents[1]
MODULE=runpy.run_path(str(ROOT/'xcstream_main.py'))
Config=MODULE['Config']


class SizedOutput(DummyOutput):
    columns=80
    rows=36
    def get_size(self): return Size(rows=self.rows,columns=self.columns)


class Fixture:
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve(); self.path=self.root/'config.json'
        self.m3u=self.root/'B - playlist.m3u'
        self.m3u.write_text('#EXTM3U\n#EXTINF:-1 tvg-id="c" group-title="Sports",Channel\nhttp://example.invalid/live\n')
        self.xml=self.root/'guide.xml'
        self.xml.write_text('<tv><channel id="c"><display-name>Fixture</display-name></channel>'
                           '<programme channel="c" start="20260101000000 +0000" stop="20300101000000 +0000">'
                           '<title>Programme</title></programme></tv>')
        self.cfg=Config(m3u_path=str(self.m3u),buffer_dir=str(self.root),log_file=str(self.root/'test.log'))
        self.validate=Mock(side_effect=lambda c: MODULE['_validate_service_config'](c,check_input_files=False))
        self.tools=Mock(return_value=('/fixture/ffmpeg','/fixture/ffprobe'))
        self.source=Mock(side_effect=MODULE['_verify_setup_source'])
        self.guide=Mock(side_effect=MODULE['_verify_setup_guide'])
        self.tool=Mock(side_effect=lambda path,name:path)
        self.pair=Mock(side_effect=lambda f,p:(f,p))
        self.patcher=patch.dict(MODULE['_validate_service_config'].__globals__,_qualify_setup_media_tools=self.tools)
        self.patcher.start(); self.addCleanup(self.patcher.stop)
        self.session=SetupSession(self.cfg,self.path,self.validate,qualify_tools=self.tools,
            qualify_tool=self.tool,qualify_pair=self.pair,verify_source=self.source,verify_guide=self.guide)


class OperationTests(Fixture,unittest.TestCase):
    def test_actual_defaults_and_all_visible_setting_bounds(self):
        fields=[f for section in ('Tuners','Network','Buffering','Logging') for f in SECTIONS[section][1]]
        for field in fields:
            if isinstance(getattr(self.cfg,field.key),bool): continue
            with self.subTest(field=field.key), patch('xcstream.setup.writable_location'):
                trial=self.session.field_edit(field,'-')
                self.assertEqual(getattr(trial,field.key),getattr(Config(),field.key))
                self.assertEqual(getattr(self.session.candidate,field.key),getattr(self.cfg,field.key))
                if field.minimum is not None:
                    with self.assertRaises(ValueError): self.session.field_edit(field,str((field.minimum-1)/field.scale))
                if field.maximum is not None:
                    with self.assertRaises(ValueError): self.session.field_edit(field,str((field.maximum+1)/field.scale))

    def test_source_file_url_and_no_guide_reset_shortcut(self):
        file=self.session.source_location(self.cfg,live=True,kind='File',raw=str(self.m3u))
        self.assertEqual(file.m3u_path,str(self.m3u)); self.assertEqual(file.live_source,'m3u')
        url=self.session.source_location(file,live=True,kind='URL',raw='https://fixture.invalid/list?token=private')
        self.assertEqual(url.live_source,'m3u')
        with self.assertRaises(ValueError): self.session.source_location(url,live=True,kind='File',raw='')
        guide=self.session.source_location(file,live=False,kind='File',raw=str(self.xml))
        with self.assertRaises(ValueError):
            self.session.source_location(guide,live=False,kind='File',raw='-')
        self.assertEqual(guide.xmltv_path,str(self.xml))
        self.assertEqual(guide.m3u_path,self.cfg.m3u_path)

    def test_literal_credentials_and_invalid_values(self):
        trial=replace(self.cfg,xtream_server='https://fixture.invalid',xtream_username='B',xtream_password='-')
        for value in ('B','b','-',r'p\a-ss word',r'\B'):
            result=self.session.credential(trial,'xtream_password',value)
            self.assertEqual(result.xtream_password,value)
        self.assertEqual(self.session.credential(trial,'xtream_password','').xtream_password,'-')
        for key,value in (('xtream_server','ftp://bad'),('xtream_server','https://fixture.invalid?token=secret'),
                          ('xtream_username','x'*257),('xtream_password','x\x1b')):
            with self.assertRaises(ValueError): self.session.credential(trial,key,value)

    def test_real_atomic_save_preserves_unknowns_and_internals(self):
        self.cfg.validator_probe_timeout=7.5
        self.cfg.check_interval=3.5
        self.cfg.write_to(self.path)
        data=json.loads(self.path.read_text()); data['future_option']='retained'
        self.path.write_text(json.dumps(data))
        self.session.candidate=replace(self.cfg,available_tuners=8)
        self.session.validate_save(self.session.candidate)
        self.session.commit(self.session.candidate)
        result=Config.load(str(self.path),environment=False,strict=True)
        self.assertEqual((result.available_tuners,result.validator_probe_timeout,result.check_interval),(8,7.5,3.5))
        self.assertEqual(json.loads(self.path.read_text())['future_option'],'retained')
        self.assertTrue(result.tuner_limit)

    def test_invalid_configuration_not_saved(self):
        for changes in ({'proxy_port':5005},{'available_tuners':0},{'standard_m3u_enabled':False},
                        {'tuner_limit':False}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.session.validate_save(replace(self.cfg,**changes))
        self.assertFalse(self.path.exists())

    def test_summaries_use_only_relevant_real_fields(self):
        self.session.candidate=Config()
        self.assertEqual(self.session.summaries()['Advanced'],'Default')
        self.session.candidate.available_tuners=8
        self.session.candidate.server_host='127.0.0.1'
        self.assertEqual(self.session.summaries()['Advanced'],'Default')
        self.assertEqual(self.session.summaries()['Network'],'Custom')
        for key,value in (('log_max_bytes',1<<20),('custom_slate_video','x.mp4'),('max_buffer_bytes',16<<20),('ffmpeg_path','/f')):
            self.session.candidate=replace(Config(),**{key:value})
            self.assertEqual(self.session.summaries()['Advanced'],'Custom')

    def test_endpoint_mapping_direct_xmltv_ipv6_and_independence(self):
        urls=MODULE['_media_server_urls'](replace(self.cfg,standard_m3u_enabled=False,direct_enabled=True,
            epg_source='xmltv',xmltv_path=str(self.xml),m3u_host='2001:db8::1',proxy_port=6004,dashboard_port=6005))
        self.assertEqual(dict(urls),{'EPG':'http://[2001:db8::1]:6005/epg.xml',
            'Direct':'http://[2001:db8::1]:6004/direct','Dashboard':'http://[2001:db8::1]:6005/dashboard'})
        urls=MODULE['_media_server_urls'](replace(self.cfg,standard_m3u_enabled=False,hdhomerun_enabled=True,m3u_host='localhost'))
        self.assertNotIn('M3U',dict(urls)); self.assertIn('HDHomeRun',dict(urls))

    def test_noninteractive_no_fullscreen(self):
        from xcstream.setup import terminal_setup
        with patch('sys.stdin.isatty',return_value=False), self.assertRaisesRegex(ValueError,'interactive terminal'):
            terminal_setup(self.cfg,self.path,self.validate)

    def test_every_visible_numeric_field_changes_roundtrips_without_rounding(self):
        for section in ('Tuners','Network','Buffering','Logging'):
            for field in SECTIONS[section][1]:
                old=getattr(self.cfg,field.key)
                if isinstance(old,bool) or not isinstance(old,(int,float)): continue
                value=(field.minimum if field.minimum is not None else old)
                trial=self.session.field_edit(field,str(value/field.scale))
                self.assertEqual(getattr(trial,field.key),value)
                self.assertEqual(getattr(self.session.field_edit(field,'',trial),field.key),value)

    def test_existing_explicit_guide_state_not_inferred_from_dormant_path(self):
        for mode,expected in (('none','None'),('xmltv','File'),('xtream','Xtream Codes')):
            trial=replace(self.cfg,epg_source=mode,xmltv_path=str(self.xml),xtream_epg_enabled=True)
            self.assertEqual(guide_label(trial),expected)

class KeyboardTests(Fixture,unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def running(self,*,initial=False):
        with create_pipe_input() as pipe:
            self.pipe=pipe; self.out=SizedOutput()
            self.ui=SetupApplication(self.session,first_run=initial,terminal_input=pipe,terminal_output=self.out,
                endpoint_urls=lambda c: MODULE['_media_server_urls'](replace(c,m3u_host='127.0.0.1')))
            task=asyncio.create_task(self.ui.app.run_async())
            await self.until(lambda:self.ui.app.is_running)
            try: yield self.ui
            finally:
                if not task.done() and not self.ui.app.future.done(): self.ui.app.exit(result=None)
                await asyncio.wait_for(task,3)
                self.ui.worker.shutdown(wait=True,cancel_futures=True)

    async def until(self,predicate):
        for _ in range(400):
            if predicate(): return
            await asyncio.sleep(.01)
        self.fail('UI did not reach expected state: '+self.ui.screen.name+' / '+self.ui.message)

    async def key(self,keys):
        self.pipe.send_text(keys)
        await asyncio.sleep(.04 if keys!='\x1b' else .20)
        await self.until(lambda:not self.ui.busy and (self.ui.task is None or self.ui.task.done()))

    def text(self): return ''.join(t for _,t in self.ui.body())

    async def test_arrows_numbers_enter_and_no_side_effect_browsing(self):
        async with self.running():
            self.assertNotIn('Tuner Limit',self.text())
            self.assertEqual([x[0] for x in self.ui.entries()],list(('Integration','Guide','Tuners','Network','Advanced')))
            await self.key('\x1b[B'); await self.key('\r')
            self.assertEqual(self.ui.screen.name,'Guide')
            await self.key('\x1b'); await self.key('3'); await self.key('\r')
            self.assertEqual(self.ui.editor.label,'Tuner Count')
            await self.key('\x1b'); await self.key('\x1b')
            for key in ('1','2','3','4','5'):
                await self.key(key); await self.key('\x1b')
            self.source.assert_not_called(); self.tools.assert_not_called()
            self.assertEqual(asdict(self.cfg),asdict(self.ui.cfg))

    async def test_initial_direct_xmltv_complete_save_launch(self):
        async with self.running(initial=True):
            await self.key('1'); await self.key('2'); await self.key(' ')
            self.assertEqual(self.ui.screen.name,'Guide')
            await self.key('1'); await self.key(str(self.xml)+'\r')
            for stage in ('Tuners','Network','Advanced','Configuration Summary'):
                await self.key(' '); self.assertEqual(self.ui.screen.name,stage)
            self.assertNotIn('Source',self.text()); self.assertNotIn('Tuner Limit',self.text())
            await self.key('\r'); self.assertTrue(self.ui.saved)
            self.assertEqual(self.ui.footer_parts(),['Enter Launch XCstream'])
            self.assertEqual(set(dict(self.ui.urls)),{'EPG','Direct','Dashboard'})
            self.source.assert_not_called(); self.assertTrue(self.path.exists())
            await self.key('\r'); self.assertTrue(self.ui._launch_requested)

    async def test_all_seven_interface_combinations_and_all_off_guard(self):
        async with self.running(initial=True):
            for mask in range(8):
                for i,key in enumerate(('standard_m3u_enabled','direct_enabled','hdhomerun_enabled')):
                    if getattr(self.ui.cfg,key)!=bool(mask&(1<<i)): await self.key(str(i+1))
                if not mask:
                    await self.key(' '); self.assertEqual(self.ui.screen.name,'Integration')
                    self.assertIn('at least one',self.ui.message)
                self.assertEqual(sum(bool(getattr(self.ui.cfg,k))<<i for i,k in enumerate(
                    ('standard_m3u_enabled','direct_enabled','hdhomerun_enabled'))),mask)
            self.source.assert_not_called()

    async def test_existing_lineup_no_reverification_or_navigation_loop(self):
        async with self.running(initial=True):
            await self.key(' '); self.assertEqual(self.ui.screen.name,'Guide')
            await self.key('\x1b'); self.assertEqual(self.ui.screen.name,'Integration')
            await self.key(' '); self.assertEqual(self.ui.screen.name,'Guide')
            self.source.assert_not_called()

    async def test_required_file_error_preserves_input_escape_and_old_config(self):
        async with self.running():
            await self.key('1'); await self.key('4'); await self.key('2')
            await self.key('/missing/file.m3u\r')
            self.assertEqual(self.ui.textbox.text,'/missing/file.m3u')
            self.assertIsNotNone(self.ui.editor); self.assertTrue(self.ui.warning)
            await self.key('\x1b'); self.assertEqual(self.ui.screen.name,'Source')
            self.assertEqual(self.ui.cfg.m3u_path,self.cfg.m3u_path)

    async def test_literal_password_waterfall_and_auto_guide_no_duplicate_login(self):
        self.session.verify_source=Mock(); self.session.verify_guide=Mock()
        async with self.running():
            await self.key('1'); await self.key('4'); await self.key('1')
            await self.key('https://fixture.invalid\r'); await self.key('B\r'); await self.key('-\r')
            self.assertEqual((self.ui.cfg.xtream_username,self.ui.cfg.xtream_password),('B','-'))
            self.assertEqual(self.ui.cfg.epg_source,'xtream')
            self.session.verify_guide.assert_called_once()
            await self.key('\x1b'); await self.key('\x1b'); await self.key('2'); await self.key('1')
            self.assertIsNone(self.ui.editor); self.assertEqual(self.session.verify_guide.call_count,2)
            self.assertNotIn('Password',self.text())

    async def test_credentials_keep_cancel_and_back_field(self):
        self.session.candidate=replace(self.cfg,live_source='xtream',xtream_server='https://fixture.invalid',
            xtream_username='user',xtream_password='never-show-this',epg_source='none')
        self.session.verify_source=Mock()
        async with self.running():
            await self.key('1'); await self.key('4'); await self.key('1')
            await self.key('\r'); await self.key('\r')
            self.assertTrue(self.ui.editor.secret); self.assertNotIn('never-show-this',self.text())
            await self.key('replacement'); await self.key('\x1b')
            self.assertEqual(self.ui.editor.label,'Username')
            await self.key('\r'); await self.key('\r')
            self.assertEqual(self.ui.cfg.xtream_password,'never-show-this')
            self.assertEqual(self.ui.cfg.epg_source,'none')

    async def test_source_failure_explicit_retry_bypass_and_save_no_refetch(self):
        verify=Mock(side_effect=ValueError('https://private.invalid/password=secret'))
        self.session.verify_source=verify
        async with self.running():
            await self.key('1'); await self.key('4'); await self.key('3')
            await self.key('https://fixture.invalid/list?token=secret\r')
            self.assertEqual(self.ui.screen.name,'Source unavailable')
            self.assertNotIn('secret',self.ui.message)
            await self.key('1'); self.assertEqual(verify.call_count,2)
            await self.key('3'); self.assertEqual(source_status_for(self.ui),'Not Verified')
            await self.key('\x1b'); await self.key('\x1b'); await self.key('s'); await self.key('\r')
            self.assertTrue(self.ui.saved); self.assertEqual(verify.call_count,2)

    async def test_a_wrong_login_is_kept_to_be_corrected(self):
        self.session.verify_source=Mock(side_effect=ValueError('refused'))
        async with self.running():
            await self.key('1'); await self.key('4'); await self.key('1')
            for word in ('http://127.0.0.1:9','me','wrong-word'): await self.key(word+'\r')
            self.assertEqual(self.ui.screen.name,'Source unavailable')
            await self.key('4'); self.assertEqual(self.ui.editor.current,'http://127.0.0.1:9')   # Enter Login Again
            await self.key('\x1b'); self.assertEqual(self.ui.screen.name,'Source')
            self.assertEqual(self.ui.cfg.xtream_server,'')
            await self.key('1'); await self.key('\r'); self.assertEqual(self.ui.editor.current,'me')
            await self.key('\r'); self.assertNotIn('wrong-word',self.text())
            await self.key('\r')
            self.assertEqual(self.session.verify_source.call_args.args[0].xtream_password,'wrong-word')

    async def test_guide_overrides_and_leaving_provider_transaction(self):
        self.session.candidate=replace(self.cfg,live_source='xtream',xtream_server='https://fixture.invalid',
            xtream_username='u',xtream_password='p',epg_source='xtream',xtream_epg_enabled=True)
        async with self.running():
            await self.key('1'); await self.key('4'); await self.key('2'); await self.key(str(self.m3u)+'\r')
            self.assertEqual(self.ui.screen.name,'Source')
            self.assertEqual((self.ui.cfg.live_source,self.ui.cfg.epg_source),('m3u','none'))
            self.assertEqual(self.ui.message,'Source: Verified. Guide is now None, because it came from the old source.')
            await self.key('\x1b'); self.assertEqual(self.ui.cfg.live_source,'m3u')
            self.assertEqual(self.ui.cfg.xtream_password,'p')

    async def test_all_network_and_logging_editors_reset_and_toggle(self):
        async with self.running():
            await self.key('4')
            for index in range(1,6):
                await self.key(str(index)); self.assertIsNotNone(self.ui.editor)
                await self.key('-\r'); self.assertIsNone(self.ui.editor)
            await self.key('\x1b'); await self.key('5'); await self.key('4')
            old=self.ui.cfg.verbose_diagnostics
            await self.key('3'); self.assertIsNone(self.ui.editor); self.assertEqual(self.ui.cfg.verbose_diagnostics,not old)
            for index in (1,2,4,5,6,7):
                await self.key(str(index)); await self.key('\r'); self.assertIsNone(self.ui.editor)
            self.assertEqual(len(self.ui.entries()),9)

    async def test_media_transaction_default_and_cancel(self):
        self.session.candidate=replace(self.cfg,ffmpeg_path='/old/ffmpeg',ffprobe_path='/old/ffprobe')
        async with self.running():
            await self.key('5'); await self.key('2'); await self.key('1'); await self.key('/new/ffmpeg\r')
            await self.key('\x1b'); await self.key('\x1b')
            self.assertEqual(self.ui.cfg.ffmpeg_path,'/old/ffmpeg')
            await self.key('1'); await self.key('-\r'); await self.key('-\r')
            self.assertEqual((self.ui.cfg.ffmpeg_path,self.ui.cfg.ffprobe_path),('',''))
            self.tools.assert_called()

    async def test_slate_validation_success_failure_and_default(self):
        mock=patch('xcstream.setup.validate_video',side_effect=[
            ValueError('Custom Slate video exceeds the 10-second maximum.'),('/fixture/Slate.mp4',5,{})])
        mock.start(); self.addCleanup(mock.stop)
        async with self.running():
            await self.key('5'); await self.key('3'); await self.key('2'); await self.key('/fixture/Slate.mp4\r')
            self.assertIn('10-second',self.ui.message); self.assertEqual(self.ui.cfg.custom_slate_video,'')
            await self.key('\r'); self.assertIn('Slate.mp4 (5s)',self.ui.message)
            self.assertEqual(self.ui.cfg.custom_slate_video,'/fixture/Slate.mp4')
            await self.key('1'); self.assertEqual(self.ui.cfg.custom_slate_video,'')

    async def test_save_error_then_correct_preserves_edits_and_quit_confirmation(self):
        async with self.running():
            await self.key('4'); await self.key('3'); await self.key('5005\r'); await self.key('\x1b')
            await self.key('s'); await self.key('\r'); self.assertFalse(self.path.exists())
            self.assertIn('different',self.ui.message); self.assertEqual(self.ui.cfg.proxy_port,5005)
            await self.key('\x1b'); await self.key('q'); self.assertEqual(self.ui.screen.name,'Discard changes?')
            await self.key('\r'); self.assertEqual(self.ui.screen.name,'Setup')
            await self.key('4'); await self.key('3'); await self.key('-\r'); await self.key('\x1b')
            await self.key('s'); await self.key('\r'); self.assertTrue(self.ui.saved)
            self.assertEqual(self.ui.footer_parts(),['Enter Exit'])
            await self.key('\r'); self.assertFalse(self.ui._launch_requested)

    async def test_small_terminal_gates_input_and_restores_focus_after_resize(self):
        async with self.running():
            self.out.columns=30; self.ui.app.invalidate()
            await self.key('1'); self.assertEqual(self.ui.screen.name,'Setup')
            self.assertIn('Resize',self.text())
            self.out.columns=80; self.ui.app.invalidate()
            await self.key('3'); await self.key('1')
            self.out.columns=30; self.ui.app.invalidate(); await asyncio.sleep(.04)
            self.assertTrue(self.ui.app.layout.has_focus(self.ui.body_window))
            self.out.columns=80; self.ui.app.invalidate(); await asyncio.sleep(.04)
            self.assertTrue(self.ui.app.layout.has_focus(self.ui.textbox))

    async def test_footer_only_help_and_summary_has_no_credential_or_internal_rows(self):
        async with self.running():
            await self.key('s')
            for forbidden in ('Tuner Limit','Validator','Video','B = Back','Enter =','Enter keeps','password'):
                self.assertNotIn(forbidden,self.text())
            self.assertEqual(self.ui.footer_parts(),['Enter Save','Esc Back'])

    async def test_initial_hdhomerun_only_file_missing_required_and_back(self):
        self.session.candidate=replace(self.cfg,m3u_path='')
        async with self.running(initial=True):
            await self.key('1');await self.key('3');await self.key(' ')
            self.assertEqual(self.ui.screen.name,'Source')
            await self.key(' ');self.assertEqual(self.ui.screen.name,'Source')
            await self.key('2');await self.key('\r')
            self.assertIn('Enter a file',self.ui.message)
            await self.key(str(self.m3u)+'\r');await self.key(' ')
            self.assertEqual(self.ui.screen.name,'Guide')
            await self.key('3');await self.key(' ');await self.key('\x1b')
            self.assertEqual(self.ui.screen.name,'Guide')
            self.assertEqual(self.ui.cfg.epg_source,'none')
            self.assertFalse(self.ui.cfg.standard_m3u_enabled);self.assertTrue(self.ui.cfg.hdhomerun_enabled)

    async def test_editor_space_b_hyphen_and_command_keys_are_literal(self):
        async with self.running():
            await self.key('4');await self.key('5')
            raw=r'S Q B b hello-world \\value'
            await self.key(raw+'\r')
            self.assertEqual(self.ui.cfg.upstream_user_agent,raw)
            self.assertEqual(self.ui.screen.name,'Network');self.assertFalse(self.ui.saved)

    async def test_user_agent_automatic_custom_editor_and_reset_both_modes(self):
        for initial in (False,True):
            self.session.candidate=replace(self.cfg,upstream_user_agent='')
            async with self.running(initial=initial):
                if initial:
                    for stage in ('Guide','Tuners','Network'):
                        await self.key(' ');self.assertEqual(self.ui.screen.name,stage)
                else:await self.key('4')
                self.assertEqual(self.ui.entries()[4][:2],('Upstream User-Agent','Automatic'))
                await self.key('5');self.assertEqual(self.ui.editor.current,'Automatic')
                await self.key('\r');self.assertEqual(self.ui.cfg.upstream_user_agent,'')
                await self.key('5');await self.key('OwnerAgent/1.0 custom\r')
                self.assertEqual(self.ui.entries()[4][:2],('Upstream User-Agent','Custom'))
                self.assertNotIn('OwnerAgent',self.text())
                await self.key('5');self.assertEqual(self.ui.editor.current,'OwnerAgent/1.0 custom')
                self.assertIn('OwnerAgent/1.0 custom',self.text())
                await self.key('\r');self.assertEqual(self.ui.cfg.upstream_user_agent,'OwnerAgent/1.0 custom')
                await self.key('5');await self.key('abandoned');await self.key('\x1b')
                self.assertEqual(self.ui.cfg.upstream_user_agent,'OwnerAgent/1.0 custom')
                await self.key('5');await self.key('-\r')
                self.assertEqual(self.ui.cfg.upstream_user_agent,'')
                self.assertEqual(self.ui.entries()[4][:2],('Upstream User-Agent','Automatic'))
                self.session.commit(self.ui.cfg)
                self.assertEqual(Config.load(str(self.path),environment=False).upstream_user_agent,'')

    async def test_explicit_guide_none_external_and_provider_unavailable(self):
        for mode in ('none','xmltv','auto'):
            self.session.candidate=replace(self.cfg,epg_source=mode,xmltv_path=str(self.xml) if mode=='xmltv' else '')
            self.session.verify_source=Mock()
            unavailable=Mock(side_effect=ValueError('private-password'))
            self.session.verify_guide=unavailable
            async with self.running():
                await self.key('1');await self.key('4');await self.key('1')
                await self.key('https://fixture.invalid\r');await self.key('u\r');await self.key('p\r')
                self.assertEqual(self.ui.cfg.epg_source,'xtream' if mode=='auto' else mode)
                self.assertNotIn('private-password',self.ui.message)
                if mode=='auto': unavailable.assert_called_once();self.assertIn('Guide: Unavailable. Verification failed.',self.ui.message)
                else: unavailable.assert_not_called()

    async def test_cancel_slow_verification_cannot_apply_late_result(self):
        entered=threading.Event();release=threading.Event()
        def verify(_): entered.set();release.wait(2)
        self.session.verify_source=verify
        try:
            async with self.running():
                await self.key('1');await self.key('4');await self.key('3')
                self.pipe.send_text('https://fixture.invalid/list\r')
                await self.until(entered.is_set)
                self.pipe.send_text('\x1b');await asyncio.sleep(.2)
                self.assertTrue(self.ui.busy)
                self.assertEqual(self.ui.message, 'Canceling...')
                self.assertEqual(self.ui.cfg.m3u_path,self.cfg.m3u_path)
                release.set();await self.until(lambda:not self.ui.busy)
                self.assertEqual(self.ui.message, 'Check canceled. No changes applied.')
                self.assertTrue(self.ui.pending_check.done())
                self.assertEqual(self.ui.cfg.m3u_path,self.cfg.m3u_path)
                self.assertEqual(self.ui.textbox.text,'https://fixture.invalid/list')
        finally: release.set()

    async def test_failed_atomic_write_stays_in_summary(self):
        async with self.running(), self.patch_write_failure():
            await self.key('s');await self.key('\r')
            self.assertEqual(self.ui.screen.name,'Configuration Summary');self.assertFalse(self.ui.saved)
            self.assertFalse(self.path.exists());self.assertTrue(self.ui.warning)

    @asynccontextmanager
    async def patch_write_failure(self):
        with patch.object(Config,'write_to',side_effect=OSError('Permission denied')): yield

    async def test_buffer_dormant_directory_preserved_and_menu_toggle_immediate(self):
        async with self.running():
            await self.key('5');await self.key('1')
            self.assertEqual(len(self.ui.entries()),3)
            await self.key('1');self.assertTrue(self.ui.cfg.use_ramdisk);self.assertEqual(len(self.ui.entries()),2)
            await self.key('1');self.assertEqual(self.ui.cfg.buffer_dir,self.cfg.buffer_dir)
            await self.key('2');await self.key('16\r');self.assertEqual(self.ui.cfg.max_buffer_bytes,16<<20)

    async def test_initial_invalid_network_cannot_continue(self):
        async with self.running(initial=True):
            await self.key(' ');await self.key(' ');await self.key(' ')
            self.assertEqual(self.ui.screen.name,'Network')
            await self.key('3');await self.key('5005\r');await self.key(' ')
            self.assertEqual(self.ui.screen.name,'Network');self.assertIn('different',self.ui.message)

    async def test_escape_completion_keeps_saved_configuration_without_launch(self):
        async with self.running():
            await self.key('s');await self.key('\r');await self.key('\x1b')
            self.assertTrue(self.ui.saved);self.assertTrue(self.path.exists());self.assertFalse(self.ui._launch_requested)

    async def test_numbers_space_and_save_cannot_commit_summary_or_launch_completion(self):
        async with self.running():
            await self.key('s');await self.key('1 9s')
            self.assertFalse(self.path.exists());self.assertEqual(self.ui.screen.name,'Configuration Summary')
            await self.key('\r');await self.key('1 9s')
            self.assertTrue(self.ui.app.is_running);self.assertEqual(self.ui.screen.name,'Setup Complete')

    async def test_query_credentials_visible_only_in_url_editor(self):
        async with self.running():
            await self.key('1');await self.key('4');await self.key('3')
            await self.key('https://fixture.invalid/get.php?password=hidden')
            self.assertFalse(self.ui.private_editor())
            self.assertEqual(self.ui.textbox.text,'https://fixture.invalid/get.php?password=hidden')
            await self.key('\x1b')
            self.assertNotIn('hidden',self.text())

    async def test_guide_none_preserves_file_and_url_through_save_reload(self):
        for value,number in ((str(self.xml),'1'),('https://fixture.invalid/guide.xml','2')):
            self.session.candidate=replace(self.cfg,xmltv_path=value,epg_source='xmltv')
            async with self.running():
                await self.key('2');await self.key('3')
                self.assertEqual(self.ui.cfg.epg_source,'none')
                self.assertEqual(self.ui.cfg.xmltv_path,value)
                self.session.commit(self.ui.cfg)
                self.session.candidate=Config.load(str(self.path),environment=False,strict=True)
                self.assertEqual(guide_label(self.ui.cfg),'None')
                await self.key(number)
                self.assertEqual(self.ui.editor.current,value)
                self.assertEqual(self.ui.footer_parts(),['Enter Apply','Esc Back'])
                await self.key('abandoned');await self.key('\x1b')
                self.assertEqual((self.ui.cfg.epg_source,self.ui.cfg.xmltv_path),('none',value))
                await self.key(number)
                with patch('xcstream.setup.download',return_value=self.xml.read_bytes()): await self.key('\r')
                self.assertEqual((self.ui.cfg.epg_source,self.ui.cfg.xmltv_path),('xmltv',value))

    async def test_initial_unverified_xtream_guide_selected_continue_without_reselect(self):
        self.session.candidate=replace(self.cfg,m3u_path='')
        self.session.verify_source=Mock(side_effect=ValueError('unavailable'))
        self.session.verify_guide=Mock(side_effect=ValueError('unavailable'))
        async with self.running(initial=True):
            await self.key(' ');await self.key('1')
            await self.key('https://fixture.invalid\r');await self.key('u\r');await self.key('p\r')
            await self.key('3');await self.key(' ')
            self.assertEqual(self.ui.screen.name,'Guide')
            self.assertEqual(self.ui.entries()[0][:2],('Xtream Codes','✓'))
            self.assertIn('Guide: Unavailable. Verification failed.',self.ui.contextual_status()[0])
            self.assertNotIn('Verified',self.ui.contextual_status()[0])
            await self.key(' ');self.assertEqual(self.ui.screen.name,'Tuners')
            self.session.verify_source.assert_called_once();self.session.verify_guide.assert_called_once()
            await self.key('\x1b');self.assertEqual(self.ui.entries()[0][1],'✓')

    async def test_full_space_is_inert_in_all_menus(self):
        async with self.running():
            paths=((),('1',),('1','4'),('2',),('3',),('4',),('5',),('5','1'),('5','2'),('5','3'),('5','4'))
            for path in paths:
                while self.ui.parents: await self.key('\x1b')
                for key in path: await self.key(key)
                before=asdict(self.ui.cfg);name=self.ui.screen.name
                await self.key(' ')
                self.assertEqual(self.ui.screen.name,name);self.assertIsNone(self.ui.editor)
                self.assertEqual(asdict(self.ui.cfg),before)
            self.tools.assert_not_called();self.source.assert_not_called();self.guide.assert_not_called()

    async def test_integration_warning_immediate_clear_and_save_guard(self):
        async with self.running():
            await self.key('1');await self.key('1')
            self.assertEqual(self.ui.contextual_status(),('At least one integration must be enabled.',True))
            await self.key('2');self.assertEqual(self.ui.contextual_status(),('',False))
            await self.key('2');await self.key('\x1b');await self.key('s');await self.key('\r')
            self.assertFalse(self.ui.saved);self.assertFalse(self.path.exists())

    async def test_summary_warnings_fixed_status_not_configuration_rows(self):
        self.session.candidate=replace(self.cfg,m3u_path='https://fixture.invalid/modified')
        self.session.verification[source_key(self.session.candidate)]='Not Verified'
        async with self.running():
            await self.key('s')
            self.assertNotIn('Not Verified',self.text())
            self.assertEqual(self.ui.contextual_status(),('Source: Not Verified. Channels may be unavailable.',True))
            self.assertEqual(self.ui.footer_parts(),['Enter Save','Esc Back'])
            self.out.columns=45
            for _,line in self.ui.status():
                self.assertTrue(all(len(x)<=37 for x in line.splitlines()))

    async def test_unchanged_saved_source_suppresses_only_summary_advisory(self):
        for source in (
            replace(self.cfg,live_source='m3u'),
            replace(self.cfg,live_source='m3u',m3u_path='https://fixture.invalid/saved?token=synthetic'),
            replace(self.cfg,live_source='xtream',xtream_server='https://fixture.invalid',xtream_username='u',xtream_password='p')):
            self.session.original=replace(source);self.session.candidate=replace(source)
            for status in ('','Unavailable','Not Verified','Verified'):
                self.session.verification[source_key(source)]=status
                async with self.running():
                    await self.key('s')
                    self.assertEqual(self.ui.contextual_status(),('',False))
                    self.assertEqual(self.session.verification[source_key(self.ui.cfg)],status)
                    # Non-Source edits and dormant inputs do not make the Source new.
                    self.session.candidate=replace(self.ui.cfg,epg_source='none',available_tuners=7,
                        **({'m3u_path':'/dormant'} if source.live_source=='xtream' else
                           {'xtream_server':'https://dormant.invalid','xtream_username':'different'}))
                    self.assertEqual(self.ui.contextual_status(),('',False))
                    await self.key('\r');self.assertTrue(self.ui.saved)
                self.session.candidate=replace(source)
        self.source.assert_not_called();self.guide.assert_not_called()

    async def test_modified_source_warns_until_verified_and_revert_clears_advisory(self):
        source=replace(self.cfg,live_source='xtream',xtream_server='https://fixture.invalid',xtream_username='u',xtream_password='p')
        for saved,changes in ((self.cfg,{'m3u_path':'https://fixture.invalid/new'}),
                              (source,{'xtream_server':'https://other.invalid'}),
                              (source,{'xtream_username':'other'}),(source,{'xtream_password':'other'}),
                              (self.cfg,{'live_source':'xtream','xtream_server':'https://fixture.invalid','xtream_username':'u','xtream_password':'p'})):
            self.session.original=replace(saved);self.session.candidate=replace(saved,**changes)
            async with self.running():
                await self.key('s')
                for state in ('','Unavailable','Not Verified'):
                    self.session.verification[source_key(self.ui.cfg)]=state
                    self.assertEqual(self.ui.contextual_status(),('Source: Not Verified. Channels may be unavailable.',True))
                self.session.verification[source_key(self.ui.cfg)]='Verified'
                self.assertEqual(self.ui.contextual_status(),('',False))
                self.session.candidate=replace(saved)
                self.session.verification[source_key(saved)]='Unavailable'
                self.assertEqual(self.ui.contextual_status(),('',False))
        self.source.assert_not_called();self.guide.assert_not_called()

    async def test_missing_source_summary_precedes_verification_and_blocks_save(self):
        self.cfg.write_to(self.path)
        saved=self.path.read_bytes()
        for m3u,hdhr in ((True,False),(False,True),(True,True)):
            for mode in ('auto','none'):
                self.session.candidate=replace(self.cfg,standard_m3u_enabled=m3u,hdhomerun_enabled=hdhr,
                    live_source=mode,m3u_path='',xtream_server='',epg_source='none',available_tuners=7)
                staged=asdict(self.session.candidate)
                async with self.running():
                    await self.key('s')
                    self.assertEqual(self.ui.screen.name,'Configuration Summary')
                    for status in ('','Unavailable','Not Verified','Verified'):
                        self.session.verification[source_key(self.ui.cfg)]=status
                        self.assertEqual(self.ui.contextual_status(),
                            ('Select a source for M3U or HDHomeRun integration.',True))
                        self.assertEqual(self.ui.status()[0][0],'class:warning')
                    await self.key('\r')
                    self.assertFalse(self.ui.saved)
                    self.assertEqual(self.ui.screen.name,'Configuration Summary')
                    self.assertEqual(self.ui.message,'Select a source for M3U or HDHomeRun integration.')
                    self.assertEqual(asdict(self.ui.cfg),staged)
                    self.assertEqual(self.path.read_bytes(),saved)
        self.source.assert_not_called();self.guide.assert_not_called()

    async def test_initial_missing_source_space_guard_unchanged(self):
        for m3u,hdhr in ((True,False),(False,True),(True,True)):
            self.session.candidate=replace(self.cfg,standard_m3u_enabled=m3u,hdhomerun_enabled=hdhr,
                live_source='auto',m3u_path='',xtream_server='',epg_source='none')
            staged=asdict(self.session.candidate)
            async with self.running(initial=True):
                await self.key(' ');self.assertEqual(self.ui.screen.name,'Source')
                for _ in range(2):
                    await self.key(' ')
                    self.assertEqual(self.ui.screen.name,'Source')
                    self.assertEqual(self.ui.contextual_status(),('Choose and configure a source.',True))
                self.assertEqual(asdict(self.ui.cfg),staged)
                self.assertFalse(self.ui.saved);self.assertFalse(self.path.exists())
        self.source.assert_not_called();self.guide.assert_not_called()

    async def test_configured_source_summary_states_allow_save_both_modes(self):
        for initial in (False,True):
            for status in ('Unavailable','Not Verified','Verified'):
                self.session.candidate=replace(self.cfg,live_source='m3u',epg_source='none',
                    m3u_path='https://fixture.invalid/list?token=synthetic',available_tuners=7)
                self.session.verification[source_key(self.session.candidate)]=status
                async with self.running(initial=initial):
                    if initial:
                        for stage in ('Guide','Tuners','Network','Advanced','Configuration Summary'):
                            await self.key(' ');self.assertEqual(self.ui.screen.name,stage)
                    else:await self.key('s')
                    self.assertEqual(self.ui.contextual_status(),('',False) if status=='Verified' else
                        ('Source: Not Verified. Channels may be unavailable.',True))
                    await self.key('\r');self.assertTrue(self.ui.saved)
                    persisted=Config.load(str(self.path),environment=False,strict=True)
                    self.assertEqual(persisted.m3u_path,self.ui.cfg.m3u_path)
                    self.assertEqual(persisted.available_tuners,7)
        self.source.assert_not_called();self.guide.assert_not_called()

    async def test_direct_only_missing_source_summary_saves_both_modes(self):
        for initial in (False,True):
            self.session.candidate=replace(self.cfg,standard_m3u_enabled=False,hdhomerun_enabled=False,
                direct_enabled=True,live_source='none',m3u_path='',xtream_server='',epg_source='none')
            async with self.running(initial=initial):
                if initial:
                    for stage in ('Guide','Tuners','Network','Advanced','Configuration Summary'):
                        await self.key(' ');self.assertEqual(self.ui.screen.name,stage)
                else:await self.key('s')
                self.assertEqual(self.ui.contextual_status(),('',False))
                await self.key('\r');self.assertTrue(self.ui.saved)
                persisted=Config.load(str(self.path),environment=False,strict=True)
                self.assertTrue(persisted.direct_enabled);self.assertEqual(persisted.m3u_path,'')
        self.source.assert_not_called();self.guide.assert_not_called()

    async def test_media_success_cleared_on_navigation(self):
        async with self.running():
            await self.key('5');await self.key('2');await self.key('1')
            await self.key('/fixture/ffmpeg\r');await self.key('/fixture/ffprobe\r')
            self.assertIn('compatible',self.ui.message)
            await self.key('\x1b');self.assertEqual(self.ui.contextual_status(),('',False))
            await self.key('\x1b');self.assertEqual(self.ui.contextual_status(),('',False))

    async def test_width_matches_hud_two_cell_margins_without_cap(self):
        async with self.running():
            for columns in (45,80,120,180):
                self.out.columns=columns
                header=''.join(t for _,t in self.ui.header()).splitlines()
                self.assertTrue(all(len(line)==columns-4 for line in header))
                self.assertEqual(len(self.ui.footer_rule()[0][1]),columns-4)
                self.assertEqual(self.ui.content_width(),columns-8)

    async def test_default_summaries_are_honest_and_storage_persists(self):
        self.session.candidate=Config(m3u_path=str(self.m3u))
        async with self.running():
            self.assertFalse(self.ui.cfg.use_ramdisk)
            self.assertEqual(self.session.summaries()['Logging'],'Default')
            self.assertEqual(self.session.summaries()['Media Tools'],'Default')
            self.assertFalse(self.ui.cfg.verbose_diagnostics)
            self.ui.cfg.verbose_diagnostics=True
            self.assertEqual(self.session.summaries()['Logging'],'Custom')
            await self.key('5');await self.key('1')
            self.assertEqual(self.ui.entries()[2][0],'Path')
            self.ui.cfg.buffer_dir=str(self.root)
            for expected in (True,False):
                await self.key('1');self.session.commit(self.ui.cfg)
                loaded=Config.load(str(self.path),environment=False,strict=True)
                self.assertEqual(loaded.use_ramdisk,expected);self.assertEqual(loaded.buffer_dir,str(self.root))
                self.assertEqual(len(self.ui.entries()),2 if expected else 3)

    async def test_helpers_and_small_terminal_footer(self):
        async with self.running():
            await self.key('4');await self.key('1')
            self.assertEqual(self.ui.editor.help,'0.0.0.0 accepts all connections; 127.0.0.1 allows local access only.')
            await self.key('\x1b');await self.key('2')
            self.assertEqual(self.ui.editor.help,'Address or hostname clients use to reach XCstream.')
            await self.key('\x1b');await self.key('5')
            self.assertEqual(self.ui.editor.help,'Optional User-Agent sent to providers.')
            self.out.columns=44
            self.assertEqual(self.ui.footer_parts(),['Esc Back'])
            self.assertIn('Resize terminal to at least 45 × 24 to continue.',self.text())


def source_status_for(ui):
    return ui.session.verification[source_key(ui.cfg)]


if __name__=='__main__': unittest.main()
