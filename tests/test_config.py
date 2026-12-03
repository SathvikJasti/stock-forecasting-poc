"""Config loader tests + guard against hard-coded table/model names. Run from the repo root:
    .venv/Scripts/python -m pytest tests -q"""
import pathlib
import re

import pytest
import yaml

from shared import config

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("SERVICE_NAME", raising=False)
    monkeypatch.delenv("STOCKPOC_CONFIG", raising=False)
    config.settings.cache_clear()
    yield
    config.settings.cache_clear()


def test_deep_merge():
    a = {"x": {"a": 1, "b": {"c": 2}}, "l": [1], "k": 1}
    b = {"x": {"b": {"d": 3}, "e": 4}, "l": [2], "n": None}
    out = config.deep_merge(a, b)
    assert out == {"x": {"a": 1, "b": {"c": 2, "d": 3}, "e": 4}, "l": [2], "k": 1, "n": None}
    assert a["x"]["b"] == {"c": 2}      # inputs untouched


def test_backcompat_keys_with_all_services_merged():
    s = config.settings()
    assert s["project"] == "qi-ai-sbx" and s["bq_location"] == "us-central1" and s["model_location"] == "global"
    assert s["models"] == {"MODEL_PRO": "gemini-3.1-pro-preview", "MODEL_FLASH": "gemini-3.5-flash"}
    assert s["steward"]["min_confidence"] == 0.6 and s["steward"]["allowed_states"] == ["NY", "NJ", "CA"]
    assert s["steward"]["header_scan_rows"] == 30 and s["steward"]["sample_rows"] == 20
    assert s["forecast"]["model"] == "TimesFM 3.0" and s["forecast"]["horizon_quarters"] == 4
    assert s["forecast"]["confidence_level"] == 0.8
    assert s["planner"]["service_level"] == 0.95 and s["planner"]["review_days"] == 30
    assert s["planner"]["quarter_days"] == 91 and s["planner"]["z_p10_p90"] == 1.2816 and s["planner"]["as_of"] is None
    t = s["transport"]
    assert t["express_days"] == 2 and t["kg_per_short_ton"] == 907.185 and t["lane_distance_policy"] == "shared_air_median"
    assert t["ground_days_by_distance"][0] == {"max_mi": 150, "days": 1} and len(t["ground_days_by_distance"]) == 6
    assert t["benchmark_label"] == "benchmark: US national freight averages (BTS, CFS 2022)"
    o = s["orchestrator"]
    assert o["agents_mode"] == "local" and o["step_timeout_s"] == 900 and o["signed_url_minutes"] == 60
    assert o["local_ports"] == {"data-steward": 8101, "forecaster": 8102, "stock-planner": 8103, "transport": 8104}
    assert s["stock_defaults"]["max_multiple"] == 3.0 and s["services"][0] == "ui" and len(s["services"]) == 6
    assert "service" not in s and "include" not in s


def test_service_name_scopes_sections(monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "forecaster")
    s = config.settings()
    assert "forecast" in s and "steward" not in s and "planner" not in s and "transport" not in s
    assert s["service"]["model"] == "MODEL_FLASH" and s["project"] == "qi-ai-sbx"
    config.settings.cache_clear()
    monkeypatch.setenv("SERVICE_NAME", "transport")           # includes stock-planner (planner.as_of)
    s = config.settings()
    assert "transport" in s and "planner" in s and "forecast" not in s
    config.settings.cache_clear()
    monkeypatch.setenv("SERVICE_NAME", "orchestrator")        # includes forecaster, stock-planner, transport
    s = config.settings()
    assert {"orchestrator", "forecast", "planner", "transport"} <= set(s) and "steward" not in s
    assert s["service"]["model"] == "MODEL_PRO"


def test_service_cfg_and_retries():
    c = config.service_cfg("data-steward")
    assert c["model"] == "MODEL_FLASH" and c["prompt_file"] == "prompts/data-steward.md"
    assert c["retries"]["gemini"]["attempts"] == 6 and c["retries"]["bigquery"]["delays_s"] == [2, 4, 8, 15]
    assert c["retries"]["mapping_attempts"] == 3
    assert c["server"]["mcp_path"] == "/mcp" and c["deploy"]["memory"] == "1Gi" and c["deploy"]["timeout"] == 900
    assert config.service_cfg("orchestrator")["deploy"]["cpu_throttling"] is False
    assert config.retry_cfg("bigquery")["delays_s"] == [2, 4, 8, 15]      # SERVICE_NAME unset: orchestrator fallback
    with pytest.raises(KeyError):
        config.service_cfg("nope")


def test_prompts_exist_and_match_services():
    for name in ["data-steward", "forecaster", "stock-planner", "transport", "orchestrator"]:
        text = config.prompt(name)
        assert text.startswith("You are the") and not text.endswith("\n")
    assert "Call the process_files tool exactly once" in config.prompt("data-steward")
    with pytest.raises(KeyError):
        config.prompt("ui")


def test_table_and_agent_url_and_service_account():
    assert config.table("demand") == "qi-ai-sbx.stockpoc.demand"
    assert config.table_name("transport_options") == "transport_options"
    assert config.table("run_events") == "qi-ai-sbx.stockpoc.run_events"
    with pytest.raises(KeyError):
        config.table("nope")
    assert config.agent_url("data-steward") == "https://stockpoc-data-steward-246427074276.us-central1.run.app"
    assert config.service_account("orchestrator") == "stockpoc-orchestrator@qi-ai-sbx.iam.gserviceaccount.com"


def test_config_dir_accepts_directory_or_legacy_file_path(monkeypatch):
    monkeypatch.setenv("STOCKPOC_CONFIG", str(ROOT / "config"))
    assert config.config_dir() == ROOT / "config"
    monkeypatch.setenv("STOCKPOC_CONFIG", str(ROOT / "config" / "settings.yaml"))   # old style: file path -> its parent
    assert config.config_dir() == ROOT / "config"


def test_all_schema_tables_are_configured():
    from shared.schemas import BQ_SCHEMAS
    assert set(BQ_SCHEMAS) <= set(config.settings()["tables"])


def test_every_service_yaml_has_service_block_and_valid_includes():
    for p in (ROOT / "config" / "services").glob("*.yaml"):
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert "service" in d, p.name
        for inc in d.get("include") or []:
            assert (p.parent / f"{inc}.yaml").is_file()


# ----------------------------------------------------------------------------- guard: no hard-coded names in services

_TABLES = "demand|stock|forecast|plan|runs|layouts|transport_options|transport_benchmarks|run_events"
_FORBIDDEN = [
    (re.compile(rf"`(?:[\w.{{}}'\[\]()-]*\.)?(?:{_TABLES})`"), "backtick-quoted table name (use shared.config.table())"),
    (re.compile(r"gemini-", re.I), "model name (use config models)"),
    (re.compile(r"stockpoc-"), "service prefix (use config service_prefix / agent_url / service_account)"),
]


def _service_sources():
    for p in (ROOT / "services").rglob("*.py"):
        rel = p.relative_to(ROOT / "services").parts          # (service, ...)
        if "tests" in rel or "__pycache__" in rel or (len(rel) > 1 and rel[1] in ("shared", "config")):
            continue
        yield p


def test_no_hardcoded_tables_models_or_prefix_in_service_code():
    hits = []
    for p in _service_sources():
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            for rx, why in _FORBIDDEN:
                if rx.search(line):
                    hits.append(f"{p.relative_to(ROOT)}:{n}: {why}: {line.strip()[:100]}")
    assert not hits, "\n".join(hits)
