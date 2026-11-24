import pathlib
import sys

SERVICE = pathlib.Path(__file__).resolve().parents[1]
ROOT = SERVICE.parents[1]
for p in (str(SERVICE), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)
