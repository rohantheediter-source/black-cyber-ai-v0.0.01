# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = [
    'dashboard.web_bridge', 'gui.window', 'core.tls',
    'core.tasks.desktop', 'core.routines.desktop', 'core.whatsapp_call', 'core.telegram', 'comtypes', 'pycaw', 'pynvml', 'ddgs',
    'config', 'memory', 'memory.config_manager', 'memory.memory_manager',
    'pyautogui', 'pyperclip', 'pygetwindow', 'pyscreeze', 'pytweening',
    'pymsgbox', 'mouseinfo', 'pyrect', 'pywinauto', 'mss', 'psutil',
    'win32api', 'win32gui', 'win32con', 'wmi', 'bs4', 'lxml', 'docx',
    'openpyxl', 'yt_dlp', 'playwright',
]
hiddenimports += collect_submodules('uvicorn')
hiddenimports += collect_submodules('fastapi')
hiddenimports += collect_submodules('starlette')
hiddenimports += collect_submodules('pydantic')
hiddenimports += collect_submodules('actions')
hiddenimports += collect_submodules('providers')
hiddenimports += collect_submodules('agents')
hiddenimports += collect_submodules('config')
hiddenimports += collect_submodules('pyautogui')
hiddenimports += collect_submodules('pygetwindow')
hiddenimports += collect_submodules('pyscreeze')
hiddenimports += collect_submodules('pywinauto')
hiddenimports += collect_submodules('mss')
hiddenimports += collect_submodules('PIL')
hiddenimports += collect_submodules('telethon')
hiddenimports += collect_submodules('core.telegram')


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[('dashboard/web_dist', 'dashboard/web_dist'), ('dashboard/static', 'dashboard/static'), ('core/prompt.txt', 'core'), ('core/face_model.obj', 'core'), ('config/bcai.ico', 'config'), ('actions', 'actions'), ('plugins', 'plugins'), ('providers', 'providers'), ('agents', 'agents')],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='BlackCyberAI',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['config/bcai.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='BlackCyberAI',
)
