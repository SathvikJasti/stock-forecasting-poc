"""Load config/settings.yaml. Search: $STOCKPOC_CONFIG, ./config/settings.yaml, <repo>/config/settings.yaml."""
import os
import pathlib
from functools import lru_cache

import yaml


@lru_cache(maxsize=1)
def settings() -> dict:
    here = pathlib.Path(__file__).resolve().parent
    candidates = [
        os.environ.get("STOCKPOC_CONFIG"),
        pathlib.Path.cwd() / "config" / "settings.yaml",
        here.parent / "config" / "settings.yaml",
    ]
    for c in candidates:
        if c and pathlib.Path(c).is_file():
            return yaml.safe_load(pathlib.Path(c).read_text())
    raise FileNotFoundError("config/settings.yaml not found")
