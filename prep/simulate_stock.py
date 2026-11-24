"""Simulated stock levels per drug x state (fixed seed). Parameters come from calibration.json (defaults if no calibration)."""
import json
import numpy as np, pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from common import OUT, DEMO, STATES

cal = json.loads((OUT / "calibration.json").read_text())
d = pd.read_parquet(OUT / "demand_long.parquet")
rng = np.random.default_rng(42)
last4 = d.sort_values("quarter_start").groupby(["state", "drug"]).tail(4)
s = last4.groupby(["state", "drug"]).agg(units=("units", "sum"), dollars=("dollars", "sum")).reset_index()
s["avg_monthly_use"] = s.units / 12
s["unit_price"] = (s.dollars / s.units).round(4)
n = len(s)
s["on_hand"] = (s.avg_monthly_use * rng.uniform(cal["months_of_cover"]["min"], cal["months_of_cover"]["max"], n)).round(0)
s["lead_time_days"] = rng.integers(cal["lead_time_days"]["min"], cal["lead_time_days"]["max"] + 1, n)
s["current_min"] = (s.avg_monthly_use * cal["min_multiple"] * rng.uniform(0.7, 1.3, n)).round(0)
s["current_max"] = (s.avg_monthly_use * cal["max_multiple"] * rng.uniform(0.8, 1.2, n)).round(0)
s["current_max"] = np.maximum(s.current_max, s.current_min + 1)
s.to_parquet(OUT / "stock_truth.parquet")

NOTE = "SIMULATED DATA - stock levels, lead times, min and max are synthetic and for demonstration only. Demand is real CMS SDUD."
wb = Workbook(); wb.remove(wb.active)
for st in STATES:
    ws = wb.create_sheet(f"SIMULATED stock {st}")
    ws.append([NOTE]); ws["A1"].font = Font(bold=True, color="9C0006")
    ws.append([])
    ws.append(["State", "Drug", "On Hand", "Lead Time (days)", "Current Min", "Current Max", "Unit Price (USD)"])
    for c in ws[3]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="FFF2CC")
    for r in s[s.state == st].sort_values("drug").itertuples():
        ws.append([st, r.drug, r.on_hand, int(r.lead_time_days), r.current_min, r.current_max, r.unit_price])
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = 20
wb.save(DEMO / "stock_levels.xlsx")
print(len(s), "stock rows ->", "stock_levels.xlsx")
