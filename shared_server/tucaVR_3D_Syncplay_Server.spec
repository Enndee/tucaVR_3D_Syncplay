# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for tucaVR-3D-Syncplay-Server.exe (Windows GUI server)."""
from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_all

HERE = Path(SPECPATH).resolve()

sd_datas, sd_binaries, sd_hidden = collect_all('sounddevice')

# Conda keeps tcl/tk/ffi/openssl DLLs under <prefix>/Library/bin rather than DLLs/.
extra_binaries = []
conda_bin = Path(sys.prefix) / 'Library' / 'bin'
if conda_bin.is_dir():
    for dll in ('tcl86t.dll', 'tk86t.dll', 'ffi-8.dll', 'ffi-7.dll', 'ffi.dll',
                'zlib.dll', 'libcrypto-3-x64.dll', 'libssl-3-x64.dll'):
        p = conda_bin / dll
        if p.is_file():
            extra_binaries.append((str(p), '.'))

# Include every non-test local module in shared_server/ so lazy imports resolve.
local_modules = [
    p.stem
    for p in HERE.glob('*.py')
    if not p.name.startswith('test_') and p.name != 'gui.py'
]

a = Analysis(
    [str(HERE / 'gui.py')],
    pathex=[str(HERE)],
    binaries=[*sd_binaries, *extra_binaries],
    datas=sd_datas,
    hiddenimports=[
        *sd_hidden,
        *local_modules,
        'cffi',
        '_cffi_backend',
        'tkinter',
        'tkinter.ttk',
        'tkinter.filedialog',
        'tkinter.messagebox',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'matplotlib',
        'pandas',
        'scipy',
        'PIL',
        'openpyxl',
        'onnxruntime',
        'lxml',
        'pdfplumber',
        'pypdfium2',
        'requests',
        'azure',
        'cryptography',
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='tucaVR-3D-Syncplay-Server',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
