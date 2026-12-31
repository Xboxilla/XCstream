"""Startup update choices using the existing Setup application and renderer.

No installation, download or engine launch occurs here. The controller returns
an explicit decision to the future qualified transaction coordinator.
"""
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from xcstream.setup_tui import SetupApplication, Screen, clip
from xcstream.update_trust import VerifiedRelease

# Only populate after native updated-binary launch qualification. Source tests
# and CI CLI launches do not establish Gatekeeper or SmartScreen behavior.
QUALIFIED_PLATFORM_ADVISORIES = {}


class UpdateApplication(SetupApplication):
    header_title = 'XCstream Update'

    def __init__(self, installed, release, *, platform='', terminal_input=None, terminal_output=None):
        if not isinstance(release, VerifiedRelease):
            raise TypeError('Update presentation requires verified release metadata')
        self.release = release
        self.advisory = QUALIFIED_PLATFORM_ADVISORIES.get(platform, '')
        super().__init__(None, version=installed.removeprefix('v'),
                         terminal_input=terminal_input, terminal_output=terminal_output)
        self.screen = Screen('Software Update', selected=1)

    def too_small(self):
        columns, rows = self.size()
        needed = 24 + (3 + len(self.release.highlights) if self.release.highlights else 0)
        if self.advisory: needed += 3
        return columns < 45 or rows < needed

    def body(self):
        if self.too_small():
            return [('class:warning', 'Resize terminal to display the update choices.')]
        width = self.content_width()
        out = []
        def line(text='', style='normal'):
            out.append(('class:'+style, clip(text, width)+'\n'))
        line('SOFTWARE UPDATE', 'heading'); line('─'*22, 'border'); line()
        line('Current version      v'+self.version)
        out.extend([('class:normal', 'Available version    '),
                    ('class:warning', self.release.advertised.tag+'\n')])
        line()
        for index, label in enumerate(('Update and launch','Launch current version')):
            # Newline is outside the selected fragment: highlight text only.
            out.append(('class:selected' if self.screen.selected==index else 'class:normal',
                        clip(f'{index+1}  {label}', width)))
            out.append(('class:normal','\n'))
        if self.release.highlights:
            line(); line("WHAT'S NEW", 'heading'); line('─'*10, 'border')
            for text in self.release.highlights: line('• '+text)
        return out

    def contextual_status(self): return self.advisory, bool(self.advisory)

    def footer_parts(self): return ['↑↓ Navigate','Enter Select','Q Quit']

    def bindings(self):
        keys = KeyBindings()
        ready = Condition(lambda: not self.too_small())
        @keys.add('up', filter=ready)
        @keys.add('down', filter=ready)
        def move(_): self.screen.selected = 1-self.screen.selected
        @keys.add('enter', filter=ready)
        def choose(_): self.app.exit(result='update' if self.screen.selected==0 else 'current')
        for key in ('q','Q','c-c','c-d'):
            @keys.add(key)
            def quit(_): self.app.exit(result='quit')
        return keys
