"""Calibration (internal only). Looks for hospital files in prep/input/calibration/.
No calibration files were supplied, so this logs that and records the config/base.yaml defaults.
Output prep/output/calibration.json is INTERNAL: never copied to data/demo or into any client-facing output."""
import json, pathlib
from common import PREP, OUT, CFG
files = sorted(p for p in (PREP / "input/calibration").glob("*.xls*")) if (PREP / "input/calibration").exists() else []
if files:
    raise SystemExit(f"{len(files)} calibration file(s) found but parsing is not implemented yet; "
                     "decide on the layout first (PLAN: fall back to defaults if >45 min).")
d = CFG["stock_defaults"]
out = {"source": "config/base.yaml stock_defaults (no calibration files supplied)", **d}
(OUT / "calibration.json").write_text(json.dumps(out, indent=2))
print("No calibration files in prep/input/calibration; using config/base.yaml defaults:", out)
