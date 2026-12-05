# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = [
    'dashboard.web_bridge', 'gui.window', 'core.tls', 'core.paths', 'core.runtime_setup',
    'core.live_screen', 'core.live_automation', 'core.skills_loader',
    'core.tasks.desktop', 'core.routines.desktop', 'core.whatsapp_call', 'core.telegram', 'comtypes', 'pycaw', 'pynvml', 'ddgs',
    'config', 'memory', 'memory.config_manager', 'memory.memory_manager',
    'pyautogui', 'pyperclip', 'pygetwindow', 'pyscreeze', 'pytweening',
    'pymsgbox', 'mouseinfo', 'pyrect', 'pywinauto', 'mss', 'psutil',
    'win32api', 'win32gui', 'win32con', 'win32ui', 'win32process', 'win32com', 'win32com.client', 'wmi', 'bs4', 'lxml', 'docx',
    'openpyxl', 'pptx', 'pdfplumber', 'PyPDF2', 'send2trash', 'win10toast', 'youtube_transcript_api', 'yt_dlp', 'playwright', 'cryptography', 'qrcode',
    'sounddevice', 'soundfile', 'miniaudio', 'google.genai',
    'PyQt6.QtWebEngineWidgets', 'PyQt6.QtWebChannel',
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
hiddenimports += collect_submodules('core.tasks')
hiddenimports += collect_submodules('core.routines')


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[('dashboard/web_dist', 'dashboard/web_dist'), ('dashboard/static', 'dashboard/static'), ('core/prompt.txt', 'core'), ('core/face_model.obj', 'core'), ('config/bcai.ico', 'config'), ('actions', 'actions'), ('plugins', 'plugins'), ('providers', 'providers'), ('agents', 'agents'), ('.agents/skills', '.agents/skills')],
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
    a.binaries,
    a.datas,
    [],
    exclude_binaries=False,
    name='BlackCyberAI',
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
    icon=['config/bcai.ico'],
)
