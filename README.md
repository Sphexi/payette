# Payette

![Version](https://img.shields.io/badge/version-1.0.0-blue?style=flat-square)
![License](https://img.shields.io/badge/license-AGPL_v3-blue?style=flat-square)
![Python](https://img.shields.io/badge/python-3.12+-blue?style=flat-square&logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Windows-0078D6?style=flat-square&logo=windows&logoColor=white)
![Tax year](https://img.shields.io/badge/tax_year-2026-orange?style=flat-square)
![Lines of code](https://img.shields.io/badge/code-~45K_lines-informational?style=flat-square)

**Free, open-source payroll for a small Canadian business — run entirely on your own Windows PC.**

Payette is a desktop payroll application for a single employer with a handful of employees. It works
out the right federal and provincial deductions, produces paystubs, tracks what you owe the CRA (and
Revenu Québec), and generates your year-end T4s, RL-1s, and Records of Employment — all offline, with
no subscription and no money ever moving through the app.

It exists to replace an expensive monthly payroll subscription with a lean tool you control. The idea
is *less than QuickBooks, not a clone*: Payette produces the files and figures; you review them and
submit or print them yourself.

> ⚠️ **Payette handles real money and real tax filings, so correctness is its first priority — but it
> is a tool, not an accountant, and it was built with the help of AI (large-language-model) coding
> assistants.** Always verify its output against the CRA's own calculator and the official schemas
> before you file. See [DISCLAIMER.md](DISCLAIMER.md).

---

## What Payette does for you

- **Runs a pay period in a few clicks** — enter salary or hours and it computes income tax, CPP/CPP2,
  and EI (and QPP/QPP2/QPIP + Quebec tax for Quebec employees) using the CRA's official T4127 formulas.
- **Produces paystubs** as clean PDF earnings statements for each employee.
- **Tells you what to remit** — PD7A-style CRA source-deduction figures, and the Revenu Québec
  schedule (including the health-services fund) for Quebec.
- **Pays your people** — generates a CPA-005 EFT file for your bank, or a cheque register with
  optional cheque PDFs.
- **Handles year-end** — T4 and T4A slips + summary + the CRA XML for electronic filing; RL-1 slips +
  the RLZ-1.S Sommaire for Quebec; and Records of Employment for Service Canada.
- **Imports your history** — bring in prior figures from a QuickBooks export or a simple CSV so your
  year-to-date totals and T4s are complete without re-running old payrolls.
- **Tracks year-to-date totals** and respects the annual CPP/EI maximums automatically.

Covers every province and territory: **AB, BC, MB, NB, NL, NS, NT, NU, ON, PE, QC, SK, and YT.**

## What Payette deliberately doesn't do

- **No money moves through it.** It writes files you submit to your bank or the CRA yourself — there's
  no bank or CRA API and no e-payment, so it can't touch your accounts.
- **No cloud, no account, no subscription.** It runs on your PC and your data never leaves your
  machine unless you copy it somewhere yourself.
- **No upsells.** It's free software under the AGPL-3.0.

---

## Getting started

### Download and run (recommended)

1. Download the latest `payette.exe` from the [Releases](https://github.com/Sphexi/payette/releases)
   page.
2. Put it somewhere stable (e.g. `C:\Payette\`) and double-click to launch.
   - The executable isn't code-signed yet, so Windows SmartScreen may warn you the first time — choose
     *More info → Run anyway*. You can check the download against the SHA-256 checksum published with
     each release.
3. On first launch, set a **master password**. This creates your encrypted data file, `payette.paydb`,
   right next to the exe.
4. Fill in your business details, add your employees, and run your first payroll.

The [Operator Guide](documentation/operator-guide.md) walks through the whole workflow step by step,
including the points where you should double-check figures against the CRA.

### Run from source (developers)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
python -m payette
```

Building the `.exe` yourself is covered in the [Packaging Guide](documentation/packaging.md), and
[CONTRIBUTING.md](CONTRIBUTING.md) has the full developer setup.

---

## Your data stays yours

- **One file, encrypted.** All your payroll data lives in a single `payette.paydb` file encrypted with
  AES-256-GCM-SIV and unlocked by your Argon2id-derived master password. Copy it to another PC or a
  cloud-synced folder to move it or back it up.
- **No password recovery.** The encryption is real: if you forget your master password, the data
  cannot be recovered. Keep it somewhere safe.
- **Local only.** No server, no browser, no network service. Your employees' personal and banking
  details are treated as sensitive — never written to logs, and written only into the specific file
  they belong in.

See [SECURITY.md](SECURITY.md) for the full security model and how to report a vulnerability.

---

## How the numbers are calculated (and why you can trust them)

Payette computes deductions from the CRA's **T4127** payroll formulas, using rate data it downloads
directly from canada.ca on demand (Quebec parameters come from Revenu Québec). That government data is
**never bundled** into the app — it's fetched at runtime and versioned by effective date, so a pay run
from an earlier period reproduces exactly.

Every rate, threshold, tax box, and file field traces to a cited public source; there is no invented
tax logic. The full provenance is documented in
[documentation/tax-items-reference.md](documentation/tax-items-reference.md), and the engine is
cross-checked penny-for-penny against the CRA's own Payroll Deductions Online Calculator
([documentation/engine-validation.md](documentation/engine-validation.md)).

---

## What you'll need

- Windows 10 or 11.
- Your CRA payroll program account details and your employees' TD1 information.
- To download a CRA rate-data edition on first use (**Tools → Download CRA Edition**).

---

## Documentation

| Guide | For |
|---|---|
| [Operator Guide](documentation/operator-guide.md) | Using the app end to end: setup → pay runs → imports → paystubs/payments → remittances → T4/T4A/RL-1 → ROE. |
| [Packaging Guide](documentation/packaging.md) | Building `payette.exe`, the app-data layout, and backing up your data. |
| [Tax Items Reference](documentation/tax-items-reference.md) | Every tax item Payette handles, with its authoritative source. |
| [Engine Validation](documentation/engine-validation.md) | How the calculation engine is checked against the CRA calculator. |
| [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Disclaimer](DISCLAIMER.md) | Contributing, reporting a vulnerability, and the legal disclaimer. |

---

## License and credits

Payette is licensed under the **GNU Affero General Public License v3.0 or later** — see
[LICENSE](LICENSE).

Its payroll calculation core is built on the
**[T4127-Engine](https://github.com/asterling/T4127-Engine)** by Adam Sterling, used under the
AGPL-3.0. Payette vendors and extends that engine; the exact upstream version and every local change
are documented in
[src/payette/engine/vendor/PROVENANCE.md](src/payette/engine/vendor/PROVENANCE.md). Third-party
components bundled in the executable are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Payette is an independent project and is **not affiliated with** the Canada Revenue Agency, Revenu
Québec, Service Canada, or Intuit Inc. "QuickBooks" is a trademark of Intuit Inc.
