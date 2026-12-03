"""v2 workspace tools: ingest_file (stage a file once, quality report) and assemble_run (later file wins)."""
import ast
import pathlib
import re
from datetime import date

import pytest
from openpyxl import Workbook

import tools
from shared import progress
from shared.bq import LocalSink

DEMO = pathlib.Path(__file__).resolve().parents[3] / "data" / "demo"
GUESS = {   # header text -> target field (stands in for Gemini; covers the demo layouts too)
    "state": "state", "state code": "state", "st": "state",
    "drug": "drug", "product": "drug", "drug name": "drug",
    "quarter start": "quarter_start", "period beginning": "quarter_start", "qtr": "quarter_start",
    "units": "units", "units dispensed": "units", "units reimbursed": "units",
    "prescriptions": "prescriptions", "total rx": "prescriptions", "rx count": "prescriptions",
    "dollars": "dollars", "reimbursed ($)": "dollars", "amount reimbursed (usd)": "dollars",
    "on hand": "on_hand", "lead time (days)": "lead_time_days", "current min": "current_min",
    "current max": "current_max", "unit price (usd)": "unit_price",
}
D_HDR = ["State", "Drug", "Quarter Start", "Units"]
S_HDR = ["State", "Drug", "On Hand", "Lead Time (days)", "Unit Price (USD)"]


def fake_llm(confidence=0.9):
    calls = []

    def llm(prompt):
        calls.append(prompt)
        headers = ast.literal_eval(re.search(r"headers \(exact text\): (\[.*\])", prompt).group(1))
        return {"fields": [{"field": GUESS[h.lower()], "source_header": h, "confidence": confidence}
                           for h in headers if h.lower() in GUESS]}

    llm.calls = calls
    return llm


def _wb(path, sheets):
    """sheets: [(title, header, rows)]"""
    wb = Workbook()
    wb.remove(wb.active)
    for title, header, rows in sheets:
        ws = wb.create_sheet(title)
        ws.append(header)
        for r in rows:
            ws.append(r)
    wb.save(path)
    return str(path)


def _ingest(sink, llm, ws, fid, path):
    return tools._ingest(ws, fid, path, sink, llm)


# ------------------------------------------------------------------ pure helpers

def test_display_name_strips_upload_prefix():
    assert tools.display_name("gs://b/raw/ws-1/abcd1234abcd1234__demand_NY.xlsx", "abcd1234abcd1234") == "demand_NY.xlsx"
    assert tools.display_name("gs://b/raw/ws-1/other__x.xlsx", "abcd1234abcd1234") == "other__x.xlsx"


def test_quarantine_reasons_grouped_and_top():
    q = [{"reason": "unknown state 'TX'"}, {"reason": "unknown state 'ZZ'"}, {"reason": "duplicate key NY/A/2024-01-01"},
         {"reason": "not a number: 'abc'"}, {"reason": "duplicate key NY/B/2024-01-01"}, {"reason": "missing units"}]
    assert tools.quarantine_reasons(q, 2) == {"unknown state '...'": 2, "duplicate key": 2}
    assert tools.quarantine_reasons(q, 10)["missing units"] == 1


def test_pick_winners_later_file_wins_and_reports_overlaps():
    rows = [{"file_id": "a", "state": "NY", "drug": "X", "v": 1}, {"file_id": "a", "state": "NY", "drug": "Y", "v": 1},
            {"file_id": "b", "state": "NY", "drug": "X", "v": 2}, {"file_id": "c", "state": "NY", "drug": "X", "v": 3},
            {"file_id": "c", "state": "NJ", "drug": "Y", "v": 3}, {"file_id": "z", "state": "NY", "drug": "Y", "v": 9}]
    win, ov = tools.pick_winners(rows, ["a", "b", "c"], ["state", "drug"])
    assert sorted((r["state"], r["drug"], r["v"]) for r in win) == [("NJ", "Y", 3), ("NY", "X", 3), ("NY", "Y", 1)]
    assert ov == [{"file_id": "a", "overridden_by": "c", "keys": 1}, {"file_id": "b", "overridden_by": "c", "keys": 1}]
    win, ov = tools.pick_winners(rows, ["c", "b", "a"], ["state", "drug"])          # order decides
    assert {(r["drug"], r["state"]): r["v"] for r in win}[("X", "NY")] == 1
    assert ov == [{"file_id": "c", "overridden_by": "a", "keys": 1}, {"file_id": "b", "overridden_by": "a", "keys": 1}]


