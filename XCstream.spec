# Linux uses a single-process folder bundle: no onefile parent signal relay.
# FFmpeg/ffprobe remain adjacent external installation tools on every platform.
import os
import platform
from PyInstaller.utils.hooks import collect_data_files, copy_metadata
update_data = collect_data_files('certifi') + copy_metadata('tuf') + copy_metadata('securesystemslib')
a = Analysis(['xcstream_main.py'], pathex=['.'], binaries=[], datas=update_data,
             hiddenimports=['psutil', 'prompt_toolkit', 'wcwidth'], hookspath=[], hooksconfig={},
             runtime_hooks=[], excludes=[], noarchive=False, optimize=0)
pyz = PYZ(a.pure)
folder = platform.system() == 'Linux'
exe = EXE(pyz, a.scripts, [] if folder else a.binaries, [] if folder else a.datas, [],
          exclude_binaries=folder,
          name=os.environ.get('XCSTREAM_BUILD_NAME', 'XCstream'),
          debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
          runtime_tmpdir=None, console=True, disable_windowed_traceback=False,
          argv_emulation=False,
          target_arch=platform.machine() if platform.system() == 'Darwin' else None,
          codesign_identity=None, entitlements_file=None)
if folder:
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False,
                   name=os.environ.get('XCSTREAM_BUILD_NAME', 'XCstream'))
