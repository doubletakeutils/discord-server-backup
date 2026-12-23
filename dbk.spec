# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Discord Server Backup Tool.

Build with:  pyinstaller dbk.spec
Or use:      .\build-gui.ps1  (recommended — handles deps, icon, version)
"""

a = Analysis(
    ['gui.py'],
    pathex=['.'],
    binaries=[
        ('.venv/Lib/site-packages/audioop/_audioop.pyd', 'audioop'),
    ],
    datas=[('viewer.html', '.'), ('assets', 'assets')],
    hiddenimports=['backup', 'restore', 'compare', 'audioop'],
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
