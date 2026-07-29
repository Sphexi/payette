# Disclaimer

Payette is free software provided **as is**, without warranty of any kind, to the extent permitted
by applicable law. See the [LICENSE](LICENSE) (GNU AGPL-3.0-or-later) for the full warranty
disclaimer and terms.

## Not professional advice

Payette is a tool for preparing payroll figures and government filing artifacts. It is **not**
accounting, tax, payroll, or legal advice, and it is **not** a substitute for a qualified
professional. You are responsible for the accuracy of everything you file.

Always verify Payette's output against an authoritative source before relying on it:

- **Deduction calculations** — the CRA
  [Payroll Deductions Online Calculator (PDOC)](https://www.canada.ca/en/revenue-agency/services/e-services/digital-services-businesses/payroll-deductions-online-calculator.html),
  and for Quebec employees, Revenu Québec's WebRAS.
- **Filing files** (T4/T4A XML, RL-1 XML, ROE) — the current CRA, Revenu Québec, and Service Canada
  schemas and portals.
- **Payment files** (CPA-005 EFT) — your bank's own file specification.

## Built with AI assistance

Payette was developed with substantial help from AI (large-language-model) coding assistants. The
calculation and file-generation paths are validated against authoritative sources — the CRA's PDOC
calculator, Revenu Québec's WebRAS, and the official XML schemas and file specifications — but
AI-assisted code can still contain subtle errors. Treat this as one more reason to verify Payette's
output before you rely on it, and to review the source yourself where correctness matters to your
filings.

## No affiliation

Payette is an independent project. It is **not affiliated with, endorsed by, or connected to** the
Canada Revenue Agency, Revenu Québec, Service Canada, the Government of Canada, or Intuit Inc.
"QuickBooks" is a trademark of Intuit Inc., referenced only to describe interoperability (importing
exported data) and the commercial product Payette offers an alternative to. All other trademarks are
the property of their respective owners.

## No bundled government material

Payette bundles **no** CRA or Revenu Québec documents, rate tables, schemas, or forms. Rate data is
downloaded by the operator at runtime directly from canada.ca; where no machine-readable feed exists,
parameters are transcribed from the public source with a citation. Any government form layout the
software reproduces is a **facsimile** derived from the public form — supply the official fillable
form yourself if you need a pixel-exact government template.
