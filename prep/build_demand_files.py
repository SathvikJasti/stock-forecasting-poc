"""Build one demand .xlsx per state from real SDUD quarterly data for the 30 chosen drugs.
Each file deliberately uses a different layout so the Data Steward has something to map:
  NY: clean headers.  NJ: different header names + column order.  CA: title rows above the header, quarters as '2024 Q3'.
Also writes prep/output/demand_long.parquet (the ground truth used by the stock simulator and row-count checks).
"""
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font
from common import PREP, OUT, DEMO, STATES

drugs = pd.read_csv(OUT / "drugs.csv").drug.tolist()
df = pd.read_parquet(PREP / "input/sdud_all.parquet")
df["drug"] = df["Product Name"].str.strip().str.upper()
df = df[df.drug.isin(drugs) & df.State.isin(STATES)]
d = (df.groupby(["State", "drug", "Year", "Quarter"])
       .agg(units=("Units Reimbursed", "sum"), prescriptions=("Number of Prescriptions", "sum"),
            dollars=("Total Amount Reimbursed", "sum")).reset_index())
d["quarter_start"] = pd.to_datetime(dict(year=d.Year, month=(d.Quarter - 1) * 3 + 1, day=1))
d["prescriptions"] = d.prescriptions.astype("int64")
d["units"] = d.units.round(3)
d["dollars"] = d.dollars.round(2)
d = d.sort_values(["State", "drug", "quarter_start"])
d[["State", "drug", "quarter_start", "units", "prescriptions", "dollars"]].rename(
    columns={"State": "state"}).to_parquet(OUT / "demand_long.parquet")

def write(path, rows, header, title_rows=(), date_cols=(), fmt=None):
    wb = Workbook(); ws = wb.active; ws.title = "Data"
    for t in title_rows:
        ws.append(t)
    ws.append(header)
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append(r)
    for i in date_cols:
        for row in ws.iter_rows(min_row=ws.max_row - len(rows) + 1, min_col=i, max_col=i):
            row[0].number_format = "yyyy-mm-dd"
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = 18
    wb.save(path)

for st in STATES:
    s = d[d.State == st]
    if st == "NY":      # clean
        rows = [[st, r.drug, r.quarter_start.to_pydatetime(), r.units, r.prescriptions, r.dollars] for r in s.itertuples()]
        write(DEMO / "demand_NY.xlsx", rows, ["State", "Drug", "Quarter Start", "Units", "Prescriptions", "Dollars"], date_cols=[3])
    elif st == "NJ":    # different names and column order
        rows = [[r.quarter_start.to_pydatetime(), r.drug, st, r.prescriptions, r.units, r.dollars] for r in s.itertuples()]
        write(DEMO / "demand_NJ.xlsx", rows,
              ["Period Beginning", "Product", "State Code", "Total Rx", "Units Dispensed", "Reimbursed ($)"], date_cols=[1])
    else:               # CA: title rows + '2024 Q3'
        rows = [[f"{r.Year} Q{r.Quarter}", r.drug, st, r.units, r.prescriptions, r.dollars] for r in s.itertuples()]
        write(DEMO / "demand_CA.xlsx", rows, ["Qtr", "Drug Name", "ST", "Units Reimbursed", "Rx Count", "Amount Reimbursed (USD)"],
              title_rows=[["California Medicaid - quarterly drug utilization extract"],
                          ["Source: CMS State Drug Utilization Data. Quarterly totals, FFS + managed care."], []])
    print(st, len(rows), "rows ->", f"demand_{st}.xlsx")
