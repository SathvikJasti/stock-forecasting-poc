import ast
import pathlib
import re
from datetime import date, datetime

import pytest
from openpyxl import Workbook

import tools
from shared.bq import LocalSink

DEMO = pathlib.Path(__file__).resolve().parents[3] / "data" / "demo"

# header text -> target field, used by the fake LLM (stands in for Gemini)
GUESS = {
    "state": "state", "state code": "state", "st": "state",
    "drug": "drug", "product": "drug", "drug name": "drug",
    "quarter start": "quarter_start", "period beginning": "quarter_start", "qtr": "quarter_start",
    "units": "units", "units dispensed": "units", "units reimbursed": "units",
    "prescriptions": "prescriptions", "total rx": "prescriptions", "rx count": "prescriptions",
    "dollars": "dollars", "reimbursed ($)": "dollars", "amount reimbursed (usd)": "dollars",
    "on hand": "on_hand", "lead time (days)": "lead_time_days", "current min": "current_min",
    "current max": "current_max", "unit price (usd)": "unit_price",
}


def fake_llm(confidence=0.95, drop=()):
    calls = []

    def llm(prompt: str) -> dict:
        calls.append(prompt)
        headers = ast.literal_eval(re.search(r"headers \(exact text\): (\[.*\])", prompt).group(1))
        fields = [{"field": GUESS[h.lower()], "source_header": h, "confidence": confidence}
                  for h in headers if h.lower() in GUESS and GUESS[h.lower()] not in drop]
        return {"fields": fields}

    llm.calls = calls
    return llm


# ------------------------------------------------------------------ parsing helpers

@pytest.mark.parametrize("v,exp", [
    ("2024 Q3", date(2024, 7, 1)), ("2024Q1", date(2024, 1, 1)), ("Q4 2023", date(2023, 10, 1)),
    ("2024-Q2", date(2024, 4, 1)), ("2024-08-15", date(2024, 7, 1)), ("11/20/2024", date(2024, 10, 1)),
    (datetime(2015, 1, 1), date(2015, 1, 1)), (date(2020, 6, 30), date(2020, 4, 1)),
])
def test_parse_quarter_ok(v, exp):
    assert tools.parse_quarter(v) == exp


@pytest.mark.parametrize("v", ["Q5 2024", "last year", "", None, 20240101, "1850-01-01"])
def test_parse_quarter_bad(v):
    with pytest.raises(ValueError):
        tools.parse_quarter(v)


def test_parse_number():
    assert tools.parse_number("1,234.50") == 1234.5
    assert tools.parse_number("$99") == 99.0
    assert tools.parse_number("(5)") == -5.0
    assert tools.parse_number(7) == 7.0
    assert tools.parse_number("") is None and tools.parse_number(None) is None
    with pytest.raises(ValueError):
        tools.parse_number("n/a")


def test_parse_state():
    assert tools.parse_state(" ny ") == "NY"
    assert tools.parse_state("California") == "CA"
    with pytest.raises(ValueError):
        tools.parse_state("TX")


# ------------------------------------------------------------------ header detection / fingerprint

def test_header_row_skips_title_rows():
    rows = [("Title",), ("Source: x",), (None,), ("Qtr", "Drug", "ST", "Units"), ("2015 Q1", "A", "CA", 5.0)]
    assert tools.detect_header_row(rows) == 3


def test_header_row_first_row():
    rows = [("State", "Drug", "Units"), ("NY", "A", 1.0)]
    assert tools.detect_header_row(rows) == 0


def test_header_row_none_when_no_header():
    assert tools.detect_header_row([(1, 2, 3), (4, 5, 6)]) is None


def test_fingerprint_ignores_case_and_spacing_but_not_order():
    a = tools.fingerprint(["State", "Drug  Name", "Units"])
    assert a == tools.fingerprint(["state", "drug name", "UNITS"])
    assert a != tools.fingerprint(["Drug  Name", "State", "Units"])


def test_detect_type():
    assert tools.detect_type(["State", "Drug", "Quarter Start", "Units", "Prescriptions", "Dollars"]) == "demand"
    assert tools.detect_type(["Qtr", "Drug Name", "ST", "Units Reimbursed", "Rx Count", "Amount Reimbursed (USD)"]) == "demand"
    assert tools.detect_type(["State", "Drug", "On Hand", "Lead Time (days)", "Current Min", "Current Max",
                              "Unit Price (USD)"], "SIMULATED stock NY") == "stock"
    assert tools.detect_type(["a", "b", "c"]) is None


