"""Single local-path input normalization; never shell syntax execution."""
import os
from pathlib import Path


def path_text(value, *, windows=None, exists=None):
    windows = os.name == 'nt' if windows is None else windows
    exists = (lambda text: Path(text).expanduser().exists()) if exists is None else exists
    # A legal literal filename always wins over drag/drop convenience syntax.
    try:
        if exists(value): return value
    except (OSError, RuntimeError, ValueError): pass
    if windows:
        return value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'" else value
    result, quote, index = [], None, 0
    while index < len(value):
        char = value[index]
        if char in "\"'" and quote in (None, char):
            quote = None if quote else char
        elif char == '\\' and quote != "'" and index + 1 < len(value) and (
                value[index+1].isspace() or value[index+1] in "\\\"'"):
            index += 1; result.append(value[index])
        else: result.append(char)
        index += 1
    if quote: raise ValueError('Unclosed path quote. Enter one file or directory.')
    return ''.join(result)


def setup_path(value):
    try:
        return Path(path_text(str(value))).expanduser().resolve()
    except (RuntimeError, OSError, ValueError, TypeError):
        raise ValueError('Invalid file path. Use an absolute path or ~/ for your home directory.') from None
