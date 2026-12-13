# PyInstaller spec: one-folder build. Chromium is copied next to the exe afterwards (see build workflow).
# Build: pyinstaller packaging/workday_scanner.spec --noconfirm
from PyInstaller.utils.hooks import collect_data_files

block_cipher = None
root = SPECPATH + "/.."

a = Analysis(
    [root + "/packaging/launcher.py"],
    pathex=[root],
    datas=collect_data_files("playwright"),  # the Node driver Playwright talks to
    hiddenimports=["workday_scanner.gui.main_window"],
    excludes=["tkinter", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.Qt3DCore",
              "PySide6.QtMultimedia", "PySide6.QtQuick", "PySide6.QtQml", "PySide6.QtPdf"],
    cipher=block_cipher,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="WorkdayScanner",
    console=False,
    icon=None,
)
coll = COLLECT(exe, a.binaries, a.zipfiles, a.datas, strip=False, upx=False, name="WorkdayScanner")
