"""Interactive terminal protection; no media-process or recovery authority.

POSIX keyboard-generated controls are disabled in terminal attributes rather
than installing ignored signal dispositions that children could inherit.
External service signals, including SIGTERM, retain their existing behavior.
"""
import copy
import os
import sys


class TerminalProtection:
    def __init__(self, stream=None):
        self.stream = sys.stdin if stream is None else stream
        self.saved = None
        self.fd = None
        self.console = None
        self.control_handler = None

    def enable(self):
        if self.saved is not None or not self.stream.isatty():
            return
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.GetStdHandle.restype = wintypes.HANDLE
            kernel.GetStdHandle.argtypes = [wintypes.DWORD]
            kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
            kernel.SetConsoleCtrlHandler.argtypes = [handler_type, wintypes.BOOL]
            handle = kernel.GetStdHandle(-10)
            mode = wintypes.DWORD()
            if kernel.GetConsoleMode(handle, ctypes.byref(mode)):
                # Keep processed input (Ctrl+C); prevent selection/QuickEdit
                # from freezing console output. No child signal policy changes.
                if kernel.SetConsoleMode(handle, (mode.value | 0x80) & ~0x40):
                    self.console = kernel, handle
                    self.saved = mode.value
                    # Handle keyboard Ctrl+Break only. Ctrl+C and service/close
                    # events retain existing handlers; callbacks aren't inherited
                    # by child processes like ignored Ctrl+C dispositions are.
                    handler = handler_type(lambda event: event == 1)
                    if kernel.SetConsoleCtrlHandler(handler, True):
                        self.control_handler = handler
            return
        import termios
        try:
            fd = self.stream.fileno()
            original = termios.tcgetattr(fd)
            protected = copy.deepcopy(original)
            protected[0] &= ~(termios.IXON | termios.IXOFF | getattr(termios, 'IXANY', 0))
            disabled = os.fpathconf(fd, 'PC_VDISABLE')
            for name in ('VQUIT', 'VSUSP', 'VDSUSP', 'VSTATUS', 'VDISCARD', 'VREPRINT', 'VEOF'):
                index = getattr(termios, name, None)
                if index is not None:
                    protected[6][index] = bytes([disabled])
            termios.tcsetattr(fd, termios.TCSANOW, protected)
            self.fd, self.saved = fd, original
        except (OSError, ValueError, termios.error):
            return  # Nonstandard terminal; never affect headless startup.

    def restore(self):
        if self.saved is None:
            return
        try:
            if self.console is not None:
                kernel, handle = self.console
                if self.control_handler is not None:
                    kernel.SetConsoleCtrlHandler(self.control_handler, False)
                    self.control_handler = None
                kernel.SetConsoleMode(handle, self.saved)
            else:
                import termios
                try:
                    termios.tcsetattr(self.fd, termios.TCSANOW, self.saved)
                except termios.error:
                    pass
        except (OSError, ValueError):
            pass
        finally:
            self.saved = None