def test_merge_overlaps_sums_tables():
    parts = {"demand": [{"file_id": "a", "overridden_by": "b", "keys": 4}],
             "stock": [{"file_id": "a", "overridden_by": "b", "keys": 2}, {"file_id": "b", "overridden_by": "c", "keys": 1}]}
    assert tools.merge_overlaps(parts, ["a", "b", "c"]) == [
        {"file_id": "a", "overridden_by": "b", "keys": 6, "tables": {"demand": 4, "stock": 2}},
        {"file_id": "b", "overridden_by": "c", "keys": 1, "tables": {"stock": 1}}]


def test_assemble_sql_shape():
    sql = tools.assemble_sql()
    assert sql.count("INSERT INTO") == 2 and sql.count("DELETE FROM") == 2 and sql.count("IF EXISTS") == 2
    assert "ORDER BY pos DESC) = 1" in sql and "WITH OFFSET AS pos" in sql
    assert "PARTITION BY s.state, s.drug, s.quarter_start" in sql and "PARTITION BY s.state, s.drug ORDER" in sql
    for t in ("demand_staged", "stock_staged"):
        assert tools.table(t) in sql


# ------------------------------------------------------------------ ingest_file

def test_ingest_quality_report_and_idempotent(tmp_path):
    f = _wb(tmp_path / "fid1__d.xlsx", [("Demand", D_HDR, [("NY", "a", "2024 Q1", 1), ("NY", "a", "2024 Q2", 2),
                                                           ("TX", "a", "2024 Q3", 3), ("NJ", "b", "2023 Q4", 4),
                                                           ("NY", "a", "2024 Q1", 5), ("ZZ", "c", "2024 Q1", 1)])])
    sink, llm = LocalSink(), fake_llm()
    seen = []
    with progress.track(sink=lambda m, d, t: seen.append(m)):
        r = _ingest(sink, llm, "ws1", "fid1", f)
    assert seen and seen[-1].startswith("d.xlsx:")
    assert (r["status"], r["name"], r["kind"], r["rows_loaded"], r["rows_quarantined"]) == ("ok", "d.xlsx", "demand", 3, 3)
    assert r["states"] == ["NJ", "NY"] and r["quarters"] == {"min": "2023-10-01", "max": "2024-04-01"}
    assert r["quarantine_reasons"] == {"unknown state '...'": 2, "duplicate key": 1}
    assert r["mapping"]["source"] == "llm_proposed"
    assert r["mapping"]["fields"]["units"] == {"header": "Units", "confidence": 0.9}
    assert len(sink.tables["demand_staged"]) == 3
    assert {x["source_file"] for x in sink.tables["demand_staged"]} == {"d.xlsx"}
    r2 = _ingest(sink, llm, "ws1", "fid1", f)                        # re-ingest: replaced, known layout
    assert len(sink.tables["demand_staged"]) == 3 and len(llm.calls) == 1
    assert r2["mapping"]["source"] == "known_layout" and r2["mapping"]["fields"]["units"]["confidence"] is None
    _ingest(sink, llm, "ws2", "fid1", f)                             # other workspace: independent
    assert len(sink.tables["demand_staged"]) == 6


def test_ingest_mixed_file(tmp_path):
    f = _wb(tmp_path / "m.xlsx", [("Demand", D_HDR, [("CA", "a", "2024 Q1", 1)]),
                                  ("Stock", S_HDR, [("CA", "a", 10, 7, 1.5), ("CA", "b", -1, 7, 1.0)])])
    sink = LocalSink()
    r = _ingest(sink, fake_llm(), "ws", "m1", f)
    assert (r["status"], r["kind"], r["rows_loaded"], r["rows_quarantined"]) == ("ok", "mixed", 2, 1)
    assert [(s["sheet"], s["kind"], s["rows_loaded"]) for s in r["sheets"]] == [("Demand", "demand", 1), ("Stock", "stock", 1)]
    assert len(sink.tables["demand_staged"]) == 1 and len(sink.tables["stock_staged"]) == 1
    assert list(r["quarantine_reasons"]) == ["on_hand: Input should be greater than or equal to 0"]


