import pathlib, yaml
ROOT = pathlib.Path(__file__).resolve().parents[1]
CFG = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text())
STATES = ["NY", "NJ", "CA"]
PREP = ROOT / "prep"
OUT = PREP / "output"
DEMO = ROOT / "data" / "demo"
OUT.mkdir(exist_ok=True, parents=True)
DEMO.mkdir(exist_ok=True, parents=True)