# ------------------------------------------------------------------ mapping check (LLM output is never trusted blindly)

HEADERS = ["State", "Drug", "Quarter Start", "Units", "Prescriptions", "Dollars"]


def _prop(**over):
    base = {"state": ("State", .9), "drug": ("Drug", .9), "quarter_start": ("Quarter Start", .9), "units": ("Units", .9),
            "prescriptions": ("Prescriptions", .9), "dollars": ("Dollars", .9)}
    base.update(over)
    return {k: {"source": v[0], "confidence": v[1]} for k, v in base.items()}


def test_check_mapping_ok():
    m, problems = tools.check_mapping(_prop(), HEADERS, "demand", 0.6)
    assert not problems and m["fields"]["units"] == "Units"


def test_check_mapping_rejects_hallucinated_header():
    _, problems = tools.check_mapping(_prop(units=("Total Units", .9)), HEADERS, "demand", 0.6)
    assert any("unknown header" in p for p in problems)


def test_check_mapping_rejects_duplicate_use():
    _, problems = tools.check_mapping(_prop(dollars=("Units", .9)), HEADERS, "demand", 0.6)
    assert any("mapped to both" in p for p in problems)


def test_check_mapping_low_confidence_required():
    _, problems = tools.check_mapping(_prop(units=("Units", .3)), HEADERS, "demand", 0.6)
    assert any("low confidence" in p for p in problems)


def test_check_mapping_missing_required_and_optional_ok():
    _, problems = tools.check_mapping(_prop(quarter_start=(None, 0)), HEADERS, "demand", 0.6)
    assert any("quarter_start" in p for p in problems)
    _, problems = tools.check_mapping(_prop(dollars=(None, 0), prescriptions=(None, 0)), HEADERS, "demand", 0.6)
    assert not problems


# ------------------------------------------------------------------ row validation

DM = {"target": "demand", "fields": {"state": "State", "drug": "Drug", "quarter_start": "Quarter Start", "units": "Units",
                                     "prescriptions": "Prescriptions", "dollars": "Dollars"}}


def _rows(*rows):
    return [(i + 2, r) for i, r in enumerate(rows)]


def test_validate_table_quarantines_with_reasons():
    data = _rows(
        ("NY", "a", "2024 Q1", 10, 2, 5.0),        # ok (drug upper-cased)
        ("NY", "b", "2024 Q1", -4, 2, 5.0),        # negative units
        ("TX", "c", "2024 Q1", 4, 2, 5.0),         # unknown state
        ("NY", "d", "soon", 4, 2, 5.0),            # bad quarter
        ("NY", "e", "2024 Q1", "n/a", 2, 5.0),     # not a number
        ("NY", "a", "2024 Q1", 99, 2, 5.0),        # duplicate key
        ("NY", "", "2024 Q1", 4, 2, 5.0),          # missing drug
        ("NY", "f", "2024 Q2", 8, None, None),     # optional blanks are fine
    )
    good, bad = tools.validate_table(HEADERS, data, DM)
    assert [g["drug"] for g in good] == ["A", "F"]
    reasons = {b["row"]: b["reason"] for b in bad}
    assert "greater than or equal to 0" in reasons[3]
    assert "unknown state" in reasons[4]
    assert "unrecognised quarter" in reasons[5]
    assert "not a number" in reasons[6]
    assert "duplicate" in reasons[7]
    assert "missing drug" in reasons[8]
    assert good[1]["prescriptions"] is None and good[0]["quarter_start"] == date(2024, 1, 1)


def test_validate_table_stock_max_below_min():
    sm = {"target": "stock", "fields": {"state": "S", "drug": "D", "on_hand": "O", "lead_time_days": "L",
                                        "current_min": "MN", "current_max": "MX"}}
    h = ["S", "D", "O", "L", "MN", "MX"]
    good, bad = tools.validate_table(h, _rows(("NJ", "x", 5, 7, 10, 3), ("NJ", "y", 5, "7", 1, 3)), sm)
    assert len(good) == 1 and good[0]["lead_time_days"] == 7
    assert "current_max is below current_min" in bad[0]["reason"]