def test_ingest_needs_review_writes_nothing(tmp_path):
    f = _wb(tmp_path / "d.xlsx", [("S", D_HDR, [("NY", "a", "2024 Q1", 1)])])
    sink = LocalSink()
    r = _ingest(sink, fake_llm(confidence=0.1), "ws", "x", f)
    assert r["status"] == "needs_review" and "low confidence" in r["message"] and not sink.tables["demand_staged"]


def test_ingest_no_valid_rows_reports_reasons(tmp_path):
    f = _wb(tmp_path / "d.xlsx", [("S", D_HDR, [("TX", "a", "2024 Q1", 1), ("NY", "a", "never", 1)])])
    sink = LocalSink()
    r = _ingest(sink, fake_llm(), "ws", "x", f)
    assert (r["status"], r["rows_quarantined"]) == ("failed", 2)
    assert r["quarantine_reasons"] == {"unknown state '...'": 1, "unrecognised quarter '...'": 1}


# ------------------------------------------------------------------ assemble_run (LocalSink path)

def _stage_two_stock_files(tmp_path, sink, llm):
    a = _wb(tmp_path / "a.xlsx", [("Stock", S_HDR, [("NY", "x", 10, 7, 1.0), ("NY", "y", 20, 7, 1.0)])])
    b = _wb(tmp_path / "b.xlsx", [("Stock", S_HDR, [("NY", "x", 99, 7, 1.0), ("NJ", "z", 5, 3, 2.0)])])
    d = _wb(tmp_path / "d.xlsx", [("Demand", D_HDR, [("NY", "x", "2024 Q1", 1), ("NY", "y", "2024 Q1", 2)])])
    for fid, p in (("A", a), ("B", b), ("D", d)):
        assert _ingest(sink, llm, "ws", fid, p)["status"] == "ok"


def test_assemble_later_file_wins(tmp_path):
    sink, llm = LocalSink(), fake_llm()
    _stage_two_stock_files(tmp_path, sink, llm)
    r = tools._assemble("ws-v1", "ws", ["D", "A", "B"], sink)
    assert (r["status"], r["demand_rows"], r["stock_rows"], r["series"]) == ("ok", 2, 3, 2)
    assert r["overlaps"] == [{"file_id": "A", "overridden_by": "B", "keys": 1, "tables": {"stock": 1}}]
    on_hand = {(x["state"], x["drug"]): (x["on_hand"], x["source_file"]) for x in sink.tables["stock"]}
    assert on_hand[("NY", "X")] == (99.0, "b.xlsx") and on_hand[("NY", "Y")] == (20.0, "a.xlsx")
    assert all(x["run_id"] == "ws-v1" for x in sink.tables["stock"])
    r = tools._assemble("ws-v1", "ws", ["D", "B", "A", "missing"], sink)       # re-assemble: replaced, A wins now
    assert sink.count("stock", "ws-v1") == 3 and r["missing_file_ids"] == ["missing"]
    assert {(x["state"], x["drug"]): x["on_hand"] for x in sink.tables["stock"]}[("NY", "X")] == 10.0
    r = tools._assemble("ws-v2", "ws", ["A"], sink)                               # no demand: empty
    assert (r["status"], r["demand_rows"], r["stock_rows"]) == ("empty", 0, 2) and sink.count("stock", "ws-v1") == 3


@pytest.mark.skipif(not (DEMO / "demand_CA.xlsx").exists(), reason="demo files not generated")
def test_demo_files_ingest_and_assemble():
    sink, llm = LocalSink(), fake_llm()
    names = ["demand_NY.xlsx", "demand_NJ.xlsx", "demand_CA.xlsx", "stock_levels.xlsx"]
    out = [tools._ingest("ws", n, str(DEMO / n), sink, llm) for n in names]
    assert [r["status"] for r in out] == ["ok"] * 4, out
    assert [r["kind"] for r in out] == ["demand"] * 3 + ["stock"]
    r = tools._assemble("ws-v1", "ws", names, sink)
    assert (r["demand_rows"], r["stock_rows"], r["series"], r["overlaps"]) == (3960, 90, 90, [])
    assert min(x["quarter_start"] for x in sink.tables["demand"]) == date(2015, 1, 1).isoformat()
