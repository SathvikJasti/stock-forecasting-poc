"""readers.py: every format of the same data gives the same parsed rows and the same fingerprint."""
import json
import pathlib

import pandas as pd
import pytest

import readers
import tools
from shared.bq import LocalSink
from test_workspace import fake_llm

DEMO = pathlib.Path(__file__).resolve().parents[3] / "data" / "demo"
HDR = ["Period Beginning", "Product", "State Code", "Total Rx", "Units Dispensed", "Reimbursed ($)"]


@pytest.fixture(scope="module")
def nj() -> pd.DataFrame:
    """First 60 rows of the demo xlsx (title-free layout), dates as datetime."""
    return pd.read_excel(DEMO / "demand_NJ.xlsx").head(60)


def _pdf(path, header, rows, rows_per_page=25, repeat_header=True):
    from fpdf import FPDF

    pdf = FPDF(orientation="L")
    pdf.set_font("Helvetica", size=8)
    for start in range(0, len(rows), rows_per_page):
        pdf.add_page()
        pdf.cell(0, 8, "NJ Medicaid demand extract (title text, not a table)", new_x="LMARGIN", new_y="NEXT")
        with pdf.table() as t:
            if repeat_header or start == 0:
                r = t.row()
                for h in header:
                    r.cell(h)
            for row in rows[start:start + rows_per_page]:
                r = t.row()
                for c in row:
                    r.cell(str(c))
    pdf.output(str(path))
    return path


def _text_rows(df):
    return [[v.date().isoformat() if hasattr(v, "date") else repr(v) if isinstance(v, float) else str(v) for v in r]
            for r in df.itertuples(index=False)]


@pytest.fixture(scope="module")
def files(nj, tmp_path_factory) -> dict:
    d = tmp_path_factory.mktemp("formats")
    out = {"xlsx": d / "nj.xlsx", "csv": d / "nj.csv", "tsv": d / "nj.tsv", "json": d / "nj.json",
           "parquet": d / "nj.parquet", "pdf": d / "nj.pdf"}
    nj.to_excel(out["xlsx"], index=False)
    iso = nj.assign(**{"Period Beginning": nj["Period Beginning"].dt.strftime("%Y-%m-%d")})
    iso.to_csv(out["csv"], index=False)
    iso.to_csv(out["tsv"], index=False, sep="\t")
    nj.to_json(out["json"], orient="records", date_format="iso")          # '2015-01-01T00:00:00.000'
    nj.to_parquet(out["parquet"], index=False)
    _pdf(out["pdf"], HDR, _text_rows(nj))
    return {k: str(v) for k, v in out.items()}


def _parse(path):
    sheets = [s for s in tools._load_sheets(path) if s["headers"]]
    mapping = {"target": "demand", "fields": {"quarter_start": HDR[0], "drug": HDR[1], "state": HDR[2],
                                              "prescriptions": HDR[3], "units": HDR[4], "dollars": HDR[5]}}
    good, bad = [], []
    for s in sheets:
        g, b = tools.validate_table(s["headers"], s["data"], mapping)
        good += g
        bad += b
    return sheets, good, bad


@pytest.mark.parametrize("fmt", ["csv", "tsv", "json", "parquet", "pdf"])
def test_same_rows_and_fingerprint_as_xlsx(files, fmt):
    xs, xgood, xbad = _parse(files["xlsx"])
    sheets, good, bad = _parse(files[fmt])
    assert len(sheets) == 1, [s["sheet"] for s in sheets]       # pdf: 3 pages merged into one table
    assert tools.fingerprint(sheets[0]["headers"]) == tools.fingerprint(xs[0]["headers"])
    assert bad == [] and xbad == []
    assert good == xgood and len(good) == 60


def test_demo_format_files_match_xlsx_fingerprint():
    fdir = DEMO / "formats"
    if not fdir.exists():
        pytest.skip("data/demo/formats not generated")
    fp = tools.fingerprint(tools._load_sheets(str(DEMO / "demand_NJ.xlsx"))[0]["headers"])
    for f in sorted(fdir.glob("demand_NJ.*")):
        sheets = [s for s in tools._load_sheets(str(f)) if s["headers"]]
        assert [tools.fingerprint(s["headers"]) for s in sheets] == [fp], f.name


def test_row_labels(files):
    assert tools._load_sheets(files["csv"])[0]["data"][0][0] == 2                     # line 2
    assert tools._load_sheets(files["json"])[0]["data"][0][0] == 1                    # record 1
    pdf = tools._load_sheets(files["pdf"])[0]
    assert pdf["header_row"] == "page 1 row 1"
    assert pdf["data"][0][0] == "page 1 row 2"
    assert pdf["data"][25][0] == "page 2 row 2"                                       # repeated header dropped


def test_pdf_header_not_repeated_is_merged(nj, tmp_path):
    p = _pdf(tmp_path / "x.pdf", HDR, _text_rows(nj), rows_per_page=20, repeat_header=False)
    tabs = readers.read_tables("x.pdf", p.read_bytes())
    assert [t["sheet"] for t in tabs] == ["p1-t1"]
    assert len(tabs[0]["rows"]) == 61


def test_pdf_without_table_fails_cleanly(tmp_path):
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(0, 10, "Just a paragraph, no table here.")
    pdf.output(str(tmp_path / "scan.pdf"))
    with pytest.raises(readers.ReadError, match="no text table found"):
        readers.read_tables("scan.pdf", (tmp_path / "scan.pdf").read_bytes())