# ------------------------------------------------------------------ pipeline on workbooks

def _wb(path, header, rows, title_rows=()):
    wb = Workbook(); ws = wb.active
    for t in title_rows:
        ws.append(t)
    ws.append(header)
    for r in rows:
        ws.append(r)
    wb.save(path)
    return str(path)


def test_process_file_idempotent_and_layout_reuse(tmp_path):
    f = _wb(tmp_path / "d.xlsx", ["Qtr", "Drug Name", "ST", "Units Reimbursed"],
            [("2024 Q1", "a", "CA", 5.0), ("2024 Q2", "a", "CA", 6.0), ("2024 Q3", "a", "TX", 7.0)],
            title_rows=[["Extract"], []])
    sink, llm = LocalSink(), fake_llm()
    r1 = tools.process_file("run1", f, sink, llm)
    assert (r1["status"], r1["type"], r1["rows_loaded"], r1["rows_quarantined"], r1["mapping_source"]) == \
           ("loaded", "demand", 2, 1, "llm_proposed")
    r2 = tools.process_file("run1", f, sink, llm)
    assert r2["mapping_source"] == "known_layout" and len(llm.calls) == 1   # no second LLM call
    assert sink.count("demand", "run1") == 2                                 # not duplicated
    tools.process_file("run2", f, sink, llm)                                 # other run: independent rows
    assert sink.count("demand") == 4


def test_low_confidence_loads_nothing(tmp_path):
    f = _wb(tmp_path / "d.xlsx", ["State", "Drug", "Quarter Start", "Units"], [("NY", "a", "2024 Q1", 1)])
    sink = LocalSink()
    r = tools.process_file("r", f, sink, fake_llm(confidence=0.2))
    assert r["status"] == "needs_review" and sink.count("demand") == 0 and "low confidence" in r["message"]


def test_unmappable_required_field_loads_nothing(tmp_path):
    f = _wb(tmp_path / "d.xlsx", ["State", "Drug", "Quarter Start", "Units"], [("NY", "a", "2024 Q1", 1)])
    sink = LocalSink()
    r = tools.process_file("r", f, sink, fake_llm(drop=("units",)))
    assert r["status"] == "needs_review" and sink.count("demand") == 0


def test_same_file_other_files_untouched(tmp_path):
    a = _wb(tmp_path / "a.xlsx", ["State", "Drug", "Quarter Start", "Units"], [("NY", "x", "2024 Q1", 1)])
    b = _wb(tmp_path / "b.xlsx", ["State", "Drug", "Quarter Start", "Units"], [("NJ", "x", "2024 Q1", 2)])
    sink, llm = LocalSink(), fake_llm()
    tools.process_file("r", a, sink, llm); tools.process_file("r", b, sink, llm); tools.process_file("r", a, sink, llm)
    assert sink.count("demand", "r") == 2


class _CountingSink(LocalSink):
    """Counts table-modifying calls (BigQuery allows ~5 updates per table per 10 s)."""
    def __init__(self):
        super().__init__()
        self.writes = []

    def delete(self, table, run_id, source_files):
        self.writes.append(("delete", table))
        return super().delete(table, run_id, source_files)

    def insert(self, table, rows):
        self.writes.append(("insert", table))
        return super().insert(table, rows)

    def save_layouts(self, layouts):
        if layouts:
            self.writes.append(("save_layouts", "layouts"))
        return super().save_layouts(layouts)


def test_many_files_one_write_per_table(tmp_path, monkeypatch):
    hdr = ["State", "Drug", "Quarter Start", "Units"]
    files = [_wb(tmp_path / f"d{i}.xlsx", hdr, [(st, "x", "2024 Q1", i)]) for i, st in enumerate(["NY", "NJ", "CA"])]
    bad = _wb(tmp_path / "bad.xlsx", hdr, [("NY", "x", "2024 Q1", 1)])
    sink, llm = _CountingSink(), fake_llm()
    out = tools._process("r", files, sink, llm)
    assert [r["status"] for r in out] == ["loaded"] * 3 and sink.count("demand", "r") == 3
    assert sink.writes == [("delete", "demand"), ("insert", "demand"), ("save_layouts", "layouts")]
    assert len(llm.calls) == 1                                   # same layout across files: one mapping call
    sink.writes.clear()
    out = tools._process("r", files, sink, llm)                  # re-run: replaces, does not duplicate
    assert sink.count("demand", "r") == 3 and sink.writes == [("delete", "demand"), ("insert", "demand")]
    # one failing file does not block the others
    monkeypatch.setattr(tools, "_load_sheets", lambda s: (_ for _ in ()).throw(OSError("boom")) if s == bad
                        else tools_load(s))
    out = tools._process("r2", [files[0], bad], sink, llm)
    assert [r["status"] for r in out] == ["loaded", "failed"] and sink.count("demand", "r2") == 1


