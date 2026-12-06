# -*- mode: python ; coding: utf-8 -*-
"""Package the desktop entry point and the single-file Vite build for Windows x64."""

import os
import platform
import struct
import sys
from pathlib import Path

annotation_dir = Path(SPECPATH).resolve()
project = annotation_dir.parent
frontend = annotation_dir / "GUI" / "dist" / "index.html"
if sys.platform != "win32" or struct.calcsize("P") != 8 or platform.machine().upper() not in ("AMD64", "X86_64"):
    raise SystemExit("Build TwitterAnnotator.exe using 64-bit x64 Python on Windows.")
if not frontend.is_file():
    raise SystemExit("Run npm run build in annotation/GUI before packaging TwitterAnnotator.exe.")

# A Conda-based venv stores Python's DLLs in its base environment. Prefer those
# over same-named libraries from Git or unrelated programs on the build PATH.
base_dlls = Path(sys.base_prefix) / "Library" / "bin"
old_path = os.environ.get("PATH", "")
if base_dlls.is_dir():
    os.environ["PATH"] = os.pathsep.join((str(base_dlls), old_path))
try:
    # PyWebView's and pythonnet's hooks collect their native libraries and JS.
    analysis = Analysis(
        [str(annotation_dir / "__main__.py")],
        pathex=[str(project)],
        datas=[(str(frontend), "annotation/GUI/dist")],
        hiddenimports=["webview.platforms.winforms", "webview.platforms.edgechromium"],
        excludes=["tkinter", "unittest"],
    )
finally:
    os.environ["PATH"] = old_path
pyz = PYZ(analysis.pure)
exe = EXE(pyz, analysis.scripts, analysis.binaries, analysis.datas, [], name="TwitterAnnotator",
          console=False, strip=False, upx=False)
