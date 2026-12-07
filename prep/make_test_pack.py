"""Build a second, independent set of test uploads ("chronic care" pack) in data/test_pack/, one file per format.

Demand is REAL CMS SDUD (NY, NJ, CA, 2015Q1-2025Q4) for 12 well-known chronic-care drugs that are NOT in the 30-drug
demo set. Stock is SIMULATED (same method and calibration as simulate_stock.py, different seed) and labelled so.
Every file uses a layout the steward has not seen before, so the first upload of each shows Gemini header mapping
(then the layout is learned and costs 0 LLM calls):

  NY_chronic_care_demand.csv        title lines above the header, full state name, 'Q3 2024', '$1,234.56' money
  NJ_chronic_care_demand.pdf        multi-page PDF report, MM/DD/YYYY period column, repeated header per page
  CA_chronic_care_demand.parquet    typed columns (date32, int64, float64), snake_case names
  stock_chronic_care_SIMULATED.json nested records {"notice", "data": [{"item": {...}, "inventory": {...}}]}
  stock_recount_SIMULATED.tsv       a later stock count for 6 items (lower on-hand) -> new version with a diff
  NY_demand_with_errors.csv         pipe-delimited NY demand (same values) + 8 broken rows -> quarantine report

Run: .venv/Scripts/python prep/make_test_pack.py   (needs pandas, pyarrow, fpdf2; see requirements-dev.txt)
"""
import csv
import json

import numpy as np
import pandas as pd
from fpdf import FPDF

from common import PREP, OUT, ROOT, STATES

DRUGS = ["METFORMIN", "GABAPENTIN", "AMLODIPINE", "LEVOTHYROX", "FAMOTIDINE", "ESCITALOPR",
         "PREDNISONE", "ELIQUIS", "AZITHROMYC", "JARDIANCE", "HUMALOG", "LATANOPROS"]
PACK = ROOT / "data" / "test_pack"
STATE_NAME = {"NY": "New York", "NJ": "New Jersey", "CA": "California"}
NOTE = "SIMULATED DATA - stock levels, lead times, min and max are synthetic and for demonstration only. Demand is real CMS SDUD."
ROWS_PER_PAGE = 40


def demand() -> pd.DataFrame:
    df = pd.read_parquet(PREP / "input/sdud_all.parquet")
    df["drug"] = df["Product Name"].str.strip().str.upper()
    df = df[df.drug.isin(DRUGS) & df.State.isin(STATES)]
    d = (df.groupby(["State", "drug", "Year", "Quarter"])
           .agg(units=("Units Reimbursed", "sum"), prescriptions=("Number of Prescriptions", "sum"),
                dollars=("Total Amount Reimbursed", "sum")).reset_index())
    d = d[d.units > 0]                                   # fully suppressed quarters are left as gaps
    d["quarter_start"] = pd.to_datetime(dict(year=d.Year, month=(d.Quarter - 1) * 3 + 1, day=1))
    d["prescriptions"] = d.prescriptions.astype("int64")
    d["units"] = d.units.round(3)
    d["dollars"] = d.dollars.round(2)
    return d.rename(columns={"State": "state"}).sort_values(["state", "drug", "quarter_start"]).reset_index(drop=True)


def stock(d: pd.DataFrame) -> pd.DataFrame:
    cal = json.loads((OUT / "calibration.json").read_text())
    rng = np.random.default_rng(2026)
    last4 = d.groupby(["state", "drug"]).tail(4)
    s = last4.groupby(["state", "drug"]).agg(units=("units", "sum"), dollars=("dollars", "sum")).reset_index()
    s["avg_monthly_use"] = s.units / 12
    s["unit_price"] = (s.dollars / s.units).round(4)
    n = len(s)
    s["on_hand"] = (s.avg_monthly_use * rng.uniform(cal["months_of_cover"]["min"], cal["months_of_cover"]["max"], n)).round(0)
    s["lead_time_days"] = rng.integers(cal["lead_time_days"]["min"], cal["lead_time_days"]["max"] + 1, n)
    s["current_min"] = (s.avg_monthly_use * cal["min_multiple"] * rng.uniform(0.7, 1.3, n)).round(0)
    s["current_max"] = np.maximum((s.avg_monthly_use * cal["max_multiple"] * rng.uniform(0.8, 1.2, n)).round(0),
                                  s.current_min + 1)
    return s


