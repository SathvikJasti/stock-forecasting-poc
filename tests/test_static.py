"""Static guard: pyflakes over shared/ and services/ must report no undefined names, redefinitions or
use-before-assignment. (A NameError in a rarely-run I/O wrapper once slipped through the unit tests.)
Unused imports/variables are NOT checked. Run from the repo root: .venv/Scripts/python -m pytest tests -q"""
import ast
import pathlib

import pytest
from pyflakes import checker, messages

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP_DIRS = {"__pycache__", "tests", ".venv"}

# message classes that mean a real bug (not style)
BAD = (messages.UndefinedName, messages.UndefinedLocal, messages.UndefinedExport, messages.RedefinedWhileUnused,
       messages.ImportShadowedByLoopVar, messages.DuplicateArgument, messages.ReturnOutsideFunction,
       messages.YieldOutsideFunction, messages.RaiseNotImplemented, messages.IsLiteral,
       messages.StringDotFormatMissingArgument, messages.PercentFormatMissingArgument)


def _files():
    out = []
    for base in (ROOT / "shared", ROOT / "services"):
        for p in base.rglob("*.py"):
            rel = p.relative_to(ROOT).parts
            if SKIP_DIRS & set(rel):
                continue
            if rel[0] == "services" and len(rel) > 2 and rel[2] in ("shared", "config"):   # deploy-time copies
                continue
            out.append(p)
    return sorted(out)


def test_files_found():
    assert len(_files()) > 30


@pytest.mark.parametrize("path", _files(), ids=lambda p: str(p.relative_to(ROOT)).replace("\\", "/"))
def test_pyflakes_no_bugs(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    found = [m for m in checker.Checker(tree, filename=str(path)).messages if isinstance(m, BAD)]
    assert not found, "\n".join(str(m) for m in found)
