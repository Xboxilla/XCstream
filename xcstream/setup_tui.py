"""Full-screen presentation/controller for the existing staged Setup operations.

No Config schema, source parser, media recipe or runtime ownership lives here.
Only this module imports prompt_toolkit; ordinary/headless startup stays independent.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from xcstream import __version__
import textwrap
import threading

from prompt_toolkit.application import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout, HSplit, VSplit, Window, ConditionalContainer, Dimension
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

from xcstream.setup import SECTIONS, MENU, BUFFER_SIZE, STORAGE_PATH, TOOLS, media_correction, GuideVerificationError, verification_failure_message, setup_validation_message
from xcstream.source_setup import (needs_lineup, live_label, guide_label,
                                   provider_guide_compatible, source_key, source_status, same_source_configuration)
from xcstream.input_sources import is_url, validate_xtream, LARGE_GUIDE_BYTES, LARGE_PLAYLIST_BYTES, LARGE_CATALOG_BYTES
from xcstream.input_sources import input_check_scope, InputCheckCancelled, CatalogCheck
from xcstream.privacy import redact_sensitive_text
from xcstream.setup_ui import cells
from xcstream import failover
from xcstream.dispatcharr import DispatchAPI
from xcstream.setup import Setting


@dataclass
class Screen:
    name: str
    selected: int = 0
    guided: bool = False


@dataclass
class Editor:
    title: str
    label: str
    current: str
    apply: object
    help: str = ''
    reset: bool = False
    secret: bool = False
    previous: object = None
    url: bool = False


FAILOVER_METHODS = {'native': 'XCstream', 'dispatcharr': 'Dispatcharr'}


def failover_status(cfg, method):
    configured = (cfg.native_backups if method == 'native' else
                  cfg.dispatcharr_url and cfg.dispatcharr_token)
    if not configured:
        return 'Not Configured'
    return 'Configured' if cfg.failover_method == method else 'Disabled'


DESCRIPTIONS = {
    'Integration': 'Configure how XCstream connects to external systems.',
    'Failover': 'Configure upstream failover.',
    'XCstream Failover': 'Configure backup sources in failover priority order.',
    'Backup': 'Configure a backup source.',
    'Backup Source': 'Choose where XCstream gets its backup channels.',
    'Source': 'Choose where XCstream gets its channel lineup.',
    'Guide': 'Optional program information for connected clients.',
    'Tuners': SECTIONS['Tuners'][0],
    'Network': 'Addresses and ports used by media servers and browsers.',
    'Buffer Storage': SECTIONS['Buffering'][0],
    'Media Tools': 'Locate a compatible FFmpeg and ffprobe pair.',
    'Slate': 'Choose the video shown during extended stream interruptions.',
    'Logging': SECTIONS['Logging'][0],
}
HELP = {
    'buffer_dir': 'Directory for disk buffering.',
    'm3u_host': 'Address or hostname clients use to reach XCstream.',
    'upstream_user_agent': 'Optional User-Agent sent to providers.',
    'log_file': 'Location of the XCstream disk log.',
    'ffmpeg_path': 'FFmpeg executable.',
    'ffprobe_path': 'ffprobe executable from the same release as FFmpeg.',
}
STYLE = Style.from_dict({
    'title': 'ansicyan bold', 'heading': 'ansicyan', 'key': 'ansicyan',
    'normal': 'ansiwhite', 'secondary': '#999999', 'border': '#777777',
    'selected': 'bg:#005f5f ansiwhite noreverse', 'current': 'ansicyan',
    'success': 'ansigreen', 'warning': 'ansiyellow', 'editor': 'ansiwhite',
})


def safe_text(value):
    # Configured labels/paths may contain terminal controls; never execute them.
    return ''.join(c if c >= ' ' and c != '\x7f' and not '\x80' <= c <= '\x9f' else ' ' for c in str(value))


def clip(value, width):
    text = safe_text(value)
    if cells(text) <= width: return text
    result = ''
    for char in text:
        if cells(result + char) > max(0, width - 1): break
        result += char
    return result + ('…' if width else '')


class SetupApplication:
    """One application and one screen stack for both Setup entry experiences."""
    def __init__(self, session, *, first_run=False, version=__version__,
                 endpoint_urls=None, restart_notice=False,
                 terminal_input=None, terminal_output=None):
        self.session = session
        self.initial = first_run
        self.version = version
        self.endpoint_urls = endpoint_urls
        self.restart_notice = restart_notice
        self.screen = Screen('Integration' if first_run else 'Setup', guided=first_run)
        self.parents = []
        self.editor = None
        self.message = ''
        self.warning = False
        self.saved = False
        self.urls = []
        self.url_warning = ''
        self.busy = False
        self.task = None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='xcstream-setup-check')
        self.pending_check = None
        self.check_cancel = None
        self._media_checked = False
        self._pending_source = None
        self._typed = None          # a login that did not work, to be corrected
        self._reconcile = None
        self._guide_checks = {}
        self._guide_sizes = {}
        self._launch_requested = False
        self.leaves = terminal_input is None  # after saving
        self.textbox = TextArea(height=1, multiline=False, wrap_lines=False,
            password=Condition(self.private_editor),
            read_only=Condition(lambda: self.busy or self.too_small()),
            style='class:editor')
        self.body_control = FormattedTextControl(self.body, focusable=True, show_cursor=False)
        self.body_window = Window(self.body_control, wrap_lines=True, always_hide_cursor=True,
                                  dont_extend_height=True)
        self.header_window = Window(FormattedTextControl(self.header), height=4, always_hide_cursor=True)
        self.footer_window = Window(FormattedTextControl(self.footer), height=lambda: self.footer_height()-1,
                                    wrap_lines=True, always_hide_cursor=True)
        editing = Condition(lambda: self.editor is not None and not self.too_small())
        content = HSplit([
            self.header_window,
            VSplit([Window(width=2), HSplit([
                self.body_window,
                ConditionalContainer(self.textbox, filter=editing),
                Window(height=Dimension(min=0, weight=1), always_hide_cursor=True),
                Window(FormattedTextControl(self.status), height=lambda: self.status_height(),
                       wrap_lines=True, always_hide_cursor=True),
            ]), Window(width=2)]),
            Window(FormattedTextControl(self.footer_rule), height=1, always_hide_cursor=True),
            VSplit([Window(width=2), self.footer_window, Window(width=2)]),
        ])
        # Match the runtime HUD: two terminal cells on each outer edge.
        self.app = Application(layout=Layout(VSplit([
            Window(width=2), content, Window(width=2),
        ]), focused_element=self.body_window), full_screen=True, erase_when_done=True,
            key_bindings=self.bindings(), style=STYLE,
            color_depth=None, input=terminal_input, output=terminal_output,
            mouse_support=False, enable_page_navigation_bindings=False,
            before_render=self._before_render)
        self.app.ttimeoutlen = .12

    @property
    def cfg(self): return self.session.candidate

    def private_editor(self):
        return bool(self.editor and self.editor.secret)

    def size(self):
        size = self.app.output.get_size()
        return size.columns, size.rows

    def content_width(self):
        # Header border + one padding cell inside the HUD's two-cell margins.
        return max(1, self.size()[0] - 8)

    def outer_width(self):
        return max(1, self.size()[0] - 4)

    def too_small(self):
        columns, rows = self.size()
        minimum_rows = 32 if self.screen.name == 'Setup Complete' and columns < 70 else 24
        return columns < 45 or rows < minimum_rows

    def _before_render(self, _):
        target = self.textbox if self.editor and not self.too_small() else self.body_window
        if not self.app.layout.has_focus(target): self.app.layout.focus(target)

    def say(self, text='', warning=False):
        self.message, self.warning = text, warning
        self.app.invalidate()

    def push(self, name, *, guided=False):
        self.parents.append(self.screen)
        self.screen = Screen(name, guided=guided)
        self.say()

    def pop(self):
        if self.parents:
            if self.screen.name == 'Backup':
                self._backup = None
            self.screen = self.parents.pop()
            self.say()
        else:
            self.request_quit()

    def close_editor(self):
        self.editor = None
        self.textbox.text = ''  # Passwords never retained in editor history.
        self.app.layout.focus(self.body_window)
        self.say()

    def edit(self, editor):
        self.editor = editor
        self.textbox.text = ''
        self.app.layout.focus(self.textbox)
        self.say()

    def request_quit(self):
        if self.saved:
            # A saved first-run configuration is not a cancelled configuration.
            self.app.exit(result=None)
        elif self.cfg != self.session.original:
            if self.screen.name != 'Discard changes?': self.push('Discard changes?')
        else:
            self.app.exit(result=None)

    def back(self):
        if self.busy:
            if self.check_cancel is not None: self.check_cancel.set()
            self.say('Canceling...')
            return
        if not self.initial and self.screen.name == 'Setup' and not self.editor:
            return  # Full Setup exits through Q; nested Esc still goes Back.
        if self.editor:
            previous = self.editor.previous
            self.close_editor()
            if previous: previous()
            return
        if self.screen.name == 'Setup Complete':
            self.request_quit(); return
        if self.screen.name == 'Source unavailable': self._pending_source = None
        if self.screen.name == 'Guide' and self._reconcile is not None:
            self._reconcile = None
        self.pop()

    async def work(self, label, operation):
        if self.pending_check is not None and not self.pending_check.done():
            raise ValueError('Check in progress. Try again shortly.')
        self.busy = True
        cancel = self.check_cancel = threading.Event()
        self.say(label)
        def checked_operation():
            with input_check_scope(cancel):
                return operation()
        try:
            self.pending_check = self.worker.submit(checked_operation)
            try:
                result = await asyncio.shield(asyncio.wrap_future(self.pending_check))
            except Exception:
                if cancel.is_set(): raise InputCheckCancelled() from None
                raise
            if cancel.is_set(): raise InputCheckCancelled()
            return result
        finally:
            cancel.set()
            self.check_cancel = None
            self.busy = False
            self.app.invalidate()

    def start(self, coroutine):
        if self.task is not None and not self.task.done():
            coroutine.close()
            return
        async def guarded():
            original = (self.session.candidate, dict(self.session.verification),
                        dict(self._guide_checks), dict(self._guide_sizes), self._pending_source, self._reconcile,
                        replace(self.screen), list(self.parents), self.editor, self.textbox.text)
            try:
                await coroutine
            except InputCheckCancelled:
                (self.session.candidate, verification, self._guide_checks, self._guide_sizes,
                 self._pending_source, self._reconcile, self.screen,
                 self.parents, self.editor, text) = original
                self.session.verification.clear(); self.session.verification.update(verification)
                self.textbox.text = text
                if self.editor: self.app.layout.focus(self.textbox)
                self.say('Check canceled. No changes applied.', True)
            except asyncio.CancelledError:
                pass
            except (ValueError, OSError) as exc:
                # Redact untrusted input before inserting the static URL examples.
                self.say(media_correction(exc.problem) if hasattr(exc, 'problem')
                         else setup_validation_message(redact_sensitive_text(str(exc))), True)
            except Exception:
                # Do not let prompt_toolkit's generic exception dialog expose
                # callback arguments/credentials or leave an orphaned editor.
                self.app.exit(exception=ValueError('Setup could not complete this action. Unsaved changes were not written.'))
            finally:
                self.busy = False
                self.app.invalidate()
        self.task = self.app.create_background_task(guarded())

    def entries(self):
        c, name = self.cfg, self.screen.name
        if name == 'Setup':
            values = self.session.summaries()
            return [(label, values[label], label) for label in MENU]
        if name == 'Integration':
            rows = [(label, 'ON' if getattr(c,key) else 'OFF', key) for label,key in
                    (('M3U','standard_m3u_enabled'),('Direct','direct_enabled'),('HDHomeRun','hdhomerun_enabled'))]
            if needs_lineup(c): rows.append(('Source', live_label(c), 'Source'))
            summary = failover.active(c)
            if summary == 'Not Configured' and any(failover_status(c, m) != 'Not Configured'
                                                   for m in FAILOVER_METHODS):
                summary = 'Disabled'
            rows.append(('Failover', summary, 'Failover'))
            return rows
        if name == 'Failover':
            return [(label, failover_status(c, method), method)
                    for method, label in FAILOVER_METHODS.items()
                    if method != 'dispatcharr' or failover.DISPATCHARR_AVAILABLE]
        if name in ('XCstream Failover', 'Dispatcharr Failover'):
            if name == 'Dispatcharr Failover':
                method = 'dispatcharr'
                rows = [(label, 'Configured' if getattr(c, key) else 'Not Configured', key)
                        for label, key in (('URL','dispatcharr_url'), ('API Token','dispatcharr_token'))]
            else:
                method = 'native'
                rows = [(spec['pool'], live_label(failover.backup_config(c, spec)), i)
                        for i, spec in enumerate(c.native_backups)]
                if len(rows) < failover.MAX_BACKUPS:
                    rows.append(('Add Backup Source', '', len(rows)))
            status = failover_status(c, method)
            if status != 'Not Configured':
                rows.append(('Disable' if status == 'Configured' else 'Enable', '', 'toggle'))
            return rows
        if name == 'Backup':
            rows = [('Name', self._backup['pool'] or 'Not Configured', 'pool'),
                    ('Source', live_label(failover.backup_config(c, self._backup)), 'source'),
                    ('Connections', str(self._backup['limit']), 'limit')]
            if self._backup_index < len(c.native_backups):
                rows.append(('Remove', '', 'remove'))
            return rows
        if name in ('Source', 'Backup Source', 'Guide'):
            live = name != 'Guide'
            cfg = self._reconcile if self._reconcile is not None and not live else c
            if name == 'Backup Source':
                cfg = failover.backup_config(c, self._backup)
            choices = ('Xtream Codes','File','URL') if live else (
                (('Xtream Codes',) if provider_guide_compatible(cfg) else ()) + ('File','URL','None'))
            current = live_label(cfg) if live else guide_label(cfg)
            return [(label, '✓' if label == current else '', label) for label in choices]
        if name in ('Tuners','Network','Logging'):
            return [(f.label, ('Custom' if getattr(c,f.key) else 'Default') if f.path
                     else f.display(c), f) for f in SECTIONS[name][1]
                    if f.key != 'event_consolidation_minutes' or c.recent_events_consolidation]
        if name == 'Advanced':
            values = self.session.summaries()
            return [(label,values[label],label) for label in ('Buffer Storage','Media Tools','Slate','Logging')]
        if name == 'Buffer Storage':
            rows = [('Storage','RAM' if c.use_ramdisk else 'Disk','storage'),
                    ('Buffer Size',BUFFER_SIZE.display(c),BUFFER_SIZE)]
            if not c.use_ramdisk: rows.append(('Path','Custom' if c.buffer_dir else 'Default',STORAGE_PATH))
            return rows
        if name == 'Media Tools':
            return [(label,'Custom' if getattr(c,f.key) else 'Automatic',f)
                    for label,f in zip(('FFmpeg','ffprobe'),TOOLS)]
        if name == 'Slate':
            return [(label,'✓' if bool(c.custom_slate_video)==custom else '',custom)
                    for label,custom in (('Default Slate',False),('Custom Slate',True))]
        if name == 'Source unavailable':
            return [(label,'',i) for i,label in enumerate(
                ('Try Again','Change Source','Continue Without Verification')
                + (('Enter Login Again',) if self._pending_source.live_source=='xtream' else ()))]
        if name == 'Discard changes?':
            return [('Keep editing','','keep'),('Quit without saving','','quit')]
        return []

    async def activate(self, index=None):
        if self.editor:
            await self.editor.apply(self.textbox.text)
            return
        if self.screen.name == 'Configuration Summary': await self.save(); return
        if self.screen.name == 'Setup Complete':
            self._launch_requested = self.initial
            self.app.exit(result=self.cfg); return
        rows = self.entries()
        index = self.screen.selected if index is None else index
        if not 0 <= index < len(rows): return
        self.screen.selected = index
        label, _, action = rows[index]
        name = self.screen.name
        if name == 'Discard changes?':
            if action == 'quit': self.app.exit(result=None)
            else: self.pop()
        elif name in ('Setup','Advanced'):
            self.push(action)
        elif name == 'Integration':
            if action in ('Source','Failover'): self.push(action)
            else: setattr(self.cfg,action,not getattr(self.cfg,action)); self.say()
        elif name == 'Failover':
            # Always allow access to Disable, even if the integration was just turned off.
            if self.cfg.failover_method != action:
                self.check_failover_access(action)
            self.push(label + ' Failover')
        elif name in ('XCstream Failover', 'Dispatcharr Failover'):
            method = 'native' if name == 'XCstream Failover' else 'dispatcharr'
            if action == 'toggle' and self.cfg.failover_method == method:
                self.session.candidate = replace(self.cfg, failover_method='')
                self.pop()
                return
            self.check_failover_access(method)
            if action == 'toggle':
                trial = replace(self.cfg, failover_method=method)
                if method == 'dispatcharr':
                    await self.verify_dispatcharr(trial)
                else:
                    failover.validate(trial)
                self.session.candidate = trial
                self.pop()
            elif method == 'dispatcharr':
                self.dispatch_editor(self.cfg, action)
            else:
                self._backup_index = action
                self._backup = (self.cfg.native_backups[action].copy()
                                if action < len(self.cfg.native_backups) else dict(pool='', limit=1))
                self.push('Backup')
        elif name == 'Backup':
            if action == 'source':
                self.push('Backup Source')
            elif action == 'remove':
                specs = self.cfg.native_backups.copy()
                specs.pop(self._backup_index)
                self.session.candidate = replace(self.cfg, native_backups=specs,
                    failover_method='' if not specs and self.cfg.failover_method=='native' else self.cfg.failover_method)
                self.pop()
            else:
                self.backup_editor(action, label)
        elif name in ('Source','Backup Source','Guide'):
            await self.select_source(action, live=name != 'Guide')
        elif name == 'Source unavailable':
            trial = self._pending_source
            if action == 0: await self.verify_lineup(trial, retry=True)
            elif action == 1: self._pending_source=None; self.pop()
            elif action == 3: self._pending_source=None; self.pop(); self.credential_editor(trial,0)
            else:
                self.session.verification[source_key(trial)] = 'Not Verified'
                self.pop(); await self.accept_source(trial)
        elif name == 'Buffer Storage' and action == 'storage':
            self.cfg.use_ramdisk = not self.cfg.use_ramdisk
            self.say()
        elif name == 'Media Tools':
            self.media_editor(replace(self.cfg), TOOLS.index(action))
        elif name == 'Slate':
            if not action: self.cfg.custom_slate_video=''; self.say()
            else:
                async def apply(raw):
                    trial,duration = await self.work('Validating Custom Slate...',lambda:self.session.custom_slate(raw.strip()))
                    self.session.candidate=trial; self.close_editor()
                    self.say(f'✓ Custom Slate validated: {Path(trial.custom_slate_video).name} ({duration:g}s)')
                self.edit(Editor('Custom Slate','File',self.cfg.custom_slate_video,apply,
                                 'Choose a video up to 10 seconds long.'))
        else:
            field = action
            if isinstance(getattr(self.cfg,field.key),bool):
                setattr(self.cfg,field.key,not getattr(self.cfg,field.key)); self.say()
            else:
                async def apply(raw):
                    trial=await self.work('Checking value...',lambda:self.session.field_edit(field,raw.strip()))
                    self.session.candidate=trial; self.close_editor()
                self.edit(Editor(field.label,field.label,self.field_current(field),apply,
                                 HELP.get(field.key,field.help),reset=True))

    def check_failover_access(self, method):
        current = self.cfg.failover_method
        if current == 'dispatcharr' and not failover.DISPATCHARR_AVAILABLE:
            current = ''
        if current and current != method:
            raise ValueError(f'Disable {FAILOVER_METHODS[current]} failover before configuring {FAILOVER_METHODS[method]}.')
        if method == 'dispatcharr' and not self.cfg.direct_enabled:
            raise ValueError('Enable Direct to use Dispatcharr.')
        if method == 'native' and not needs_lineup(self.cfg):
            raise ValueError('Enable M3U or HDHomeRun to use XCstream failover.')

    async def verify_dispatcharr(self, trial):
        api = DispatchAPI(trial.dispatcharr_url, trial.dispatcharr_token)
        await self.work('Checking Dispatcharr...', api.verify)

    def dispatch_editor(self, trial, key, previous=None):
        secret = key == 'dispatcharr_token'
        current = getattr(trial, key)
        async def apply(raw):
            value = raw or current
            if not value:
                raise ValueError('Enter an API token.' if secret else 'Enter a URL.')
            if not secret:
                failover.check_dispatch_url(value)
            candidate = replace(trial, **{key:value})
            if not (candidate.dispatcharr_url and candidate.dispatcharr_token):
                other = 'dispatcharr_url' if secret else 'dispatcharr_token'
                self.dispatch_editor(candidate, other, lambda:self.dispatch_editor(trial,key))
                return
            await self.verify_dispatcharr(candidate)
            if failover_status(self.cfg, 'dispatcharr') == 'Not Configured':
                candidate = replace(candidate, failover_method='dispatcharr')
            self.session.candidate = candidate
            self.close_editor()
            self.pop()
            self.say('✓ Dispatcharr verified.')
        self.edit(Editor('Dispatcharr Failover', 'API Token' if secret else 'URL',
                         current, apply, secret=secret, url=not secret, previous=previous))

    def stage_backup(self, spec):
        # An incomplete draft stays on this screen, never in the saved config.
        if spec['pool'] and (spec.get('playlist') or spec.get('xtream_server')):
            updated = self.cfg.native_backups.copy()
            i = self._backup_index
            updated[i:i+1] = [spec]
            trial = replace(self.cfg, native_backups=updated, failover_method='native')
            failover.validate(trial)
            self.session.candidate = (replace(self.cfg, native_backups=updated)
                                      if self.cfg.native_backups else trial)
        self._backup = spec
        self.close_editor()

    def backup_editor(self, key, label):
        current = self._backup[key]
        async def apply(raw):
            if key == 'pool':
                value = (raw or current).strip()
                failover.check_name(value, (s for i, s in enumerate(self.cfg.native_backups)
                                            if i != self._backup_index))
            else:
                value = Setting('limit', label, '', minimum=1).parse(raw, SimpleNamespace(limit=current))
            self.stage_backup(dict(self._backup, **{key: value}))
        help_text = ('Enter a unique name for the backup source.' if key == 'pool' else
                     'Maximum simultaneous connections to the backup provider.')
        self.edit(Editor('Backup', label, str(current), apply, help_text))

    def field_current(self, field):
        value=getattr(self.cfg,field.key)
        if field.path: return str(value) or ('Default' if field.key in ('buffer_dir','log_file') else 'Automatic')
        if field.key == 'upstream_user_agent': return field.display(self.cfg, editing=True)
        return field.display(self.cfg)

    async def select_source(self, selected, *, live):
        trial=replace(self._reconcile if self._reconcile is not None and not live else self.cfg)
        if self.screen.name == 'Backup Source':
            trial=failover.backup_config(self.cfg, self._backup)
        if live and selected=='Xtream Codes':
            trial.live_source='xtream'
            if self._typed and self.screen.name == 'Source':
                trial=replace(trial,**{key:getattr(self._typed,key) for key in ('xtream_server','xtream_username','xtream_password')})
            self.credential_editor(trial,0); return
        if not live and selected=='None':
            trial.epg_source='none'; trial.xtream_epg_enabled=False
            self.accept_guide(trial); return
        if not live and selected=='Xtream Codes':
            if await self.provider_guide(trial, refresh=True):
                trial.epg_source='xtream'; trial.xtream_epg_enabled=True; self.accept_guide(trial)
            else: self.say(self.guide_result(trial),True)
            return
        key='m3u_path' if live else 'xmltv_path'
        current=getattr(trial,key)
        if bool(is_url(current)) != (selected=='URL'): current=''
        async def apply(raw):
            try:
                result=await self.work('Checking source...' if live else 'Checking guide...',lambda:self.session.source_location(
                    trial,live=live,kind=selected,raw=raw.strip(),with_size=not live))
            except (ValueError, OSError) as exc:
                if selected != 'URL': raise
                self.say(verification_failure_message(exc, guide=not live), True)
                return
            if live: await self.verify_lineup(result)
            else:
                result, size = result
                self.close_editor(); self.accept_guide(result, size=size)
        self.edit(Editor(('Source ' if live else 'Guide ')+selected,selected,
                         current, apply,
                         'Channel playlist (M3U).' if live else 'TV guide (XMLTV).',url=selected=='URL'))

    def credential_editor(self, trial, index):
        key,label=(('xtream_server','Server URL'),('xtream_username','Username'),('xtream_password','Password'))[index]
        current=getattr(trial,key)
        async def apply(raw):
            result=self.session.credential(trial,key,raw)
            if index<2: self.credential_editor(result,index+1)
            else:
                validate_xtream(result)
                await self.verify_lineup(result)
        self.edit(Editor('Xtream Codes',label,current,apply,secret=key=='xtream_password',
                         previous=(lambda:self.credential_editor(trial,index-1)) if index else None,url=key=='xtream_server'))

    async def verify_lineup(self, trial, *, retry=False):
        backup = self.screen.name == 'Backup Source'
        try:
            if self.session.verify_source is None: raise ValueError('Verification unavailable')
            options = {'backup': True} if backup else {}
            size = await self.work('Checking source...',lambda:self.session.verify_source(trial, **options))
        except (ValueError,OSError) as exc:
            if backup:
                self.say(verification_failure_message(exc), True)
                return
            key = source_key(trial)
            if trial.live_source == 'xtream' or key != source_key(self.cfg) or key not in self.session.verification:
                self.session.verification[key]='Unavailable'
            self.close_editor()
            self._pending_source=trial
            if trial.live_source == 'xtream': self._typed=trial
            if not retry: self.push('Source unavailable')
            self.say(verification_failure_message(exc),True)
            return
        if backup:
            notice = failover.duplicate_notice(self.cfg, trial, self._backup_index)
            if isinstance(size, CatalogCheck):
                size, advisory, _ = size
                notice = ' '.join(filter(None, (notice, advisory)))
            self.stage_backup(dict(pool=self._backup['pool'], limit=self._backup['limit'],
                                   **failover.source_fields(trial)))
            self.pop()
            if not self._backup['pool']:
                notice = (notice + ' Enter a unique name for the backup source.').strip()
            notice = ' '.join(filter(None, (notice, self.source_advisory(trial, size))))
            self.say(notice or 'Source: Verified', bool(notice))
            return
        self.session.verification[source_key(trial)]='Verified'
        self.close_editor()
        if retry: self.pop()
        await self.accept_source(trial, playlist_size=size)

    def guide_result(self, trial):
        return self._guide_checks.get((trial.xtream_server,trial.xtream_username,trial.xtream_password))

    async def provider_guide(self, trial, *, refresh=False):
        key=(trial.xtream_server,trial.xtream_username,trial.xtream_password)
        if refresh or key not in self._guide_checks:
            try:
                if self.session.verify_guide is None: raise ValueError()
                size = await self.work('Checking guide...',lambda:self.session.verify_guide(
                    replace(trial,epg_source='xtream',xtream_epg_enabled=True)))
            except GuideVerificationError as exc: self._guide_checks[key]=str(exc)
            except (ValueError,OSError): self._guide_checks[key]='Guide: Unavailable. Verification failed.'
            else:
                self._guide_checks[key]=True
                self._guide_sizes[key]=size if isinstance(size, int) else 0
        return self._guide_checks[key] is True

    def large_guide_advisory(self, trial, size=None):
        if size is None:
            key = (trial.xtream_server, trial.xtream_username, trial.xtream_password)
            size = self._guide_sizes.get(key, 0) if self._guide_checks.get(key) is True else 0
        if size > LARGE_GUIDE_BYTES:
            return (f'Large guide detected ({size / 1048576:g} MiB). '
                    'Processing may impact performance on slower systems.')
        return ''

    async def accept_source(self, trial, *, playlist_size=None):
        self._pending_source=self._typed=None
        catalog_notice = primary_notice = ''
        if isinstance(playlist_size, CatalogCheck):
            playlist_size, catalog_notice, primary_notice = playlist_size
        automatic=(self.cfg.epg_source=='auto' and not self.cfg.xmltv_path and not self.cfg.xtream_epg_enabled)
        message='Source: '+source_status(trial,self.session.verification)
        advisory = ''
        guide_error = ''
        guide_size = 0
        guide_gone = ''
        if trial.live_source=='xtream' and automatic:
            # The intended automatic selection is independent of availability.
            # A failed/bypassed check must not silently convert it to None.
            trial.epg_source='xtream'; trial.xtream_epg_enabled=True
            if await self.provider_guide(trial):
                message+=' · Guide: Xtream Codes'
                advisory = self.large_guide_advisory(trial)
                key = (trial.xtream_server,trial.xtream_username,trial.xtream_password)
                guide_size = self._guide_sizes.get(key, 0)
            else:
                guide_error = self.guide_result(trial)
                message+=' · '+guide_error
        elif trial.live_source!='xtream' and guide_label(self.cfg)=='Xtream Codes':
            trial.epg_source='none'; trial.xtream_epg_enabled=False
            guide_gone = 'Guide is now None, because it came from the old source.'
        advisory = self.source_advisory(trial, playlist_size, guide_size) or advisory
        if advisory and guide_error: advisory += ' '+guide_error
        if catalog_notice:
            advisory = (f'Source: Verified · {catalog_notice}. ' + (advisory or guide_error)).strip()
        if primary_notice:
            advisory = ' '.join(filter(None, (primary_notice, advisory or guide_error)))
        duplicate = failover.duplicate_notice(self.cfg, trial)
        if duplicate:
            advisory = ' '.join(filter(None, (duplicate, advisory or guide_error)))
        if guide_gone: message, advisory = message+'. '+guide_gone, advisory and advisory+' '+guide_gone
        self.session.candidate=trial
        self.say(advisory or message, bool(advisory) or bool(guide_error) or source_status(trial,self.session.verification)!='Verified')

    @staticmethod
    def source_advisory(trial, size, guide_size=0):
        catalog = trial.live_source == 'xtream'
        if not isinstance(size, int) or size <= (LARGE_CATALOG_BYTES if catalog else LARGE_PLAYLIST_BYTES):
            return ''
        if catalog and guide_size > LARGE_GUIDE_BYTES:
            message = (f'Large catalog ({size / 1048576:g} MiB) and guide '
                       f'({guide_size / 1048576:g} MiB) detected.')
        else:
            label = 'provider catalog' if catalog else 'playlist'
            message = f'Large {label} detected ({size / 1048576:g} MiB).'
        return message + ' Processing may impact performance on slower systems.'

    def accept_guide(self, trial, *, size=None):
        self.session.candidate=trial
        if self._reconcile is not None:
            self._reconcile=None; self.pop()
        verified = size is not None or (guide_label(trial)=='Xtream Codes' and self.guide_result(trial) is True)
        advisory = self.large_guide_advisory(trial, size) if verified else ''
        self.say(advisory or ('Guide: Verified' if verified else 'Guide: '+guide_label(trial)), bool(advisory))

    def media_editor(self, trial, index):
        field=TOOLS[index]
        async def apply(raw):
            result=self.session.field_edit(field,raw.strip(),trial)
            # Both executables form a single transaction, including Automatic.
            if index==0:
                if result.ffmpeg_path and self.session.qualify_tool:
                    await self.work('Checking FFmpeg...',lambda:self.session.qualify_tool(result.ffmpeg_path,'ffmpeg'))
                self.media_editor(result,1)
            else:
                if bool(result.ffmpeg_path)!=bool(result.ffprobe_path):
                    raise ValueError('Supply both media tool paths, or clear both overrides for Automatic.')
                await self.work('Checking media tools...',lambda:self.session.media_pair(result))
                self.session.candidate=result; self._media_checked=True; self.close_editor()
                self.say('✓ FFmpeg found · ✓ ffprobe found · ✓ Media tools compatible')
        current=getattr(trial,field.key) or 'Automatic'
        self.edit(Editor('Media Tools',field.label,current,apply,HELP[field.key],reset=True,
                         previous=(lambda:self.media_editor(trial,0)) if index else None))

    async def forward(self):
        if not self.screen.guided: return
        name=self.screen.name
        if name=='Integration':
            if not any((self.cfg.standard_m3u_enabled,self.cfg.direct_enabled,self.cfg.hdhomerun_enabled)):
                self.say('Select at least one integration to continue.',True); return
            target='Source' if needs_lineup(self.cfg) and not self.session.source_ready() else 'Guide'
        elif name=='Source':
            if not self.session.source_ready(): self.say('Choose and configure a source.',True); return
            target='Guide'
        elif name=='Guide': target='Tuners'
        elif name in ('Tuners','Network'):
            for field in SECTIONS[name][1]: self.session.field_edit(field,'')
            if name=='Network' and self.cfg.proxy_port==self.cfg.dashboard_port:
                raise ValueError('Proxy and dashboard ports must be different')
            target='Network' if name=='Tuners' else 'Advanced'
        elif name=='Advanced': target='Configuration Summary'
        else: return
        self.push(target,guided=True)
        if target=='Advanced' and not self._media_checked:
            try:
                await self.work('Locating media tools...',lambda:self.session.tools(replace(self.cfg)))
            except (ValueError,OSError):
                self.say('Media tools are unavailable or incompatible. Select Media Tools to configure them.',True)
            else:
                self._media_checked=True
                # Discovery belongs to Media Tools, not the Advanced overview.
                self.say()

    async def save(self):
        trial=replace(self.cfg)
        await self.work('Validating configuration...',lambda:self.session.validate_save(trial))
        self.session.commit(trial)  # Existing atomic persistence, never in a worker.
        self.saved=True
        self.parents.clear()
        self.screen=Screen('Setup Complete')
        self.say()
        try:
            self.urls=list(self.endpoint_urls(trial)) if self.endpoint_urls else []
        except (ValueError,OSError):
            self.url_warning='Configuration saved. Connection URLs unavailable.'
        if not self.urls and not self.url_warning:
            self.url_warning='Connection URLs are unavailable in this environment.'
        if self.leaves: self.app.create_background_task(self.leave())

    async def leave(self, seconds=20):
        """Nothing is left to do here, so it goes on by itself. Any other key stays."""
        what='XCstream starts' if self.initial else 'Setup closes'
        for left in range(seconds,0,-1):
            if not self.leaves or self.screen.name!='Setup Complete': return
            self.say(f'{what} by itself in {left} seconds. Press any other key to stay here.')
            await asyncio.sleep(1)
        if self.leaves and self.screen.name=='Setup Complete': self.start(self.activate())

    def stay(self):
        if self.leaves and self.screen.name=='Setup Complete':
            self.leaves=False
            self.say()

    def bindings(self):
        keys=KeyBindings()
        browsing=Condition(lambda:self.editor is None and not self.busy and not self.too_small())
        editing=Condition(lambda:self.editor is not None and not self.busy and not self.too_small())
        @keys.add('up',filter=browsing)
        def up(_):
            self.stay()
            count=len(self.entries())
            if count: self.screen.selected=(self.screen.selected-1)%count
        @keys.add('down',filter=browsing)
        def down(_):
            self.stay()
            count=len(self.entries())
            if count: self.screen.selected=(self.screen.selected+1)%count
        @keys.add('enter',filter=browsing|editing)
        def enter(_): self.start(self.activate())
        @keys.add(' ',filter=browsing)
        def space(_):
            if self.screen.name not in ('Configuration Summary','Setup Complete'):
                if self.initial and self.screen.guided: self.start(self.forward())
        @keys.add('escape',eager=True)
        def escape(_): self.back()
        @keys.add('<any>',filter=Condition(lambda:self.leaves and self.screen.name=='Setup Complete'))
        def stay(_): self.stay()
        @keys.add('<sigint>')  # sent by a service manager; Ctrl+C is a key here
        @keys.add('c-c')
        def interrupt(_): self.app.exit(exception=KeyboardInterrupt())
        @keys.add('c-d',filter=browsing)
        def eof(_): self.request_quit()
        root=Condition(lambda:not self.initial and self.screen.name=='Setup') & browsing
        for key in ('s','S'):
            @keys.add(key,filter=root)
            def save(_): self.push('Configuration Summary')
        quit_root=Condition(lambda:not self.initial and self.screen.name=='Setup'
                            and self.editor is None and not self.busy)
        for key in ('q','Q'):
            @keys.add(key,filter=quit_root)
            def quit_(_): self.request_quit()
        numbered = browsing & Condition(lambda: bool(self.entries()))
        for digit in '123456789':
            @keys.add(digit,filter=numbered)
            def select(_,index=int(digit)-1): self.start(self.activate(index))
        return keys

    def header(self):
        width=self.outer_width()
        if width<30: return [('class:title','XCstream\n')]
        title=getattr(self, 'header_title', 'XCstream Initial Setup' if self.initial else 'XCstream Setup')
        version='v'+self.version
        content=clip(title,width-4-len(version)-1)
        line=content+' '*max(1,width-4-cells(content)-len(version))+version
        return [('class:border','╭'+'─'*(width-2)+'╮\n│ '),('class:title',line),
                ('class:border',' │\n╰'+'─'*(width-2)+'╯\n')]

    def body(self):
        width=self.content_width()
        if self.too_small():
            rows = 32 if self.screen.name == 'Setup Complete' and self.size()[0] < 70 else 24
            return [('class:warning',f'Resize terminal to at least 45 × {rows} to continue.')]
        out=[]
        def line(text='',role='normal'):
            out.extend([(f'class:{role}',safe_text(text)),('', '\n')])
        title=self.editor.title if self.editor else self.screen.name
        if title == 'Backup':
            title = self._backup['pool'] or 'Add Backup Source'
        elif title == 'Backup Source':
            title = 'Source'
        line(title.upper(),'heading'); line('─'*min(width,cells(title)),'border'); line()
        description=self.editor.help if self.editor else DESCRIPTIONS.get(self.screen.name,'')
        # Text entry and menu navigation instructions live only in the footer.
        if description:
            for part in textwrap.wrap(safe_text(description),width): line(part,'secondary')
            line()
        if self.editor:
            field=self.editor
            current='' if field.secret else field.current
            label=field.label+((' ['+clip(current,max(1,width-cells(field.label)-3))+']') if current else '')
            line(label)
            return out[:-1]  # Editor follows the label immediately, without a spare row.
        if self.screen.name=='Configuration Summary':
            for label,value in self.session.summary_rows(): line(f'{label:<17}{value}')
        elif self.screen.name=='Setup Complete':
            line('✓ Configuration saved.','success'); line()
            line('MEDIA SERVER URLS','heading')
            for label,url in self.urls:
                line(label+': '+url)
            if self.url_warning: line(self.url_warning,'warning')
            if self.restart_notice:
                line(); line('Changes apply on the next launch. No running instance was restarted.','secondary')
        else:
            entries=self.entries()
            self.screen.selected=min(self.screen.selected,max(0,len(entries)-1))
            longest=max((cells(row[0]) for row in entries),default=0)
            for index,(label,value,_) in enumerate(entries):
                spacing=' '*max(2,longest-cells(label)+2)
                text=clip(f'{index+1}  {label}{spacing}{value}',width)
                line(text,'selected' if index==self.screen.selected else ('current' if value=='✓' else 'normal'))
        return out

    def contextual_status(self):
        if self.message: return self.message, self.warning
        if self.screen.name == 'Integration' and not self.editor and not any((
                self.cfg.standard_m3u_enabled, self.cfg.direct_enabled, self.cfg.hdhomerun_enabled)):
            return ('Select at least one integration to continue.' if self.initial
                    else 'At least one integration must be enabled.'), True
        if not self.editor and self.screen.name == 'Configuration Summary':
            if needs_lineup(self.cfg) and live_label(self.cfg) == 'Not Configured':
                return 'Select a source for M3U or HDHomeRun integration.', True
            if (needs_lineup(self.cfg) and source_status(self.cfg,self.session.verification) != 'Verified'
                    and (self.initial or not same_source_configuration(self.cfg, self.session.original))):
                return 'Source: Not Verified. Channels may be unavailable.', True
            return '', False
        if not self.editor and self.screen.name == 'Guide':
            notices=[]
            if guide_label(self.cfg)=='Xtream Codes':
                key=(self.cfg.xtream_server,self.cfg.xtream_username,self.cfg.xtream_password)
                if not provider_guide_compatible(self.cfg):
                    notices.append('Select an Xtream Codes Source to use its Guide.')
                elif isinstance(self._guide_checks.get(key), str):
                    notices.append(self._guide_checks[key])
            if notices: return ' '.join(notices), True
        return '', False

    def status(self):
        if self.too_small(): return []
        message, warning = self.contextual_status()
        return [('class:warning' if warning else ('class:success' if message.startswith('✓') else 'class:secondary'),
                 '\n'.join(textwrap.wrap(safe_text(message),self.content_width())))]

    def status_height(self):
        if self.too_small(): return 1
        return max(1,len(textwrap.wrap(safe_text(self.contextual_status()[0]),self.content_width())))

    def footer_parts(self):
        if self.busy and self.check_cancel is not None and self.check_cancel.is_set(): return ['Canceling...']
        if self.too_small():
            return ['Q Quit'] if not self.initial and self.screen.name=='Setup' else [
                'Esc Exit' if self.initial and not self.parents and not self.editor else 'Esc Back']
        if self.busy: return ['Esc Cancel check']
        if self.editor:
            return ['Enter Apply']+(['- Default'] if self.editor.reset else [])+['Esc Back']
        if self.screen.name=='Configuration Summary': return ['Enter Save','Esc Back']
        if self.screen.name=='Setup Complete': return ['Enter Launch XCstream' if self.initial else 'Enter Exit']
        if self.screen.name=='Setup': return ['↑↓ Navigate','Enter Select','S Save','Q Quit']
        parts=['↑↓ Navigate','Enter Select']
        if self.screen.guided: parts.append('Space Continue')
        return parts+['Esc Exit' if self.initial and not self.parents else 'Esc Back']

    def footer_lines(self):
        width=max(12,self.content_width())
        lines=[]; current=''
        for part in self.footer_parts():
            joined=current+' · '+part if current else part
            if cells(joined)>width and current: lines.append(current); current=part
            else: current=joined
        if current: lines.append(current)
        return lines

    def footer_height(self): return len(self.footer_lines())+2

    def footer(self):
        return [('class:key','\n'.join(self.footer_lines()))]

    def footer_rule(self):
        return [('class:border','─'*self.outer_width())]

    def run(self):
        try:
            return self.app.run()
        except (KeyboardInterrupt,EOFError):
            if self.saved:
                # The launcher must not describe a saved configuration as cancelled.
                return None
            raise
        finally:
            self.textbox.text=''
            self.editor=None
            self.worker.shutdown(wait=False, cancel_futures=True)