def ny_csv(d: pd.DataFrame):
    s = d[d.state == "NY"]
    with open(PACK / "NY_chronic_care_demand.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["New York Medicaid - chronic care medications, quarterly utilization"])
        w.writerow(["Source: CMS State Drug Utilization Data (FFS + managed care)"])
        w.writerow([])
        w.writerow(["Medication", "State Name", "Quarter", "Units Dispensed", "Claims", "Total Paid"])
        for r in s.itertuples():
            w.writerow([r.drug, STATE_NAME[r.state], f"Q{r.Quarter} {r.Year}", r.units, r.prescriptions, f"${r.dollars:,.2f}"])
    return len(s)


def nj_pdf(d: pd.DataFrame):
    s = d[d.state == "NJ"]
    header = ["Product", "ST", "Period Begin", "Qty Reimbursed", "Scripts", "Paid USD"]
    rows = [[r.drug, r.state, r.quarter_start.strftime("%m/%d/%Y"), f"{r.units}", str(r.prescriptions), f"{r.dollars}"]
            for r in s.itertuples()]
    pdf = FPDF(orientation="P", format="Letter")
    pdf.set_auto_page_break(False)
    w = (pdf.w - 20) / len(header)
    for start in range(0, len(rows), ROWS_PER_PAGE):
        pdf.add_page()
        if start == 0:
            pdf.set_font("Helvetica", "B", 13)
            pdf.cell(0, 8, "New Jersey Medicaid - Chronic Care Drug Utilization Report", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 9)
            pdf.cell(0, 6, "Quarterly totals 2015-2025. Source: CMS State Drug Utilization Data.", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(3)
        pdf.set_font("Helvetica", "B", 9)
        for h in header:
            pdf.cell(w, 7, h, border=1)
        pdf.ln()
        pdf.set_font("Helvetica", "", 9)
        for r in rows[start:start + ROWS_PER_PAGE]:
            for v in r:
                pdf.cell(w, 6, v, border=1)
            pdf.ln()
    pdf.output(str(PACK / "NJ_chronic_care_demand.pdf"))
    return len(rows), pdf.pages_count


def ca_parquet(d: pd.DataFrame):
    s = d[d.state == "CA"]
    out = pd.DataFrame({"drug_name": s.drug.values, "state_cd": s.state.values,
                        "qtr_start_dt": s.quarter_start.dt.date.values, "units_reimbursed": s.units.values,
                        "rx_cnt": s.prescriptions.values, "amt_reimbursed_usd": s.dollars.values})
    out.to_parquet(PACK / "CA_chronic_care_demand.parquet", index=False)
    return len(out)


def stock_json(s: pd.DataFrame):
    recs = [{"item": {"name": r.drug, "state": r.state},
             "inventory": {"qty_on_hand": r.on_hand, "replenish_lead_days": int(r.lead_time_days),
                           "min_level": r.current_min, "max_level": r.current_max},
             "unit_cost_usd": r.unit_price}
            for r in s.sort_values(["state", "drug"]).itertuples()]
    doc = {"notice": NOTE, "as_of": "2025-12-31", "data": recs}
    (PACK / "stock_chronic_care_SIMULATED.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return len(recs)


def recount_tsv(s: pd.DataFrame):
    """A later count: 6 items whose on-hand dropped to ~3-10 days of use (likely to trigger orders)."""
    rng = np.random.default_rng(7)
    pick = s.sample(6, random_state=7).sort_values(["state", "drug"])
    with open(PACK / "stock_recount_SIMULATED.tsv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["Location", "SKU Description", "Counted On Hand", "Lead Time Days", "Reorder Min", "Reorder Max",
                    "Unit Cost", "Note"])
        for r in pick.itertuples():
            on_hand = round(r.avg_monthly_use / 30 * rng.uniform(3, 10))
            w.writerow([r.state, r.drug, on_hand, int(r.lead_time_days), r.current_min, r.current_max, r.unit_price,
                        "SIMULATED recount"])
    return len(pick)


def errors_csv(d: pd.DataFrame):
    s = d[d.state == "NY"]
    rows = [[r.drug, r.state, f"{r.Year}-Q{r.Quarter}", r.units, r.prescriptions, r.dollars] for r in s.itertuples()]
    bad = [["METFORMIN", "TX", "2024-Q3", 1000, 10, 50.0],          # state not in scope
           ["GABAPENTIN", "NY", "2024-Q5", 1000, 10, 50.0],         # no such quarter
           ["AMLODIPINE", "NY", "2024-Q2", "n/a", 10, 50.0],        # units not a number
           ["", "NY", "2024-Q2", 500, 5, 20.0],                     # missing drug
           ["LEVOTHYROX", "NY", "2024-Q2", -250, 4, 12.0],          # negative units
           ["ELIQUIS", "NY", "1875-Q1", 900, 9, 3000.0],            # implausible year
           ["JARDIANCE", "NY", "", 700, 7, 4000.0],                 # missing quarter
           rows[0]]                                                 # exact duplicate of the first row
    with open(PACK / "NY_demand_with_errors.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="|")
        w.writerow(["DrugName", "StateAbbr", "YearQtr", "UnitsPaid", "NumRx", "AmountPaid"])
        w.writerows(rows[:len(rows) // 2] + bad + rows[len(rows) // 2:])
    return len(rows), len(bad)


def main():
    PACK.mkdir(parents=True, exist_ok=True)
    d = demand()
    s = stock(d)
    print("drugs x states:", d.groupby(["state", "drug"]).ngroups, "| quarters per series:",
          d.groupby(["state", "drug"]).size().describe()[["min", "max"]].to_dict())
    print("NY csv rows", ny_csv(d))
    print("NJ pdf rows/pages", nj_pdf(d))
    print("CA parquet rows", ca_parquet(d))
    print("stock json rows", stock_json(s))
    print("stock recount rows", recount_tsv(s))
    print("NY errors csv good/bad rows", errors_csv(d))
    d[["state", "drug", "quarter_start", "units", "prescriptions", "dollars"]].to_parquet(OUT / "test_pack_demand_truth.parquet")


if __name__ == "__main__":
    main()
