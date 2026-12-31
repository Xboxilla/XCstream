"""Existing renderer and real input bindings; not native OS warning evidence."""
import asyncio
import unittest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.data_structures import Size
from xcstream.update_catalog import select_release
from xcstream.update_trust import VerifiedRelease
from xcstream.update_tui import UpdateApplication
from test_update_catalog import release


class Output(DummyOutput):
    def get_size(self):return Size(rows=40,columns=100)


class UpdateUITests(unittest.IsolatedAsyncioTestCase):
    def build(self,pipe,highlights=(),platform=''):
        return UpdateApplication('0.9.11-beta',VerifiedRelease(
            select_release([release()],'0.9.11-beta','darwin-arm64'),highlights),
            platform=platform,terminal_input=pipe,terminal_output=Output())

    async def test_default_enter_current_arrow_update_and_q_quit(self):
        for keys,result in [('\r','current'),('\x1b[A\r','update'),('q','quit')]:
            with self.subTest(result=result),create_pipe_input() as pipe:
                ui=self.build(pipe); task=asyncio.create_task(ui.app.run_async())
                try:
                    await asyncio.sleep(.03);pipe.send_text(keys)
                    self.assertEqual(await asyncio.wait_for(task,2),result)
                finally:
                    if not task.done():task.cancel()
                    ui.worker.shutdown(wait=True,cancel_futures=True)

    async def test_whats_new_styles_default_and_no_unqualified_advisories(self):
        for platform in ('darwin','windows','linux'):
            with create_pipe_input() as pipe:
                ui=self.build(pipe,('Dynamic signed release highlight',),platform)
                try:
                    body=ui.body()
                    self.assertIn(('class:heading',"WHAT'S NEW\n"),body)
                    self.assertIn(('class:normal','• Dynamic signed release highlight\n'),body)
                    self.assertIn(('class:selected','2  Launch current version'),body)
                    self.assertEqual(ui.contextual_status(),('',False))
                    self.assertIn('XCstream Update',''.join(t for _,t in ui.header()))
                    self.assertEqual(ui.footer_parts(),['↑↓ Navigate','Enter Select','Q Quit'])
                finally:ui.worker.shutdown(wait=True,cancel_futures=True)

    async def test_absent_highlights_omit_heading_and_underline(self):
        with create_pipe_input() as pipe:
            ui=self.build(pipe)
            try:self.assertNotIn("WHAT'S NEW",''.join(t for _,t in ui.body()))
            finally:ui.worker.shutdown(wait=True,cancel_futures=True)


if __name__=='__main__':unittest.main()
