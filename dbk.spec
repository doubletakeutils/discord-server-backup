# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Discord Server Backup Tool.

Build with:  pyinstaller dbk.spec
Or use:      .\build-gui.ps1  (recommended — handles deps, icon, version)

Built with Python 3.12 — audioop is in the standard library, no external
binary dependency needed. For Python 3.13+ source builds, install audioop-lts.
"""

a = Analysis(
    ['gui.py'],
    pathex=['.'],
    binaries=[],
    datas=[('viewer.html', '.'), ('assets', 'assets')],
    hiddenimports=['backup', 'restore', 'compare', 'wipe', 'verify', 'encrypt', 'schedule'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['pytest', 'tkinter.test'],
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
    name='DiscordServerBackupTool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['assets/app.ico'],
)
