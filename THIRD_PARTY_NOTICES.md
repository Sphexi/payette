# Third-party notices

Payette is distributed under the GNU AGPL-3.0-or-later (see [LICENSE](LICENSE)). The packaged
`payette.exe` bundles the third-party components below, each under its own license; all are
compatible with the AGPL. The authoritative, version-pinned list for a given release — including
transitive dependencies — is generated during the release build and attached to the release.

## Bundled runtime components

| Component | Role | License |
|---|---|---|
| Qt for Python — PySide6, shiboken6 | GUI toolkit | LGPL-3.0 |
| reportlab | PDF generation | BSD-3-Clause |
| pypdf | fills operator-supplied fillable PDFs | BSD-3-Clause |
| cryptography | AES-256-GCM-SIV vault encryption | Apache-2.0 / BSD-3-Clause |
| argon2-cffi (+ bindings) | Argon2id master-password key derivation | MIT |
| httpx (+ httpcore, h11, certifi, idna, anyio, sniffio) | CRA data download client | BSD-3-Clause / MIT / MPL-2.0 |
| openpyxl (+ et-xmlfile) | QuickBooks `.xlsx` import, XLSX report export | MIT |
| pydantic (+ pydantic-core, typing-extensions, annotated-types) | domain models / validation | MIT |
| structlog | structured logging | MIT / Apache-2.0 |

## Vendored calculation engine

The payroll calculation core under `src/payette/engine/vendor/` is a vendored copy of the upstream
**T4127-Engine** (`payroll_calc`), © 2026 Adam Sterling, licensed **AGPL-3.0-or-later**. See
[`src/payette/engine/vendor/PROVENANCE.md`](src/payette/engine/vendor/PROVENANCE.md) for the exact
upstream commit, the subset vendored, and every local patch with its authoritative-source basis.

## Qt / LGPL note

PySide6 and the underlying Qt libraries are used under the LGPL-3.0. As that license requires, their
source is available from the Qt Project, and because Payette itself is distributed as open source
with build instructions, `payette.exe` can be rebuilt against a modified or replacement build of Qt.

## Fonts

The PDF outputs use the standard PDF base-14 fonts (e.g. Helvetica) provided by the PDF viewer; no
font files are embedded in or redistributed with the application.