tools_load = tools._load_sheets


# ------------------------------------------------------------------ the four real demo files

@pytest.mark.skipif(not (DEMO / "demand_CA.xlsx").exists(), reason="demo files not generated")
def test_demo_files_row_counts():
    sink, llm = LocalSink(), fake_llm()
    out = {n: tools.process_file("demo", str(DEMO / n), sink, llm)
           for n in ["demand_NY.xlsx", "demand_NJ.xlsx", "demand_CA.xlsx", "stock_levels.xlsx"]}
    for n in ("demand_NY.xlsx", "demand_NJ.xlsx", "demand_CA.xlsx"):
        assert (out[n]["status"], out[n]["rows_loaded"], out[n]["rows_quarantined"]) == ("loaded", 1320, 0), out[n]
    assert (out["stock_levels.xlsx"]["status"], out["stock_levels.xlsx"]["rows_loaded"]) == ("loaded", 90)
    assert sink.count("demand") == 3960 and sink.count("stock") == 90
    ca = [r for r in sink.tables["demand"] if r["source_file"] == "demand_CA.xlsx"]
    assert min(r["quarter_start"] for r in ca) == "2015-01-01" and max(r["quarter_start"] for r in ca) == "2025-10-01"


def test_parallel_order_and_progress(tmp_path, monkeypatch):
    import time
    from shared import progress
    hdr = ["State", "Drug", "Quarter Start", "Units"]
    names = ["NY", "NJ", "CA", "NY"]
    files = [_wb(tmp_path / f"d{i}.xlsx", hdr, [(st, "x", "2024 Q1", i)]) for i, st in enumerate(names)]
    orig = tools._load_sheets
    # earlier files are slower, so completion order differs from input order
    monkeypatch.setattr(tools, "_load_sheets", lambda s: (time.sleep(0.3 - 0.08 * files.index(s)), orig(s))[1])
    lines = []
    with progress.track(sink=lambda m, d, t: lines.append((m, d, t))):
        out = tools._process("rp", files, LocalSink(), fake_llm())
    assert [r["file"] for r in out] == [f"d{i}.xlsx" for i in range(4)]
    msgs = [m for m, _, _ in lines]
    assert "Reading d0.xlsx" in msgs and any("validated 1 rows, 0 quarantined" in m for m in msgs)
    assert any(m.startswith("Loading demand (4 rows)") for m in msgs)
    assert all(d is not None and t == 4 for _, d, t in lines)           # every report carries done/total
    assert sorted(d for m, d, t in lines if "validated" in m) == [1, 2, 3, 4]
    assert sum("mapped by Gemini" in m for m in msgs) == 1 and sum("learned layout" in m for m in msgs) == 3


def test_gemini_call_reports_tokens(monkeypatch):
    import types as _t
    from shared import progress
    resp = _t.SimpleNamespace(text='{"fields": []}', usage_metadata=_t.SimpleNamespace(total_token_count=321))

    class _Client:
        def __init__(self, **kw):
            self.models = _t.SimpleNamespace(generate_content=lambda **kw: resp)

    import google.genai as genai
    monkeypatch.setattr(genai, "Client", _Client)
    monkeypatch.setattr(tools.auth, "credentials", lambda: None)
    monkeypatch.setenv("SERVICE_NAME", "data-steward")
    with progress.track() as t:
        assert tools._gemini_call("p") == {"fields": []}
    assert t.usage() == {"llm_calls": 1, "llm_tokens": 321}
    resp.usage_metadata = None
    with progress.track() as t:
        tools._gemini_call("p")
    assert t.usage() == {"llm_calls": 1, "llm_tokens": 0}
