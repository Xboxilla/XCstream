"""Small line-oriented setup renderer; standard library only, no terminal takeover."""
import os
import re
import shutil
import sys
import threading
import unicodedata
from xcstream.terminal import TerminalProtection

ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')


def cells(text):
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1
               for c in ANSI.sub('', text))


class SetupView:
    def __init__(self, output, input_fn, palette, *, columns=None, unicode=None):
        self.output, self.input_fn, self.palette = output, input_fn, palette
        self.width = max(1, columns if columns is not None else shutil.get_terminal_size((80, 24)).columns - 1)
        self.banner_width = min(100, self.width)
        self.label_width = min(40, max(12, self.width // 2))
        self._review_breaks = None
        if unicode is None:
            try:
                '╭─╮│╰╯✓›'.encode(sys.stdout.encoding or 'ascii')
                unicode = sys.stdout.isatty() and os.environ.get('TERM') != 'dumb'
            except (UnicodeError, LookupError): unicode = False
        self.unicode = unicode
        self.color = sys.stdout.isatty() and os.environ.get('TERM') != 'dumb' and 'NO_COLOR' not in os.environ
        if input_fn is input and sys.stdin.isatty() and os.name != 'nt':
            # Standard-library GNU readline/libedit owns editing, not a second UI.
            try:
                import readline
                # Importing libedit can restore its cached startup attributes.
                # Keep the outer application's original snapshot authoritative.
                TerminalProtection().enable()
                readline.set_auto_history(False)  # Do not retain private paths.
                if 'libedit' in (readline.__doc__ or ''):
                    # libedit's editing mode otherwise reinstates its built-in
                    # suspend key. Configure this process only, never .editrc.
                    import termios
                    controls = ('susp', 'dsusp', 'quit', 'eof', 'status', 'discard', 'reprint')
                    disabled = ' '.join('-' + key for key in controls if hasattr(termios, 'V' + key.upper()))
                    readline.parse_and_bind('setty -d -ixon -ixoff ' + disabled)
                    readline.parse_and_bind('bind ^D ed-delete-next-char')
                    for key, command in ((r'\e[D', 'ed-prev-char'), (r'\e[C', 'ed-next-char'),
                                         (r'\e[H', 'ed-move-to-beg'), (r'\e[F', 'ed-move-to-end'),
                                         (r'\e[3~', 'ed-delete-next-char')):
                        readline.parse_and_bind(f'bind "{key}" {command}')
                else:
                    # GNU readline supports this hook after terminal preparation.
                    readline.set_pre_input_hook(lambda: TerminalProtection().enable())
                    readline.parse_and_bind('"\\C-d": delete-char')
            except ImportError: pass  # Native console/input remains a usable fallback.

    def safe(self, text):
        if self.unicode: return text
        return text.translate(str.maketrans({'✓': '+', '›': '>', '—': '-', '·': '/', '•': '/', '…': '~', '→': '>'}))

    def style(self, text, role):
        return self.palette.get(role, '') + text + self.palette.get('reset', '') if self.color else text

    def fit(self, text, width=None):
        text = self.safe(str(text)); width = self.width if width is None else max(0, width)
        if cells(text) <= width: return text
        suffix = '…' if self.unicode else '~'
        used, result = 0, []
        for token in re.findall(r'\x1b\[[0-?]*[ -/]*[@-~]|[^\x1b]', text):
            size = 0 if ANSI.fullmatch(token) else cells(token)
            if used + size > max(0, width - 1): break
            used += size; result.append(token)
        return ''.join(result) + (suffix if width else '') + (self.palette.get('reset', '') if self.color else '')

    def emit(self, text=''):
        self.output(self.fit(text))

    def result(self, text, role='notice'):
        # Confirmation/error details may wrap naturally, but must never be lost.
        self.output(self.style(self.safe(str(text)), role))

    def path(self, value, width=None):
        """Presentation only: retain the filename and as much useful tail as fits."""
        shown = str(value)
        home = os.path.expanduser('~')
        if shown.startswith((home + '/', home + '\\')): shown = '~' + shown[len(home):]
        width = self.width if width is None else max(0, width)
        if cells(shown) <= width: return shown
        separator = '\\' if '\\' in shown and '/' not in shown else '/'
        parts = shown.split(separator)
        prefix = ('~' if shown.startswith('~') else parts[0]) + separator
        marker = '…' if self.unicode else '~'
        for start in range(1, len(parts)):
            abbreviated = prefix + marker + separator + separator.join(parts[start:])
            if cells(abbreviated) <= width: return abbreviated
        return self.fit(parts[-1], width)

    def text(self, text, role='notice'):
        # Wrap prose at words; preserve long individual tokens for natural wrapping.
        for paragraph in str(text).split('\n'):
            if ANSI.search(paragraph): self.result(paragraph, ''); continue
            line = ''
            for word in self.safe(paragraph).split():
                if line and cells(line + ' ' + word) > self.width:
                    self.result(line, role); line = ''
                line = (line + ' ' if line else '') + word
            self.result(line, role)

    def heading(self, title):
        if self._review_breaks is not None:
            self._review_breaks.append(self._review_length())
        self.emit()
        self.emit(self.style(title, 'heading'))
        self.emit(self.style(('─' if self.unicode else '-') * min(self.width, cells(title)), 'notice'))
        self.emit()

    def row(self, label, value='', key='', *, label_width=None):
        prefix = f'{key}  ' if key else ''
        label_width = min(cells(label) if label_width is None else label_width,
                          max(1, self.width - cells(prefix) - 4))
        label = self.fit(label, label_width)
        self.emit((self.style(prefix, 'heading') if prefix else '') + self.style(label, 'value') + ' ' * max(1, label_width - cells(label) + 2)
                  + self.style(str(value), 'value'))

    def choice(self, key, label):
        self.emit(self.style(key, 'heading') + '  ' + self.style(label, 'value'))

    def header(self, path, version, *, title='XCstream Setup'):
        width = self.banner_width
        if width < 25:
            self.emit(self.style(title, 'title')); return
        left, right, vertical, line = ('╭', '╮', '│', '─') if self.unicode else ('+', '+', '|', '-')
        inner = width - 4
        self.emit(self.style(left + line * (width - 2) + right, 'banner'))
        version = 'v' + version
        content = title + ' ' * max(1, inner - cells(title) - cells(version)) + version
        content = self.fit(content, inner)
        self.emit(vertical + ' ' + self.style(content, 'title') + ' ' * (inner - cells(content)) + ' ' + vertical)
        self.emit(self.style(('╰' if self.unicode else '+') + line * (width - 2) + ('╯' if self.unicode else '+'), 'banner'))

    # Set once an interrupted prompt had to abandon its editor thread (see _edit_line).
    _editor_abandoned = False

    def _edit_line(self, rendered):
        """Run the POSIX editor (GNU readline / libedit) on a helper thread.

        CPython only runs Python-level signal handlers on the main thread, and its
        readline wrapper only notices a pending SIGINT when select() in its own loop
        returns EINTR.  A SIGINT whose C-level handler runs anywhere else in the editor
        (between keystrokes, in readline's typeahead read, inside a Python hook) is
        recorded but never serviced until input() returns, so Ctrl-C can be lost.
        Keeping the main thread in ordinary Python code (a short timed wait) lets the
        pending handler, and therefore KeyboardInterrupt, run at once.  The editor's
        behaviour is unchanged; only the thread it runs on differs.
        """
        if SetupView._editor_abandoned:
            raise KeyboardInterrupt  # The editor of an interrupted prompt still owns stdin.
        outcome = {}
        finished = threading.Event()

        def edit():
            try:
                outcome['line'] = self.input_fn(rendered)
            except BaseException as exc:  # re-raised on the caller's thread (e.g. EOFError)
                outcome['error'] = exc
            finally:
                finished.set()

        worker = threading.Thread(target=edit, name='xcstream-setup-input', daemon=True)
        worker.start()
        try:
            while not finished.wait(0.05):
                pass  # Pending signal handlers run here, on the main thread.
        except BaseException:
            if not finished.is_set():
                SetupView._editor_abandoned = True
            raise
        worker.join()
        if 'error' in outcome:
            raise outcome['error']
        return outcome['line']

    def prompt(self, label):
        marker = ' › ' if self.unicode else ' > '
        text = self.fit(label.rstrip(': '), max(0, self.width - cells(marker)))
        match = re.fullmatch(r'(.*?\[)(.*)(\].*)', text)
        if match:
            rendered = self.style(match[1], 'heading') + self.style(match[2], 'value') + self.style(match[3] + marker, 'heading')
        else: rendered = self.style(text + marker, 'heading')
        if self.input_fn is input and self.color and os.name != 'nt':
            # Readline/libedit must not count ANSI bytes as cursor columns.
            rendered = ANSI.sub(lambda m: '\001' + m[0] + '\002', rendered)
        return self.read_line(rendered)

    def read_line(self, rendered):
        """Read an already-rendered Setup prompt without changing its text."""
        if self.input_fn is input and sys.stdin.isatty() and os.name != 'nt':
            import termios
            fd = sys.stdin.fileno()
            original = termios.tcgetattr(fd)
            try:
                return self._edit_line(rendered)
            finally:
                # Return to the protected runtime state, even on cancellation.
                # The outer TerminalProtection owns restoration of the user's
                # original state when XCstream exits.
                termios.tcsetattr(fd, termios.TCSANOW, original)
        return self.input_fn(rendered)

    def _review_continue(self):
        prompt = self.style(self.safe('Enter/Space continue · Q return'), 'notice')
        if self.input_fn is not input:
            return self.input_fn(prompt).strip().lower() != 'q'
        # One-key paging only, with terminal mode restored even on Ctrl-C.
        if os.name == 'nt':
            import msvcrt
            self.output(prompt)
            while True:
                key = msvcrt.getwch()
                if key == '\x03': raise KeyboardInterrupt
                if key.lower() in ('q', '\x04'): return False
                if key in ('\r', '\n', ' '): return True
        else:
            import termios
            import tty
            fd = sys.stdin.fileno(); original = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd)
                self.output(prompt)
                while True:
                    key = os.read(fd, 1)
                    if key.lower() in (b'q', b'\x04', b''): return False
                    if key in (b'\r', b'\n', b' '): return True
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, original)

    def review(self, render):
        """Page complete Review sections only; other setup output is unchanged."""
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            render(); return
        lines, breaks = [], []
        output = self.output
        self.output = lines.append
        self._review_breaks = breaks
        self._review_length = lambda: len(lines)
        try: render()
        finally:
            self.output = output
            self._review_breaks = None
            del self._review_length
        size = shutil.get_terminal_size((80, 24))
        columns, budget = max(1, size.columns), max(1, size.lines - 2)
        def rows(block):
            return sum(max(1, (cells(part) + columns - 1) // columns)
                       for line in block for part in line.split('\n'))
        if rows(lines) <= budget:
            for line in lines: output(line)
            return
        boundaries = sorted(set([0, *breaks, len(lines)]))
        used = 0
        for begin, end in zip(boundaries, boundaries[1:]):
            section = lines[begin:end]; needed = rows(section)
            # An individually over-height section is printed whole, never split.
            if used and used + needed > budget:
                if not self._review_continue(): return
                size = shutil.get_terminal_size((80, 24))
                columns, budget = max(1, size.columns), max(1, size.lines - 2)
                needed = rows(section); used = 0
            for line in section: output(line)
            used += needed
        # Keep the final page readable before the unchanged menu is reprinted.
        self._review_continue()
