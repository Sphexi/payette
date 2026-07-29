# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for Payette — a single-tenant Canadian payroll desktop application.

Builds a single-file windowed executable (payette.exe) from the PySide6/Qt application
entry point (src/payette/app:main). The app is fully synchronous, fully standalone, and
requires no server, browser, Docker, or network service.

**Build command (from repo root):**

    PowerShell: pyinstaller payette.spec --distpath dist --workpath build
    Bash:       pyinstaller payette.spec --distpath dist --workpath build

After a successful build, the output is at: dist/payette.exe

**To test the build (smoke launch on Windows):**

    .\\dist\\payette.exe

This launches a QMainWindow with the database **locked** (Session 15): the operator uses
File -> Open Database to unlock the encrypted vault (or set it up on first run). The window
is responsive; a clean shutdown path is wired (Ctrl+Q or the close button) that re-encrypts
and wipes the working copy on exit. The encrypted vault (payette.pdb) is stored **alongside
payette.exe**; a decrypted working copy lives under %LOCALAPPDATA%\\Payette\\open while
unlocked; CRA data, logs, and settings live under %APPDATA%\\Payette. The `cryptography` and
`argon2-cffi` runtime deps are bundled by their PyInstaller hooks. For CI/CD headless testing,
the window is not displayed — see the CI workflow for QT_QPA_PLATFORM=offscreen configuration.

**Design notes:**

- console=False: No console window (GUI-only).
- Single-file: All dependencies, assets, and the Python runtime are bundled into one exe.
- Hidden imports: PySide6 hooks handle Qt plugins automatically. No additional hidden
  imports are typically required unless additional modules are added that PyInstaller
  cannot detect (e.g. dynamically imported plugins).
- Datas: src/payette/assets/ is bundled — the offline Help pages (Session 19), the
  tax-form facsimile layouts, and the Session 28 icon set (src/payette/assets/icons/,
  the per-panel SVG glyphs + the brand app.svg/app.ico) are all picked up
  automatically by the assets mapping below.
- Icon: the EXE file icon is set from assets/icons/app.ico (Session 28).
- Excludes: dev tools (tools/), test harnesses (pytest, mypy, ruff), and any test-only
  packages are explicitly excluded to keep the exe lean.
- No cra_data bundling: CRA CSV data files are downloaded at runtime by the operator and
  stored under %APPDATA%\\Payette\\cra_data. They are never bundled into the exe.
- PyInstaller hooks: PySide6 hooks are automatically used if installed (pip list |
  grep -i pyinstaller); no manual hook override is needed for a standard PySide6 app.
"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

# The "a" object is a PyInstaller Analysis.
a = Analysis(
    # Entry point: src/payette/app.py, function main().
    ["src/payette/app.py"],
    # Search path: include src/ so payette package is resolved.
    pathex=[str(Path("src").resolve())],
    # No binary dependencies listed; PySide6 hooks handle Qt libraries.
    binaries=[],
    # Datas bundled into the exe:
    #  - src/payette/assets/ : vendored assets, including the offline Help pages
    #    (Session 19) rendered by the in-app Help window, plus fonts/icons.
    #  - copy_metadata("payette") : the package's .dist-info, so
    #    importlib.metadata.version("payette") resolves the About-dialog version
    #    inside the frozen exe (the single source of truth for the version).
    datas=[
        ("src/payette/assets", "payette/assets"),
        *copy_metadata("payette"),
    ],
    # Hidden imports: PySide6 and reportlab are handled by their hooks. openpyxl is
    # the one report-export runtime dependency (Session 18 XLSX writer) that must be
    # declared explicitly so PyInstaller bundles it and its lazily-imported writer
    # submodules into the exe.
    hiddenimports=["openpyxl"],
    # Exclude dev/test packages to keep the exe lean.
    excludedimports=[
        "pytest",
        "mypy",
        "ruff",
        "setuptools",
        "pip",
        "wheel",
    ],
    # Standard runtime settings for a GUI app.
    hookspath=[],
    hooksconfig={},
    # Qt library collection: PySide6 hook auto-collects plugins.
    runtime_hooks=[],
    noarchive=False,
)

# The "pyz" object bundles Python bytecode.
pyz = PYZ(a.pure, a.zipped_data, cipher=None)

# The "exe" object is the final executable.
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="payette",
    # Windows executable file icon (Session 28): the multi-resolution app.ico
    # generated from assets/icons/app.svg (see tools/gen_app_icon.py). This is the
    # icon Explorer / the taskbar show for payette.exe itself.
    icon="src/payette/assets/icons/app.ico",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    # console=False: No console window (GUI app only).
    console=False,
    # Windowed: True for GUI, False for console. Matches console=False.
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# The "coll" object is the collection (no longer used for single-file, kept for reference).
# coll = COLLECT(...)
