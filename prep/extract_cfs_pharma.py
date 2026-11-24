"""Stream the CFS 2022 PUM CSV and keep pharma (SCTG 21) shipments only -> input/cfs/pharma.parquet."""
import pandas as pd, pathlib
src = pathlib.Path(__file__).parent / "input/cfs/cfs_2022_pums.csv"
out = pathlib.Path(__file__).parent / "input/cfs/pharma.parquet"
cols = ["SCTG", "MODE", "SHIPMT_VALUE", "SHIPMT_WGHT", "SHIPMT_DIST_GC", "WGT_FACTOR"]
parts, n = [], 0
for ch in pd.read_csv(src, usecols=cols, dtype=str, chunksize=2_000_000):
    n += len(ch)
    parts.append(ch[ch.SCTG == "21"])
df = pd.concat(parts)
for c in ["SHIPMT_VALUE", "SHIPMT_WGHT", "SHIPMT_DIST_GC", "WGT_FACTOR"]:
    df[c] = pd.to_numeric(df[c])
df.to_parquet(out)
print(f"scanned {n:,} rows; pharma rows {len(df):,}")
print(df.groupby("MODE").size().sort_values(ascending=False).head(10))
