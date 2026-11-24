"""Pick the 30 demo drugs from SDUD (pandas equivalent of the planned select_drugs.sql).

Header names verified against the real files (see CLAUDE.md): Utilization Type, State, NDC, Labeler Code,
Product Code, Package Size, Year, Quarter, Suppression Used, Product Name, Units Reimbursed,
Number of Prescriptions, Total Amount Reimbursed, Medicaid Amount Reimbursed, Non Medicaid Amount Reimbursed.

Rules
- states NY, NJ, CA; FFSU + MCOU summed; product = upper-cased, trimmed 'Product Name'.
- A (state, drug, quarter) is 'complete' if >=1 non-suppressed row exists AND the hidden prescriptions
  from suppressed rows (<= 10 each, CMS suppresses <11) are < 2% of reported prescriptions.
- Keep drugs complete in all 44 quarters (2015Q1-2025Q4) in all 3 states; top 30 by total units.
"""
import pandas as pd
from common import PREP, OUT, STATES

df = pd.read_parquet(PREP / "input/sdud_all.parquet")
df["drug"] = df["Product Name"].str.strip().str.upper()
df["q"] = df["Year"].astype(str) + "Q" + df["Quarter"].astype(str)
g = df.groupby(["State", "drug", "q"])
agg = g.agg(
    units=("Units Reimbursed", "sum"),
    rx=("Number of Prescriptions", "sum"),
    n_rows=("NDC", "size"),
    n_supp=("Suppression Used", "sum"),
).reset_index()
agg["n_ok"] = agg.n_rows - agg.n_supp
agg["hidden_rx_max"] = agg.n_supp * 10
agg["complete"] = (agg.n_ok > 0) & (agg.hidden_rx_max < 0.02 * agg.rx)

nq = df.q.nunique()
assert nq == 44, nq
per = agg.groupby(["State", "drug"]).agg(q_complete=("complete", "sum"), units=("units", "sum")).reset_index()
full = per[per.q_complete == nq]
ok = full.groupby("drug").filter(lambda x: set(x.State) == set(STATES))
tot = ok.groupby("drug").units.sum().sort_values(ascending=False)
top = tot.head(30)
res = top.rename("total_units").reset_index()
res["rank"] = range(1, len(res) + 1)
res.to_csv(OUT / "drugs.csv", index=False)
print(f"candidates complete in all 3 states x {nq} quarters: {len(tot)}")
print(res.to_string(index=False))
