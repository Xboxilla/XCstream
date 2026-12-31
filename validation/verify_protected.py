"""Check the protected source baseline offline: python3.14 -I -B validation/verify_protected.py

Does not import the application, access Git, or execute any inspected code.
Use the checker and manifest from a trusted baseline, not a proposed edit.
"""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / 'protected-v0100.json'
ENTRY = 'xcstream_main.py'
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def digest(node):
    return hashlib.sha256(ast.dump(node, include_attributes=False,
                                   show_empty=True).encode()).hexdigest()


def fingerprint(source):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (*DEFS, ast.Module)) and ast.get_docstring(node, clean=False) is not None:
            del node.body[0]
    # The complete tree also covers constants, decorators, import order, default
    # values, module-level code and nested definitions outside a direct body.
    result = {'<module>': digest(tree)}
    def record(parent, prefix):
        for item in ast.iter_child_nodes(parent):
            if isinstance(item, DEFS):
                key = prefix + item.name
                i = 1
                while key in result:
                    i += 1
                    key = f'{prefix}{item.name}#{i}'
                result[key] = digest(item)
                record(item, key + '.')
            else:
                record(item, prefix)
    record(tree, '')
    return result


def inventory(root):
    package = root / 'xcstream'
    paths = [root / ENTRY, root / "XCstream_v0.9.13-beta.py", *sorted(package.rglob('*.py'))]
    if package.is_symlink() or any(p.is_symlink() for p in package.rglob('*')
                                   if p.is_dir() or p.suffix == '.py'):
        raise ValueError('unexpected linked production path')
    files = {}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError('missing or linked module: ' + path.name)
        files[path.relative_to(root).as_posix()] = fingerprint(path.read_bytes())
    return {'format': 1, 'python': 'CPython 3.14', 'files': files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=HERE.parent)
    args = parser.parse_args()
    if sys.implementation.name != 'cpython' or sys.version_info[:2] != (3, 14):
        parser.error('requires CPython 3.14; do not regenerate for a different AST version')
    try:
        expected = json.loads(MANIFEST.read_bytes())
        actual = inventory(args.root.resolve())
    except (OSError, SyntaxError, ValueError) as exc:
        print('FAIL:', type(exc).__name__, getattr(exc, 'filename', '') or '', file=sys.stderr)
        return 1
    if actual != expected:
        for path in sorted(expected['files'].keys() | actual['files'].keys()):
            old = expected['files'].get(path, {})
            new = actual['files'].get(path, {})
            for key in sorted(old.keys() | new.keys()):
                if old.get(key) != new.get(key):
                    print(f'FAIL: {path}: {key}')
        print('FAIL: protected manifest mismatch')
        return 1
    files = actual['files']
    print(f'PASS: {len(files)} module trees; {sum(len(v)-1 for v in files.values())} named definitions')
    return 0


if __name__ == '__main__':
    sys.exit(main())
