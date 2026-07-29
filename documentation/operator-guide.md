# Payette — Operator Guide

A step-by-step guide for running payroll with Payette. It assumes **no payroll or tax expertise** —
it tells you which button to press, in what order, and — importantly — **which figures to verify
against an official source** before you rely on them. Payette does the arithmetic; you remain
responsible for reviewing and submitting the results.

> **What Payette does and does not do.** Payette *calculates* deductions and *generates files*
> (paystubs, payment files, remittance figures, T4/ROE filings). It **never moves money** and never
> connects to your bank or the CRA. You submit or print everything yourself. Always sanity-check
> the critical outputs against the authoritative source called out in each section.

**Contents**

1. [Install & launch](#1-install--launch)
2. [Get CRA rate data (editions)](#2-get-cra-rate-data-editions)
3. [Set up the employer, employees, and settings](#3-set-up-the-employer-employees-and-settings)
4. [Run a pay period](#4-run-a-pay-period)
5. [Produce paystubs & payment files](#5-produce-paystubs--payment-files)
6. [Import historical / prior payroll](#6-import-historical--prior-payroll)
7. [Read remittance figures](#7-read-remittance-figures)
8. [File T4s at year-end](#8-file-t4s-at-year-end)
9. [Issue a Record of Employment (ROE)](#9-issue-a-record-of-employment-roe)
10. [Back up your data](#10-back-up-your-data)
11. [Troubleshooting](#11-troubleshooting)

---

## 1. Install & launch

Payette is a single Windows program — there is no installer.

1. Copy `payette.exe` to a stable folder, e.g. `C:\Payette\`.
2. (Optional) right-click it → *Create shortcut* and drag the shortcut to your Desktop.
3. Double-click to launch. The **Payette** window opens with a menu bar and a *Ready* status bar.

On first launch Payette creates its data folder at `%APPDATA%\Payette` (usually
`C:\Users\<you>\AppData\Roaming\Payette`). Everything — your payroll database, logs, and downloaded
CRA data — lives there. **This folder is your business record; see [§10 Back up your data](#10-back-up-your-data).**

> If Windows SmartScreen warns about an unrecognized app, choose *More info → Run anyway* (the
> executable is unsigned).

**Built-in help.** Every input field shows a short explanation when you hover the mouse over it. The
**Help** menu has *Payette Help* (press **F1**) — a topic-based guide covering everything in this
document, bundled inside the program so it works offline — and *About Payette*, which shows the
version and quick links to the CRA and Revenu Québec sites (links open in your web browser).

---

## 2. Get CRA rate data (editions)

Payette calculates income tax, CPP, CPP2, and EI from the CRA's official **T4127** rate data. This
data is published by the CRA (Crown copyright) and is **not** shipped inside `payette.exe` — it is
downloaded separately. The CRA reissues it every **January** and **July**; each set is an
**edition** (e.g. `2026-01`). Every pay run records which edition it used, so past runs never change
when a new edition arrives.

**You must have the edition covering your pay date installed before you can run a native pay run.**
If none is installed, Payette refuses to guess and reports *"No CRA edition is in effect for pay
date …"* — this is deliberate (it will never invent tax figures).

**To install an edition:**

1. *Tools → Download CRA Edition…*
2. Pick the edition (currently **January 2026 — 122nd edition**, the one this version supports) and
   click **Download**.
3. Payette fetches the data from canada.ca in the background and installs it. If it's already
   installed, it tells you and does nothing. If the download fails (e.g. no internet), it reports
   the error and leaves nothing half-installed — just try again.

You need internet access only for this step. Once an edition is installed, running payroll is fully
offline.

> ✅ **Verify:** after installing an edition, confirm Payette's numbers against the CRA's free
> **Payroll Deductions Online Calculator (PDOC)** for one sample employee (see [§4](#4-run-a-pay-period)).

---

## 3. Set up the employer, employees, and settings

Do this once, then update as things change.

**Employer profile** — *Manage → Employer Profile…*
Enter the legal name, address, CRA **payroll program (RP) account number**, and — if you will
generate EFT payment files — your bank origination details. Save.

**Employees** — *Manage → Employees…*
Add each employee: name, address, **SIN**, date of birth, province of employment, pay frequency,
and their **TD1 claim codes** (federal and provincial) from the TD1 forms the employee filled out.
If you pay by direct deposit, enter their bank institution/transit/account.

> **SIN, date of birth, and banking details are sensitive.** Payette stores them for filings and
> payments only, never logs them, and only writes them into the specific file that needs them (SIN
> → T4/ROE; banking → the EFT file). Keep the machine and your backups protected accordingly.

**Application settings** — *Manage → Application Settings…*
Set your defaults, including the default **payment method** (EFT / cheque / none) that new pay runs
will pre-select. You can override per run.

---

## 4. Run a pay period

*Payroll → New Pay Run…*

1. Choose the **employee(s)**, the **pay date**, and the **pay-period start/end**.
2. Enter the period's inputs — hours/salary, any bonus, and other earnings/deductions as applicable.
3. Payette computes gross pay, income tax, CPP/CPP2, and EI using the edition in effect for the pay
   date, applying year-to-date caps automatically (an employee who has hit the annual CPP or EI
   maximum stops being deducted).
4. **Review the draft.** Check gross, each deduction, and net pay.
5. **Finalize.** The run is stored, YTD updates, and you are prompted to produce payment output
   (see [§5](#5-produce-paystubs--payment-files)).

> ✅ **Verify (do this at least once per edition, and whenever a number looks off):** open the CRA
> **PDOC** calculator, enter the same employee's province, pay frequency, gross, and claim codes,
> and confirm the income tax / CPP / EI match Payette **to the penny**. PDOC is the CRA's own
> calculator and is the authority.

---

## 5. Produce paystubs & payment files

At finalize time (or later from the run), Payette can generate:

- **Paystub PDF** — one per employee, a clear statement of earnings showing earnings, deductions,
  and net pay (with year-to-date columns when enabled). Print or send it.
- **Payment output**, per your setting:
  - **EFT (CPA-005)** — a fixed-width credit file you upload to your bank's business banking portal
    to pay employees by direct deposit.
  - **Cheque register** (and optional cheque PDF) — if you pay by cheque.

Every file is written to a location you choose in a save dialog. **Payette does not send anything —
you upload the EFT file or print the cheques yourself.**

> ✅ **Verify the EFT file** against your bank's CPA-005 specification (field layout and any
> bank-specific edits) the *first* time you use it, and upload a small run before relying on it for
> a full payroll. Banks reject files that don't match their variant of the spec.

---

## 6. Import historical / prior payroll

If you switched to Payette mid-year (e.g. from QuickBooks), import the pay you already ran so
year-to-date figures and T4s are complete — without re-running that history.

- *Imports → Import from QuickBooks…* — load a QuickBooks payroll export.
- *Imports → Import from CSV…* — load the generic CSV template.
- *Imports → Manual Entry…* — type in a single historical entry.
- *Imports → Manage Import Batches…* — review, complete, or reverse an import batch.

**Imported figures are transcribed exactly as entered — Payette does not recalculate them.** They
feed year-to-date totals and T4s, produce **no** paystub or payment file, and are **excluded from
the remittance tracker by default** (they are treated as already remitted).

> ✅ **Verify:** after importing, open *Manage → Employees* / a YTD view and confirm each employee's
> imported totals match your source system before you file anything based on them.

---

## 7. Read remittance figures

*Remittances → View Remittances…*

Payette computes the **source deductions you owe the CRA** — employee income tax + CPP + EI, plus
the **employer's share** (employer CPP/CPP2 equal to the employee amount; employer EI at **1.4×**
the employee EI) — in a **PD7A-style** summary, grouped by your remitter frequency.

Use these figures to make your remittance through your normal CRA channel (My Business Account, your
financial institution, etc.). **Payette does not remit for you** and does not track imported entries
here unless you included them.

> ✅ **Verify:** reconcile the period total against the sum of the finalized pay runs it covers
> before remitting.

---

## 8. File T4s at year-end

*Year-End → T4 Slips & XML…*

1. Choose the **tax year**.
2. Payette maps each employee's annual figures to the correct **T4 boxes**, builds the **T4 Summary**,
   and generates the CRA electronic-filing **XML** (`T4Container` → `T619` + `T4Slip` + `T4Summary`).
3. Review the on-screen slips/summary, then save the XML.
4. Upload the XML through the CRA's **Internet File Transfer** (or Web Forms) service.

### Filling the real forms (fillable-PDF templates)

The **T4 Slips PDF**, **T4 Summary PDF**, and Quebec **RL-1 (Quebec) PDF** are produced by filling the
**official government fillable forms** with your figures — the output is the genuine CRA / Revenu
Québec form, filled. These PDFs are the **paper/employee copies**; the **XML remains the legal
filing**.

To use this, download the official **fillable** PDFs once and point Payette at them:

1. Download the fillable forms from the agencies — the CRA **T4** and **T4 Summary (T4SUM)** fillable
   PDFs (canada.ca), and (for Quebec) the Revenu Québec **RL-1** fillable PDF.
2. Put them in a folder and set it in **Settings → General → Fillable-form templates** (or drop them
   in the default `%APPDATA%\Payette\form_templates`). Payette recognizes them by filename.
3. Generate the year-end PDFs as usual — Payette fills the real form.

**Quebec employers** get two RL-1 buttons: **RL-1 (Quebec) PDF…** (the slips, one per Quebec
employee) and **RL-1 Sommaire (RLZ-1.S) PDF…** (the employer summary). Supply the official RL-1 and
RLZ-1.S fillable PDFs the same way; the Sommaire pre-fills the employer identity, slip count, and the
line-17 annual totals — the per-remittance-period grid is left for you to complete from your
remittance records.

If a form isn't supplied, Payette prints its **own facsimile** of that slip instead — a
coordinate-accurate reproduction of the official layout (box grid, numbered boxes, labels), drawn by
Payette, so year-end output never blocks. Either way the **XML is what you file**; the PDF is the copy
you hand out or keep.

Notes: if you have **more than 5 slips** the CRA requires electronic filing. The filing deadline is
the **last day of February**. Payette validates the XML against the CRA schema before you file.

> ✅ **Verify:** review each slip's boxes against your payroll records, and let the CRA's upload
> validation confirm the schema. Fix and regenerate if the CRA reports errors. The PDF facsimiles are
> for handing out/printing — the XML is what you file.

---

## 9. Issue a Record of Employment (ROE)

*Year-End → Record of Employment…*

When an employee stops working (termination, leave, shortage of work, etc.), you must issue an ROE
to Service Canada. Payette assembles the ROE fields (employment dates, reason, insurable
earnings/hours, final pay-period details) and produces the **ROE Web** artifact.

1. Select the employee and enter the separation details (reason code, last day paid, etc.).
2. Generate the ROE PDF (a **facsimile of the Service Canada ROE form** — the numbered blocks in
   their official layout, for reference/printing) and/or the ROE Web bulk **XML**.
3. Submit through **Service Canada's ROE Web** portal (a *separate* system from the CRA T4 filing).
   The **ROE Web / bulk XML is the legal filing**; the PDF is the human copy.

> ✅ **Verify:** ROE Web validates on upload; review the insurable-earnings and insurable-hours
> figures against the employee's pay history before submitting.

---

## 10. Back up your data

Your entire payroll record is the file **`%APPDATA%\Payette\payette.db`**. Losing it loses your
payroll history, YTD, T4/ROE data, and remittance tracking.

- **Close Payette first**, then copy the whole `%APPDATA%\Payette\` folder to a second drive or a
  cloud/synced folder. (Copying while the app is open can miss data still in `payette.db-wal`.)
- Back up **after each pay run** and **before year-end filing** at minimum.
- To **restore**, close Payette and replace `payette.db` with your backup copy.

> The database is stored **unencrypted** in this release. Protect your Windows account and your
> backup media. (At-rest encryption is planned for a later version.)

---

## 11. Troubleshooting

| Symptom | What to do |
|---|---|
| *"No CRA edition is in effect for pay date …"* | The edition covering that pay date isn't installed — install it via *Tools → Download CRA Edition…*, see [§2](#2-get-cra-rate-data-editions). |
| Payette's numbers don't match PDOC | Recheck the employee's province, pay frequency, and TD1 claim codes; confirm the correct edition is registered for the pay date. |
| Bank rejected the EFT file | Compare the file against your bank's CPA-005 spec/variant; confirm your origination details in the employer profile. |
| CRA rejected the T4 XML | Read the CRA's error, correct the slip data, and regenerate the XML. |
| SmartScreen blocks the app | *More info → Run anyway* (the executable is unsigned). |
| Something crashed / looks wrong | Check `%APPDATA%\Payette\logs\payette.log` (it never contains SIN/DOB/banking) and report it. |

---

*For build/packaging details see the [Packaging & Installer Guide](packaging.md); for architecture
details see [`../README.md`](../README.md).*
