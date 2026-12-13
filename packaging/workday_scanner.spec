# PyInstaller spec: one-folder build. The built-in browser is Qt WebEngine (Chromium), which PyInstaller's
# PySide6 hooks bundle (QtWebEngineProcess.exe + resources). Playwright is only used by the CLI.
# Build: pyinstaller packaging/workday_scanner.spec --noconfirm
block_cipher = None
root = SPECPATH + "/.."

a = Analysis(
    [root + "/packaging/launcher.py"],
    pathex=[root],
    hiddenimports=["workday_scanner.gui.main_window", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore"],
    excludes=["tkinter", "playwright", "PySide6.Qt3DCore", "PySide6.QtMultimedia", "PySide6.QtPdfWidgets"],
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
