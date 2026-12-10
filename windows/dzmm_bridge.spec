# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: 把 dzmm-bridge GUI 打成单文件 EXE。

用法：
    pyinstaller dzmm_bridge.spec --noconfirm
产物： dist/dzmm-bridge.exe
"""
from PyInstaller.utils.hooks import collect_submodules

datas = []
hiddenimports = collect_submodules('tkinter')

a = Analysis(
    ['dzmm_bridge_gui.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'pandas', 'matplotlib', 'PIL', 'requests',
              'uvicorn', 'fastapi', 'httpx', 'openai'],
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
    name='dzmm-bridge',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,           # GUI 程序，无控制台窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)
