# PyInstaller recipe for CleanCut.exe (run from the repo root: pyinstaller windows/CleanCut.spec)
import os
from PyInstaller.utils.hooks import collect_submodules

root = os.path.abspath(".")
a = Analysis(
    [os.path.join(root, "windows", "cleancut_win.py")],
    pathex=[root, os.path.join(root, "windows")],
    hiddenimports=["mute_profanity_v3_fixed", "movie_muter_ui", "cleancut_ocr_win", "tkinter",
                   "tkinter.filedialog"] + collect_submodules("winrt"),
    excludes=["matplotlib", "numpy", "PIL"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [("X utf8_mode=1", None, "OPTION")],
    exclude_binaries=True, name="CleanCut", console=False,
    icon=os.path.join(root, "windows", "art", "cleancut.ico"),
    version=None,
)
coll = COLLECT(exe, a.binaries, a.datas, name="CleanCut")
