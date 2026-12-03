import pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shared.config import settings
CFG = settings()   # merged config/base.yaml + config/services/*.yaml
STATES = ["NY", "NJ", "CA"]
PREP = ROOT / "prep"
OUT = PREP / "output"
DEMO = ROOT / "data" / "demo"
OUT.mkdir(exist_ok=True, parents=True)
DEMO.mkdir(exist_ok=True, parents=True)
