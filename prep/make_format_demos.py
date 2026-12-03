"""Generate the non-xlsx demo upload files in data/demo/formats/ from data/demo/demand_NJ.xlsx and stock_levels.xlsx.

Same header text as the xlsx (so layout fingerprints match), values identical (no rounding); title rows are dropped.
Outputs: demand_NJ.{csv,json,parquet,pdf}, stock_levels.tsv (all three state sheets stacked; each row already has a
State column), demand_regional.json (same NJ data, different field names, to demo Gemini mapping a new layout).
Run: .venv/Scripts/python prep/make_format_demos.py   (needs openpyxl, pandas, pyarrow, fpdf2; see requirements-dev.txt)
"""
import csv
import json
from datetime import date, datetime
from pathlib import Path

import openpyxl
import pandas as pd
from fpdf import FPDF

ROOT = Path(__file__).resolve().parent.parent
SRC, OUT = ROOT / "data" / "demo", ROOT / "data" / "demo" / "formats"
ROWS_PER_PAGE = 45


def table(ws, header_first_cell: str):
    rows = list(ws.iter_rows(values_only=True))
    h = next(i for i, r in enumerate(rows) if r[0] == header_first_cell)
    return list(rows[h]), [list(r) for r in rows[h + 1:] if any(v is not None for v in r)]


def cell(v):
    return v.date().isoformat() if isinstance(v, datetime) else v


def write_pdf(path: Path, header: list[str], rows: list[list]):
    pdf = FPDF(orientation="L", format="A4")
    pdf.set_auto_page_break(False)
    w = (pdf.w - 20) / len(header)
    for start in range(0, len(rows), ROWS_PER_PAGE):
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 9)
        for h in header:
            pdf.cell(w, 7, h, border=1)
        pdf.ln()
        pdf.set_font("Helvetica", "", 9)
        for r in rows[start:start + ROWS_PER_PAGE]:
            for v in r:
                pdf.cell(w, 6, str(v), border=1)
            pdf.ln()
    pdf.output(str(path))
    return pdf.pages_count


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.load_workbook(SRC / "demand_NJ.xlsx", data_only=True)
    header, rows = table(wb.active, "Period Beginning")
    rows = [[cell(v) for v in r] for r in rows]
    with open(OUT / "demand_NJ.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    recs = [dict(zip(header, r)) for r in rows]
    (OUT / "demand_NJ.json").write_text(json.dumps(recs, indent=1), encoding="utf-8")
    df = pd.DataFrame(rows, columns=header)
    df[header[0]] = pd.to_datetime(df[header[0]])
    df.to_parquet(OUT / "demand_NJ.parquet", index=False)
    pages = write_pdf(OUT / "demand_NJ.pdf", header, rows)

    reg = [{"region": r[2], "product": r[1], "period": f"{date.fromisoformat(r[0]).year} Q{(date.fromisoformat(r[0]).month - 1) // 3 + 1}",
            "qty": r[4], "rx_count": r[3], "paid_usd": r[5]} for r in rows]
    (OUT / "demand_regional.json").write_text(json.dumps(reg, indent=1), encoding="utf-8")

    swb = openpyxl.load_workbook(SRC / "stock_levels.xlsx", data_only=True)
    shead, srows = None, []
    for ws in swb:
        shead, r = table(ws, "State")
        srows += r
    with open(OUT / "stock_levels.tsv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(shead)
        w.writerows(srows)
    print(f"demand rows {len(rows)}, pdf pages {pages}, stock rows {len(srows)}")


if __name__ == "__main__":
    main()
