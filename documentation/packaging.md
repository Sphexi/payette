# Payette — Packaging & Installer Guide

How to build `payette.exe`, where the app stores its data, how an operator installs and runs
it, and how to back up the payroll data. This is a **native Windows desktop application** —
there is no server, installer service, browser, or network component. "Installing" Payette means
placing one executable somewhere the operator can run it.

> Audience: whoever builds and distributes the executable. For day-to-day payroll use see the
> [Operator Guide](operator-guide.md). For project architecture see [`../README.md`](../README.md).

---

## 1. What gets built

| Item | Value |
|---|---|
| Output | A single windowed executable, `dist/payette.exe` |
| Toolchain | [PyInstaller](https://pyinstaller.org/) driven by [`../payette.spec`](../payette.spec) |
| Entry point | `src/payette/app.py` → `main()` (builds the `QApplication`, runs the event loop) |
| Runtime bundled | The Python 3.12 runtime, PySide6/Qt, and all pure-Python dependencies |
| Console window | None (`console=False` — GUI only) |
| Size | ~70 MB (single-file; the Qt libraries dominate) |

**Not bundled:** CRA rate data (Crown copyright — downloaded at runtime into `%APPDATA%`), the
operator's encrypted data vault, logs, dev tools under `tools/`, and the test suite. See
[`../payette.spec`](../payette.spec) for the exact `datas`/`excludedimports`.

**Icons:** the vendored icon set lives under `src/payette/assets/icons/` and bundles
automatically with the rest of `assets/`. The per-panel title-bar glyphs and the brand mark are
**SVG** (rendered at runtime via `QtSvg`, kept crisp at any DPI); `app.svg` is also the source of
`app.ico`, the multi-resolution Windows **file icon** wired to `EXE(icon=...)` in the spec.
Regenerate `app.ico` after editing `app.svg` with `python tools/gen_app_icon.py` (a dev-only tool;
no new runtime dependency), then commit the refreshed `app.ico`.

---

## 2. Build prerequisites

- **Windows** (the shipped target; the executable is Windows-only).
- **Python 3.12+** on `PATH`.
- A project virtual environment with dev dependencies installed:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"      # installs pyinstaller among the dev extras
```

`pyinstaller` is declared in the `dev` optional-dependency group in
[`../pyproject.toml`](../pyproject.toml), so `pip install -e ".[dev]"` is all that is required.

---

## 3. Build locally

Run the checks first (a release build should only be cut from a green tree), then build:

```powershell
# From the repo root, with the venv active:
ruff check
ruff format --check
mypy src/payette
$env:QT_QPA_PLATFORM = "offscreen"; pytest      # GUI tests run headless

pyinstaller payette.spec --distpath dist --workpath build
```

The result is `dist\payette.exe`. Smoke-test it by double-clicking, or from a shell:

```powershell
.\dist\payette.exe
```

A window titled **Payette** opens with its menu bar and a *Ready* status bar. The app starts
**locked**; the first time you use it, set a master password to create the encrypted vault, and the
`%APPDATA%\Payette` tree is created for CRA data, logs, and settings (see §5). Close with **Ctrl+Q**
or the window close button.

> **Rebuild cleanly** if you change the spec, dependencies, or bundled assets:
> `Remove-Item -Recurse -Force build, dist` before re-running PyInstaller.

---

## 4. Build via CI (tagged release)

Continuous integration is defined in [`../.github/workflows/ci.yml`](../.github/workflows/ci.yml)
and runs on a **Windows runner**:

- **On every push/PR to `main`:** the `checks` job runs `ruff check`, `ruff format --check`,
  `mypy src/payette`, and `pytest` (with `QT_QPA_PLATFORM=offscreen` so the GUI tests run
  headless).
- **On a tag matching `v*`** (e.g. `v1.0.0`): after `checks` pass, the `build` job runs
  PyInstaller and publishes `dist/payette.exe` (plus its SHA-256 checksum) as a downloadable
  GitHub Release.

To cut a release:

```powershell
git tag v1.0.0
git push origin v1.0.0
```

The workflow then builds and attaches `payette.exe` to the release for direct download.

> **Local-first rule:** any change to the CI workflow's checks (lint, type checks, tests) must be
> run locally and pass before committing the workflow.

---

## 5. Where app data lives

The operator's live payroll data is an **encrypted vault** kept **beside the executable**, so it is
easy to find and portable (copy it to another machine or a cloud-synced folder). Everything else —
downloaded CRA data, logs, and non-sensitive settings — lives under **`%APPDATA%\Payette`**, and a
transient decrypted working copy exists under **`%LOCALAPPDATA%\Payette`** only while the vault is
unlocked.

```
<exe directory>\
└── payette.paydb       Encrypted data vault — the system of record (whole-file AES-256-GCM-SIV
                        ciphertext at rest). Payroll history, YTD, T4/ROE data, and remittance
                        tracking all live here. Portable; copy it to move or back it up.

%LOCALAPPDATA%\Payette\
└── open\               Decrypted working copy — exists only while the vault is unlocked, and is
                        securely wiped on File → Close and on exit.

%APPDATA%\Payette\
├── cra_data\           downloaded CRA rate editions, one subdirectory per edition (gitignored)
│   └── <edition>\      e.g. 2026-01\  — the 21 canada.ca CSVs for that edition
├── logs\
│   └── payette.log     rotating structured log (PII-redacted)
└── settings            non-sensitive settings bootstrap file
```

On a typical machine `%APPDATA%\Payette` expands to `C:\Users\<name>\AppData\Roaming\Payette\` and
`%LOCALAPPDATA%\Payette` to `C:\Users\<name>\AppData\Local\Payette\`.

**Dev/test overrides:** `PAYETTE_DATA_DIR` relocates the entire `%APPDATA%` root (used by the test
suite to point at a throwaway temp directory); `PAYETTE_VAULT_PATH` and `PAYETTE_WORKING_DIR`
relocate the vault file and the decrypted working directory individually. The packaged executable
relies on the default locations and does not need these.

---

## 6. Installing & running (operator)

Payette is portable — there is no MSI/installer and nothing is written to `Program Files` or the
registry. To deploy:

1. Copy `payette.exe` to a stable location, e.g. `C:\Payette\payette.exe`.
2. (Optional) Right-click → *Create shortcut*, and place the shortcut on the Desktop or Start menu.
3. Double-click to run. The Windows OS user account is the fundamental trust boundary; on top of it,
   the vault's master password gates access to the payroll data at rest.

**Updating** is a straight file replacement: close Payette, overwrite `payette.exe` with the new
build, reopen. Your `payette.paydb` vault and the CRA data under `%APPDATA%\Payette` are untouched by
an executable swap; schema migrations (if any) run automatically the next time you unlock.

> **SmartScreen:** an unsigned executable may trigger a Windows SmartScreen prompt on first run
> (*More info → Run anyway*). Code-signing is out of scope for this build; sign the executable if
> distributing beyond the original operator.

---

## 7. Backing up payroll data

`payette.paydb` — the encrypted vault beside the executable — is the single system of record:
**payroll history, YTD figures, T4/ROE data, and remittance tracking all live there.** Back it up
like any irreplaceable business file.

- **What to back up:** `payette.paydb`. Optionally also copy `%APPDATA%\Payette\cra_data\` to avoid
  re-downloading rate editions (it holds no payroll data).
- **When:** after each pay run and before year-end filing, at least. A scheduled file copy or sync to
  a second drive or cloud folder is sufficient — Payette does not manage backups. Because the vault
  is encrypted at rest, it is safe to store on a cloud-synced folder.
- **How (safe copy):** use **File → Close** (or exit Payette) first. Closing seals the vault and
  securely wipes the decrypted working copy, leaving `payette.paydb` fully written and consistent.
  Then copy the file.
- **Restore:** with Payette closed, replace `payette.paydb` with the backup copy, reopen, and unlock
  with the master password that vault was sealed with.

> **Encryption:** the vault is encrypted at rest with whole-file AES-256-GCM-SIV, unlocked by an
> **Argon2id**-derived master password. There is **no password recovery by design** — if the master
> password is lost, the vault cannot be decrypted. Keep the password safe and independent of the
> backup medium.

---

## 8. Troubleshooting the build

| Symptom | Cause / fix |
|---|---|
| `pyinstaller: command not found` | venv not active, or `pip install -e ".[dev]"` not run. |
| Stale contents in the exe after changes | Delete `build/` and `dist/` and rebuild clean. |
| Exe launches then exits immediately | Run from a console build or check `%APPDATA%\Payette\logs\payette.log`; a missing bundled asset or import shows there. |
| GUI tests fail in CI but pass locally | Ensure `QT_QPA_PLATFORM=offscreen` is set for the headless run. |
| Antivirus / SmartScreen blocks the exe | Expected for an unsigned single-file PyInstaller build; allow it, or code-sign. |
