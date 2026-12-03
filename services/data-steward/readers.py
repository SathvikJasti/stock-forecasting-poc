"""File readers: one uploaded file (bytes) -> raw tables, whatever the format. No header detection, no typing beyond
what the format itself carries: text formats (csv/tsv/pdf) give strings, the parse_* helpers in tools.py do the rest.

read_tables(name, data) -> [{"sheet": str, "rows": [tuple, ...], "labels": [row label, ...]}]
- rows: every row of the table, header and title rows included (header detection runs on them unchanged)
- labels: one per row, used in quarantine messages: xlsx sheet row, csv/tsv line, json/parquet record number
  (0 = the column-name row), pdf "page N row M"
Limits come from config: base.yaml `accepted_formats`, services/data-steward.yaml `formats:`."""
import csv
import io
import json
import math
import pathlib
from datetime import date, datetime

from shared.config import settings


class ReadError(ValueError):
    """The file cannot be read as a table. The message is shown to the user as is."""


def _cfg() -> dict:
    return settings()["formats"]


def extension(name: str) -> str:
    """'gs://b/raw/ws/f1__demand.CSV' -> 'csv'."""
    return pathlib.PurePosixPath(name.replace("\\", "/")).suffix.lower().lstrip(".")


def allowed_formats() -> list[str]:
    """Extensions without the dot: base.yaml accepted_formats if set, else formats.allowed."""
    acc = settings().get("accepted_formats") or _cfg()["allowed"]
    return [a.lower().lstrip(".") for a in acc]


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or (isinstance(v, float) and math.isnan(v))


def _cell(v):
    """Normalise a cell: blank -> None, NaN -> None, strings stripped; other types kept."""
    if _blank(v):
        return None
    return v.strip() if isinstance(v, str) else v


def _table(sheet: str, rows: list, labels: list) -> dict:
    return {"sheet": sheet, "rows": [tuple(_cell(c) for c in r) for r in rows], "labels": list(labels)}


# --------------------------------------------------------------------------- xlsx


def _read_xlsx(data: bytes) -> list[dict]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), data_only=True)
    out = []
    for ws in wb.worksheets:
        rows = [tuple(r) for r in ws.iter_rows(values_only=True)]
        out.append({"sheet": ws.title, "rows": rows, "labels": list(range(1, len(rows) + 1))})
    return out


# --------------------------------------------------------------------------- csv / tsv


def decode(data: bytes) -> str:
    """Text in the first configured encoding that decodes cleanly (utf-8-sig, then cp1252 by default)."""
    for enc in _cfg()["csv"]["encodings"]:
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ReadError("cannot decode the file as text (tried " + ", ".join(_cfg()["csv"]["encodings"]) + ")")


def sniff_delimiter(text: str, ext: str) -> str:
    """csv.Sniffer over the first lines, restricted to the configured delimiters. If it cannot decide: tab for .tsv,
    else the fallback delimiter that splits the most lines into the same number (>1) of fields."""
    c = _cfg()["csv"]
    cands = c["fallback_delimiters"]
    sample = "\n".join(text.splitlines()[: c["sniff_lines"]])
    try:
        return csv.Sniffer().sniff(sample, delimiters="".join(cands)).delimiter
    except csv.Error:
        pass
    if ext == "tsv":
        return "\t"
    best, score = cands[0], -1
    lines = [ln for ln in sample.splitlines() if ln.strip()]
    for d in cands:
        counts = [len(next(csv.reader([ln], delimiter=d))) for ln in lines]
        multi = [n for n in counts if n > 1]
        s = max((multi.count(n) for n in set(multi)), default=0)
        if s > score:
            best, score = d, s
    return best


def _read_delimited(data: bytes, ext: str) -> list[dict]:
    text = decode(data)
    if not text.strip():
        raise ReadError("the file is empty")
    delim = sniff_delimiter(text, ext)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    rows, labels, prev = [], [], 0
    for rec in reader:
        rows.append(rec)
        labels.append(prev + 1)                 # line where the record starts (quoted fields may span lines)
        prev = reader.line_num
    return [_table("Data", rows, labels)]


# --------------------------------------------------------------------------- json


def _records(obj) -> list[dict]:
    """A list of records, {"data": [...]} (or any single key holding a list of records), or a dict of lists."""
    if isinstance(obj, list):
        recs = obj
    elif isinstance(obj, dict):
        lists = {k: v for k, v in obj.items() if isinstance(v, list)}
        recs_keys = [k for k, v in lists.items() if v and all(isinstance(x, dict) for x in v)]
        if "data" in recs_keys:
            recs = obj["data"]
        elif len(recs_keys) == 1:
            recs = obj[recs_keys[0]]
        elif lists and len(lists) == len(obj) and len({len(v) for v in lists.values()}) == 1:
            n = len(next(iter(lists.values())))
            recs = [{k: v[i] for k, v in obj.items()} for i in range(n)]
        else:
            raise ReadError("JSON must be a list of records, {\"data\": [records]} or a dict of equal-length lists")
    else:
        raise ReadError("JSON must be a list of records, {\"data\": [records]} or a dict of equal-length lists")
    if not recs or not all(isinstance(r, dict) for r in recs):
        raise ReadError("no records found in the JSON file")
    return recs


