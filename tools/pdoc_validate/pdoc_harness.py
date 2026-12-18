"""PDOC cross-check harness — DEV/VALIDATION ONLY, never bundled in payette.exe.

Drives the CRA's **Payroll Deductions Online Calculator** (PDOC) via Selenium and
compares its results, penny-for-penny, against Payette's calculation boundary
(:func:`payette.engine.interface.calculate`). PDOC is the CRA's own calculator and
has no API, so this scrapes the multi-step web form. It is the authoritative
external oracle for the engine-trust decision.

**This tool is never shipped.** It lives under ``tools/`` (excluded from the
PyInstaller build) and depends on Selenium + a browser, neither of which is a
Payette runtime dependency. It imports the
Payette **boundary** only — never the vendored engine directly — so it validates
exactly what the application computes.

The Selenium form-driving logic (selectors, step sequence, bot-evasion) is adapted
from the reference engine's ``pdoc_query.py`` (``asterling/T4127-Engine``, AGPL;
see ``src/payette/engine/vendor/PROVENANCE.md``); the comparison target is
Payette's boundary rather than the vendored calculator.

Usage (from the repo root, with the 2026-01 CRA CSVs already downloaded)::

    python -m tools.pdoc_validate.pdoc_harness --data-dir <cra_data>/2026-01
    python -m tools.pdoc_validate.pdoc_harness --data-dir <dir> --browser edge \\
        --case ON:52:1000 --case AB:26:2500

Requires ``pip install selenium`` and Chrome or Edge. PDOC pages are slow and the
site may throttle automated access; keep the case set small and expect minutes
per run. Results are printed as a table and returned as structured data for the
findings note.
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

# ── Province / pay-period mappings to PDOC's <select> values ──────────────────
PROVINCE_TO_PDOC = {
    "AB": "ALBERTA",
    "BC": "BRITISH_COLUMBIA",
    "MB": "MANITOBA",
    "NB": "NEW_BRUNSWICK",
    "NL": "NEWFOUNDLAND_AND_LABRADOR",
    "NS": "NOVA_SCOTIA",
    "NT": "NORTHWEST_TERRITORIES",
    "NU": "NUNAVUT",
    "ON": "ONTARIO",
    "PE": "PRINCE_EDWARD_ISLAND",
    "SK": "SASKATCHEWAN",
    "YT": "YUKON",
}
PAY_PERIOD_TO_PDOC = {52: "WEEKLY_52PP", 26: "BI_WEEKLY", 24: "SEMI_MONTHLY", 12: "MONTHLY_12PP"}
PDOC_URL = "https://apps.cra-arc.gc.ca/ebci/rhpd/beta/entry/en"

# Fields compared against the boundary and the tolerance (a penny, to absorb the
# occasional half-cent presentation rounding on PDOC's side).
_TOLERANCE = Decimal("0.01")


@dataclass(frozen=True)
class Case:
    """One validation case: province, pay-period, and gross pay (claim code 1)."""

    province: str
    pay_period: int
    gross: Decimal

    @classmethod
    def parse(cls, spec: str) -> Case:
        """Parse a ``PROVINCE:PERIOD:GROSS`` CLI spec (e.g. ``ON:52:1000``)."""
        prov, period, gross = spec.split(":")
        return cls(province=prov.upper(), pay_period=int(period), gross=Decimal(gross))


@dataclass(frozen=True)
class PdocResult:
    """The deduction amounts scraped from a PDOC results page."""

    federal_tax: Decimal
    provincial_tax: Decimal
    total_tax: Decimal
    cpp: Decimal
    cpp2: Decimal
    ei: Decimal
    total_deductions: Decimal


# Every non-Quebec jurisdiction, all four pay periods, incomes crossing the CPP/EI
# caps, a BC income inside the tax-reduction phase-out, and a PE income in its top
# brackets.
DEFAULT_CASES: tuple[Case, ...] = (
    Case("ON", 52, Decimal("1000")),
    Case("ON", 26, Decimal("2500")),
    Case("ON", 12, Decimal("8000")),
    Case("AB", 26, Decimal("2000")),
    Case("BC", 52, Decimal("1500")),
    Case("BC", 26, Decimal("1300")),
    Case("MB", 24, Decimal("1800")),
    Case("SK", 26, Decimal("3000")),
    Case("YT", 12, Decimal("6000")),
    Case("NB", 26, Decimal("2200")),
    Case("NL", 26, Decimal("2000")),
    Case("NS", 24, Decimal("2600")),
    Case("NT", 26, Decimal("2400")),
    Case("NU", 12, Decimal("7000")),
    Case("PE", 26, Decimal("1700")),
    Case("PE", 12, Decimal("18000")),
)


def pay_date_for(label: str) -> date:
    """Return the pay date used for an edition: the 15th of its effective month."""
    year, month = label.split("-")
    return date(int(year), int(month), 15)


def _create_driver(browser: str):  # type: ignore[no-untyped-def]
    """Build a headless Selenium driver for Chrome or Edge with light bot-evasion."""
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    if browser == "edge":
        from selenium import webdriver
        from selenium.webdriver.edge.options import Options

        opts = Options()
        opts.add_argument("--headless=new")
        opts.add_argument(f"--user-agent={ua}")
        opts.add_argument("--window-size=1920,1080")
        opts.add_argument("--disable-blink-features=AutomationControlled")
        return webdriver.Edge(options=opts)

    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument(f"--user-agent={ua}")
    opts.add_argument("--window-size=1920,1080")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    driver = webdriver.Chrome(options=opts)
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": 'Object.defineProperty(navigator, "webdriver", {get: () => undefined})'},
    )
    return driver


def query_pdoc(case: Case, pay_date: date, browser: str = "chrome") -> PdocResult:
    """Drive the PDOC web form for ``case`` and return the scraped results.

    Uses claim code 1, no YTD amounts, no extra deductions — matching the
    boundary's defaults so the two are comparable.
    """
    import re

    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import Select

    driver = _create_driver(browser)

    def js(code: str) -> None:
        driver.execute_script(code)

    def click_next() -> None:
        js(
            "document.querySelectorAll('button').forEach(b=>{var t=b.textContent.toLowerCase();"
            "if(t.includes('next')||t.includes('calculate'))b.click();})"
        )

    def set_select(label: str, value: str) -> None:
        for s in driver.find_elements(By.TAG_NAME, "select"):
            sid = s.get_attribute("id")
            labs = driver.find_elements(By.CSS_SELECTOR, f'label[for="{sid}"]')
            if labs and label.lower() in labs[0].text.lower():
                Select(s).select_by_value(value)
                return

    def set_input(label: str, value: str) -> None:
        for inp in driver.find_elements(By.CSS_SELECTOR, "input[type=text], input[type=number]"):
            iid = inp.get_attribute("id")
            labs = driver.find_elements(By.CSS_SELECTOR, f'label[for="{iid}"]')
            if labs and label.lower() in labs[0].text.lower():
                inp.clear()
                inp.send_keys(value)
                return

    def click_radio(group: str, value: str) -> None:
        for fs in driver.find_elements(By.TAG_NAME, "fieldset"):
            leg = fs.find_elements(By.TAG_NAME, "legend")
            if leg and group.lower() in leg[0].text.lower():
                for r in fs.find_elements(By.CSS_SELECTOR, "input[type=radio]"):
                    if r.get_attribute("value") == value:
                        js(f"document.getElementById('{r.get_attribute('id')}').click()")
                        return

    def set_date() -> None:
        year, month, day = str(pay_date.year), f"{pay_date.month:02d}", f"{pay_date.day:02d}"
        for s in driver.find_elements(By.TAG_NAME, "select"):
            sid = s.get_attribute("id") or ""
            opts = [o.text for o in s.find_elements(By.TAG_NAME, "option")]
            if "Year" in sid or (opts and opts[0] == "Year"):
                Select(s).select_by_value(year)
            elif "January" in opts:
                Select(s).select_by_value(month)
            elif opts and opts[0] == "Day":
                Select(s).select_by_value(day)

    try:
        driver.get(PDOC_URL)
        time.sleep(8)
        js("document.querySelector('input[value=SALARY]').click()")
        time.sleep(1)
        click_next()
        time.sleep(5)

        set_input("employee", "Test Employee")
        set_input("employer", "Test Corp")
        set_select("province", PROVINCE_TO_PDOC[case.province])
        set_select("pay period", PAY_PERIOD_TO_PDOC[case.pay_period])
        set_date()
        time.sleep(1)
        click_next()
        time.sleep(5)

        set_input("salary", str(case.gross))
        click_radio("bonus", "NO_BONUS_PAY_NO_RETROACTIVE_PAY")
        click_radio("qpp", "FALSE")
        click_radio("clergy", "FALSE")
        time.sleep(1)
        click_next()
        time.sleep(5)

        click_next()  # TD1 step — accept claim-code-1 defaults
        time.sleep(5)

        if "results" not in driver.current_url:
            raise RuntimeError(f"expected PDOC results page, got {driver.current_url}")

        body = driver.find_element(By.TAG_NAME, "body").text
        lines = body.split("\n")

        def find(label: str) -> Decimal:
            for line in lines:
                if label.lower() in line.lower():
                    amounts = re.findall(r"([\d,]+\.\d{2})", line)
                    if amounts:
                        return Decimal(amounts[-1].replace(",", ""))
            return Decimal("0")

        return PdocResult(
            federal_tax=find("Federal tax deduction"),
            provincial_tax=find("Provincial tax deduction"),
            total_tax=find("Total tax deductions"),
            cpp=find("CPP deductions"),
            cpp2=find("CPP2 deductions"),
            ei=find("EI deductions"),
            total_deductions=find("Total deductions"),
        )
    finally:
        driver.quit()


def run(cases: list[Case], data_dir: Path, browser: str) -> int:
    """Run each case through PDOC and the boundary; print a comparison table.

    Returns the number of cases with any field differing by more than a cent.
    """
    # Imported here so the harness can be inspected/collected without a Payette
    # install; the boundary import only happens on an actual run.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from payette.engine.editions import Edition
    from payette.engine.interface import DeductionRequest, calculate

    pay_date = pay_date_for(data_dir.name)
    edition = Edition(id=1, label=data_dir.name, effective_start=pay_date.replace(day=1))
    print(f"Edition {edition.label}, PDOC pay date {pay_date.isoformat()}")

    fields = [
        ("federal_tax", "federal_tax"),
        ("provincial_tax", "provincial_tax"),
        ("total_tax", "total_tax"),
        ("cpp", "cpp_total"),
        ("cpp2", "cpp2"),
        ("ei", "ei_premium"),
        ("total_deductions", "total_deductions"),
    ]

    failures = 0
    for case in cases:
        print(f"\n=== {case.province} {case.pay_period}pp ${case.gross} ===")
        try:
            pdoc = query_pdoc(case, pay_date, browser=browser)
        except Exception as exc:
            print(f"  PDOC query FAILED: {exc}")
            failures += 1
            continue

        resp = calculate(
            DeductionRequest(
                province=case.province, pay_period=case.pay_period, gross_pay=case.gross
            ),
            edition,
            cra_data_dir=data_dir.parent,
        )

        print(f"  {'field':<18}{'PDOC':>12}{'Payette':>12}{'diff':>10}")
        case_ok = True
        for pdoc_attr, resp_attr in fields:
            pv = getattr(pdoc, pdoc_attr)
            ov = getattr(resp, resp_attr)
            diff = ov - pv
            mark = "" if abs(diff) <= _TOLERANCE else "  <-- MISMATCH"
            if abs(diff) > _TOLERANCE:
                case_ok = False
            print(f"  {pdoc_attr:<18}{pv!s:>12}{ov!s:>12}{diff!s:>10}{mark}")
        if not case_ok:
            failures += 1
        print("  RESULT:", "MATCH" if case_ok else "MISMATCH")

    print(f"\n{len(cases)} cases, {failures} with mismatches/errors")
    return failures


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the PDOC validation harness."""
    parser = argparse.ArgumentParser(description="Validate Payette against CRA PDOC (dev only).")
    parser.add_argument(
        "--data-dir",
        required=True,
        type=Path,
        help="Path to the edition's CRA CSV directory (e.g. <cra_data>/2026-01)",
    )
    parser.add_argument("--browser", choices=("chrome", "edge"), default="chrome")
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        metavar="PROV:PERIOD:GROSS",
        help="A case to check (repeatable). Defaults to a representative set.",
    )
    args = parser.parse_args(argv)

    cases = [Case.parse(c) for c in args.cases] if args.cases else list(DEFAULT_CASES)
    return run(cases, args.data_dir, args.browser)


if __name__ == "__main__":
    raise SystemExit(main())