def test_ingest_reports_format_and_clean_failure(files, tmp_path):
    sink = LocalSink()
    assert tools._ingest("ws", "f1", files["csv"], sink, fake_llm())["format"] == "csv"
    bad = tmp_path / "f2__empty.pdf"
    bad.write_bytes(b"%PDF-1.4 garbage")
    r = tools._ingest("ws", "f2", str(bad), sink, fake_llm())
    assert r["status"] == "failed" and r["format"] == "pdf" and r["message"].startswith("not a readable PDF")


def test_known_layout_costs_no_llm_call_in_any_format(files):
    sink, llm = LocalSink(), fake_llm()
    # fake_llm does not know the NJ headers, so learn the layout through a stand-in mapping first
    fp = tools.fingerprint(HDR)
    sink.save_layouts({fp: {"target": "demand", "fields": {"quarter_start": HDR[0], "drug": HDR[1], "state": HDR[2],
                                                           "prescriptions": HDR[3], "units": HDR[4],
                                                           "dollars": HDR[5]}}})
    for i, fmt in enumerate(["xlsx", "csv", "tsv", "json", "parquet", "pdf"]):
        r = tools._ingest("ws", f"f{i}", files[fmt], sink, llm)
        assert r["status"] == "ok" and r["rows_loaded"] == 60 and r["format"] == fmt, r
        assert r["mapping"]["source"] == "known_layout"
    assert llm.calls == []


# ------------------------------------------------------------------ csv details


def test_delimiter_sniffing(tmp_path):
    for d in [";", "|", "\t", ","]:
        text = d.join(["State", "Drug", "Quarter Start", "Units"]) + "\n" + d.join(["NJ", "X", "2024 Q3", "1,234"]) + "\n"
        rows = readers.read_tables("a.csv", text.encode())[0]["rows"]
        assert rows[0] == ("State", "Drug", "Quarter Start", "Units"), d
    # sniffer cannot decide (one column) -> .tsv falls back to tab
    assert readers.sniff_delimiter("onlyonecolumn\nvalue\n", "tsv") == "\t"


def test_cp1252_fallback_and_text_numbers(tmp_path):
    text = "Note: Großhandel – quarterly\nState,Drug,Quarter Start,Units,Dollars\nNJ,CAFÉ,2024 Q3,\"1,234\",$5.10\n"
    rows = readers.read_tables("a.csv", text.encode("cp1252"))[0]["rows"]
    assert rows[2][1] == "CAFÉ"
    p = tmp_path / "a.csv"
    p.write_bytes(text.encode("cp1252"))
    s = tools._load_sheets(str(p))[0]
    assert s["header_row"] == 2                                     # title line skipped
    m = {"target": "demand", "fields": {"state": "State", "drug": "Drug", "quarter_start": "Quarter Start",
                                        "units": "Units", "dollars": "Dollars"}}
    good, bad = tools.validate_table(s["headers"], s["data"], m)
    assert bad == [] and good[0]["units"] == 1234.0 and good[0]["dollars"] == 5.10
    assert str(good[0]["quarter_start"]) == "2024-07-01"


# ------------------------------------------------------------------ json shapes


@pytest.mark.parametrize("obj", [
    [{"State": "NJ", "Drug": "X", "Quarter Start": "2024-07-01", "Units": 5}],
    {"data": [{"State": "NJ", "Drug": "X", "Quarter Start": "2024-07-01", "Units": 5}]},
    {"State": ["NJ"], "Drug": ["X"], "Quarter Start": ["2024-07-01"], "Units": [5]},
])
def test_json_shapes(obj):
    rows = readers.read_tables("a.json", json.dumps(obj).encode())[0]["rows"]
    assert rows == [("State", "Drug", "Quarter Start", "Units"), ("NJ", "X", "2024-07-01", 5)]


def test_json_nested_is_flattened():
    obj = [{"where": {"state": "NJ"}, "drug": "X", "q": "2024 Q3", "units": None}]
    rows = readers.read_tables("a.json", json.dumps(obj).encode())[0]["rows"]
    assert rows == [("drug", "q", "units", "where.state"), ("X", "2024 Q3", None, "NJ")]   # json_normalize: nested last


# ------------------------------------------------------------------ failures


@pytest.mark.parametrize("name,data,msg", [
    ("a.csv", b"", "empty"),
    ("a.csv", b"   \n\n", "empty"),
    ("a.json", b"{not json", "not valid JSON"),
    ("a.json", b"[1, 2, 3]", "no records"),
    ("a.json", b'{"a": 1}', "JSON must be"),
    ("a.parquet", b"PAR1 nonsense", "Parquet"),
    ("a.pdf", b"hello", "not a readable PDF"),
    ("a.xlsx", b"PK\x03\x04 garbage", "cannot read the file as .xlsx"),
    ("a.docx", b"anything", "unsupported file type '.docx'"),
])
def test_bad_files_fail_cleanly(name, data, msg):
    with pytest.raises(readers.ReadError, match=msg):
        readers.read_tables(name, data)


def test_max_bytes(monkeypatch):
    real = readers._cfg

    def small():
        c = dict(real())
        c["max_bytes"] = 10
        return c

    monkeypatch.setattr(readers, "_cfg", small)
    with pytest.raises(readers.ReadError, match="limit"):
        readers.read_tables("a.csv", b"a,b,c\n1,2,3\n")


def test_garbage_csv_has_no_header(tmp_path):
    p = tmp_path / "f9__noise.csv"
    p.write_bytes(b"1,2,3\n4,5,6\n")
    r = tools._ingest("ws", "f9", str(p), LocalSink(), fake_llm())
    assert r["status"] == "failed" and "no sheet with a recognisable header row" in r["message"]


def test_extension():
    assert readers.extension("gs://b/raw/ws/f1__Demand NJ.CSV") == "csv"
    assert "xlsx" in readers.allowed_formats() and "pdf" in readers.allowed_formats()
