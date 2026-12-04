"""Write docs/openapi.json from the orchestrator app (the contract for the UI team): python infra/export_openapi.py
services/orchestrator/tests/test_guards.py::test_openapi_up_to_date fails when the API changed and this was not re-run."""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "openapi.json"


def spec() -> dict:
    for p in (str(ROOT / "services" / "orchestrator"), str(ROOT)):
        if p not in sys.path:
            sys.path.insert(0, p)
    import api
    return api.app.openapi()


def render() -> str:
    return json.dumps(spec(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    OUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(spec()['paths'])} paths)")