def _read_json(data: bytes) -> list[dict]:
    import pandas as pd

    try:
        obj = json.loads(decode(data))
    except json.JSONDecodeError as e:
        raise ReadError(f"not valid JSON: {e}") from None
    df = pd.json_normalize(_records(obj))       # nested objects -> "a.b" columns
    cols = [str(c) for c in df.columns]
    rows = [tuple(cols)] + [tuple(None if _blank(v) else v for v in r) for r in df.astype(object).itertuples(index=False)]
    return [_table("Data", rows, range(len(rows)))]


# --------------------------------------------------------------------------- parquet


def _read_parquet(data: bytes) -> list[dict]:
    import pyarrow.parquet as pq

    try:
        t = pq.read_table(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001 - pyarrow raises several types for a corrupt file
        raise ReadError(f"not a readable Parquet file: {e}") from None
    cols = [c.to_pylist() for c in t.columns]
    rows = [tuple(t.column_names)] + list(zip(*cols)) if cols else []
    rows = [tuple(_py(v) for v in r) for r in rows]
    return [_table("Data", rows, range(len(rows)))]


def _py(v):
    """pyarrow python values: datetimes/dates kept, Decimal -> float, NaN -> None (via _cell)."""
    if isinstance(v, (datetime, date, str, int, float)) or v is None:
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return str(v)


# --------------------------------------------------------------------------- pdf (text tables only)


def _norm_row(r) -> tuple:
    return tuple(" ".join(str(c).split()).lower() if c is not None else "" for c in r)


def _read_pdf(data: bytes) -> list[dict]:
    """pdfplumber extract_tables per page. A table continues the previous one when it has the same header, or when
    it is the first table on its page, the previous table ended its page and the column count matches (a header
    that is not repeated). Repeated header rows are dropped. Tables with fewer than formats.pdf.min_rows rows
    (header included) are skipped. Each resulting table is a sheet named p<page>-t<n>."""
    import pdfplumber

    min_rows = _cfg()["pdf"]["min_rows"]
    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001 - pdfminer raises several types for a corrupt file
        raise ReadError(f"not a readable PDF: {e}") from None
    merged: list[dict] = []          # {sheet, header, rows, labels, last_page, ended_page}
    with pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            tables = [t for t in (page.extract_tables() or []) if t and any(any(not _blank(c) for c in r) for r in t)]
            for tno, t in enumerate(tables, start=1):
                rows = [tuple(c.replace("\n", " ") if isinstance(c, str) else c for c in r) for r in t]
                labels = [f"page {pno} row {i}" for i in range(1, len(rows) + 1)]
                prev = merged[-1] if merged else None
                same_header = prev is not None and _norm_row(rows[0]) == prev["header"]
                headless = (prev is not None and tno == 1 and prev["last_page"] == pno - 1 and prev["ended_page"]
                            and len(rows[0]) == len(prev["header"]))
                if same_header or headless:
                    keep = [(r, lb) for r, lb in zip(rows, labels) if _norm_row(r) != prev["header"]]
                    prev["rows"] += [r for r, _ in keep]
                    prev["labels"] += [lb for _, lb in keep]
                    prev["last_page"] = pno
                    prev["ended_page"] = tno == len(tables)
                    continue
                merged.append({"sheet": f"p{pno}-t{tno}", "header": _norm_row(rows[0]), "rows": rows,
                               "labels": labels, "last_page": pno, "ended_page": tno == len(tables)})
    out = [_table(m["sheet"], m["rows"], m["labels"]) for m in merged if len(m["rows"]) >= min_rows]
    if not out:
        raise ReadError("no text table found (scanned PDFs are not supported)")
    return out


# --------------------------------------------------------------------------- dispatch

_READERS = {
    "xlsx": lambda d, e: _read_xlsx(d),
    "csv": _read_delimited,
    "tsv": _read_delimited,
    "json": lambda d, e: _read_json(d),
    "parquet": lambda d, e: _read_parquet(d),
    "pdf": lambda d, e: _read_pdf(d),
}


def read_tables(name: str, data: bytes) -> list[dict]:
    """Raw tables of one file, dispatched by extension. Raises ReadError (clean user message) on an unsupported
    format, a file over formats.max_bytes, an empty file or one that cannot be parsed."""
    ext = extension(name)
    allowed = allowed_formats()
    if ext not in allowed or ext not in _READERS:
        raise ReadError(f"unsupported file type '.{ext}' (accepted: " + ", ".join("." + a for a in allowed) + ")")
    if len(data) > _cfg()["max_bytes"]:
        raise ReadError(f"file is {len(data):,} bytes, over the {_cfg()['max_bytes']:,}-byte limit")
    if not data.strip():
        raise ReadError("the file is empty")
    try:
        return _READERS[ext](data, ext)
    except ReadError:
        raise
    except Exception as e:  # noqa: BLE001 - corrupt file: one clean message
        raise ReadError(f"cannot read the file as .{ext}: {e}") from None
