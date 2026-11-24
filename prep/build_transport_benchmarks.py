"""Transport benchmark table from CFS 2022 (pharma, SCTG 21) + BTS average freight revenue per ton-mile.

CFS data dictionary (verified): SCTG 21 = Pharmaceutical products; MODE 111 = For-hire truck, 14 = Air (includes truck and air);
SHIPMT_VALUE = dollars; SHIPMT_WGHT = pounds; SHIPMT_DIST_GC = great-circle miles; WGT_FACTOR = tabulation weight.
BTS Table 3-21 (current cents per ton-mile): 'Air carrier, domestic' and 'Truck' (general freight common carriers, mostly LTL).
Truck is 'U' (unavailable) for 2023-24, so the latest year with BOTH modes is 2022, which also matches CFS 2022.
value_per_kg is computed on all pharma shipments (both modes) so one order value converts to one weight for both modes.
"""
import sys
import numpy as np, pandas as pd
from common import PREP, OUT, CFG

LB_PER_KG = 2.20462262
df = pd.read_parquet(PREP / "input/cfs/pharma.parquet")
df = df[(df.SHIPMT_WGHT > 0) & (df.SHIPMT_DIST_GC > 0) & (df.SHIPMT_VALUE >= 0) & (df.WGT_FACTOR > 0)]

def wmedian(x, w):
    o = np.argsort(x.values); x, w = x.values[o], w.values[o]
    return float(x[np.searchsorted(np.cumsum(w), w.sum() / 2)])

bts = pd.read_excel(PREP / "input/bts/table_03_21.xlsx", sheet_name="3-21", header=None)
years = bts.iloc[1].astype(str).str.replace(r"\(R\)\s*", "", regex=True).str.strip()
def bts_cost(label, year="2022"):
    row = bts[bts[0].astype(str).str.startswith(label)].iloc[0]
    return float(row[years[years == year].index[0]]) / 100.0   # cents -> USD per ton-mile
cost = {"truck": bts_cost("Truck"), "air": bts_cost("Air carrier, domestic")}

allp = df[df.MODE.isin(["111", "14"])]
vpk = (allp.SHIPMT_VALUE * allp.WGT_FACTOR).sum() / ((allp.SHIPMT_WGHT / LB_PER_KG) * allp.WGT_FACTOR).sum()
rows = []
for mode, code in [("truck", "111"), ("air", "14")]:
    m = df[df.MODE == code]
    own_vpk = (m.SHIPMT_VALUE * m.WGT_FACTOR).sum() / ((m.SHIPMT_WGHT / LB_PER_KG) * m.WGT_FACTOR).sum()
    print(f"{mode}: n={len(m):,} shipments; weighted median dist={wmedian(m.SHIPMT_DIST_GC, m.WGT_FACTOR):.0f} mi; "
          f"mode-specific value/kg=${own_vpk:,.0f}")
    rows.append(dict(mode=mode, cost_per_ton_mile_usd=round(cost[mode], 4),
                     median_distance_mi=round(wmedian(m.SHIPMT_DIST_GC, m.WGT_FACTOR), 1),
                     value_per_kg_usd=round(vpk, 2), source=CFG["transport"]["benchmark_label"]))
res = pd.DataFrame(rows)
res.to_csv(OUT / "transport_benchmarks.csv", index=False)
print(res.to_string(index=False))
print("air/truck cost-per-ton-mile ratio:", round(cost["air"] / cost["truck"], 1))

if "--load" in sys.argv:
    sys.path.insert(0, str(PREP.parent))
    from shared.bq import BigQuerySink
    sink = BigQuerySink(); sink.ensure_tables()
    sink.client.query(f"DELETE FROM `{sink._t('transport_benchmarks')}` WHERE TRUE").result()   # truncate, keep schema
    n = sink.insert("transport_benchmarks", res.to_dict("records"))
    print("loaded", n, "rows into", sink._t("transport_benchmarks"))
