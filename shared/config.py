"""Configuration loader.

Layout (config directory = $STOCKPOC_CONFIG, else ./config, else <repo>/config; a path to a file inside it is accepted
too and its parent is used):
    base.yaml               shared: project, region, bucket, models, tables, service_prefix, cloud_run_url_pattern ...
    services/<name>.yaml    one per service: a `service:` block (model, prompt_file, description, retries, server,
                            deploy), optional `include: [other-service, ...]`, plus legacy sections (steward, forecast,
                            planner, transport, orchestrator) holding that service's tunables
    prompts/<name>.md       agent instruction text (`service.prompt_file`)

settings() merge rule (deep merge, later wins; dicts merge key by key, everything else is replaced):
    SERVICE_NAME unset : base.yaml + every services/*.yaml (sorted by file name)   -> tests, prep, local tools
    SERVICE_NAME=x     : base.yaml + the services listed in x's `include:` (recursively) + services/x.yaml
In both cases the `service:` and `include:` keys are dropped from the merged dict (they are per service: use
service_cfg(name)); with SERVICE_NAME set, settings()["service"] is that service's own block.
"""
import os
import pathlib
from functools import lru_cache

import yaml

_REPO_CONFIG = pathlib.Path(__file__).resolve().parent.parent / "config"


def config_dir() -> pathlib.Path:
    """Directory that holds base.yaml."""
    env = os.environ.get("STOCKPOC_CONFIG")
    for c in (env, pathlib.Path.cwd() / "config", _REPO_CONFIG):
        if not c:
            continue
        p = pathlib.Path(c)
        if p.is_file() or p.suffix in (".yaml", ".yml"):   # back-compat: STOCKPOC_CONFIG used to point at settings.yaml
            p = p.parent
        if (p / "base.yaml").is_file():
            return p
    raise FileNotFoundError("config/base.yaml not found (set STOCKPOC_CONFIG to the config directory)")


def deep_merge(a: dict, b: dict) -> dict:
    """New dict: `a` overlaid with `b`. Nested dicts are merged, any other value in `b` replaces the one in `a`."""
    out = dict(a)
    for k, v in b.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _yaml(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _service_file(d: pathlib.Path, name: str) -> dict:
    p = d / "services" / f"{name}.yaml"
    if not p.is_file():
        raise KeyError(f"no config for service '{name}' ({p})")
    return _yaml(p)


def _sections(d: pathlib.Path, name: str, seen: tuple = ()) -> dict:
    """A service's legacy sections with its `include`d services merged underneath (service/include keys dropped)."""
    if name in seen:
        raise ValueError(f"circular include: {' -> '.join(seen + (name,))}")
    raw = _service_file(d, name)
    out: dict = {}
    for inc in raw.get("include") or []:
        out = deep_merge(out, _sections(d, inc, seen + (name,)))
    return deep_merge(out, {k: v for k, v in raw.items() if k not in ("service", "include")})


@lru_cache(maxsize=8)
def _build(dir_str: str, service: str | None) -> dict:
    d = pathlib.Path(dir_str)
    cfg = _yaml(d / "base.yaml")
    if service:
        cfg = deep_merge(cfg, _sections(d, service))
        cfg["service"] = service_cfg(service, d)
    else:
        for p in sorted((d / "services").glob("*.yaml")):
            cfg = deep_merge(cfg, _sections(d, p.stem))
    return cfg


def settings() -> dict:
    """Merged config (see module docstring). Cached per (config dir, SERVICE_NAME); settings.cache_clear() resets."""
    return _build(str(config_dir()), os.environ.get("SERVICE_NAME") or None)


settings.cache_clear = _build.cache_clear  # type: ignore[attr-defined]


def service_cfg(name: str | None = None, directory: pathlib.Path | None = None) -> dict:
    """The `service:` block of services/<name>.yaml (model, prompt_file, description, retries, server, deploy).
    `name` defaults to $SERVICE_NAME."""
    name = name or os.environ.get("SERVICE_NAME")
    if not name:
        raise ValueError("service name required (argument or SERVICE_NAME)")
    return dict(_service_file(directory or config_dir(), name).get("service") or {})


def table_name(name: str) -> str:
    """BigQuery table id (without project/dataset) for a logical table name."""
    try:
        return settings()["tables"][name]
    except KeyError:
        raise KeyError(f"unknown table '{name}' (see `tables:` in config/base.yaml)") from None


def table(name: str) -> str:
    """Fully qualified `project.dataset.table` for a logical table name (add backticks yourself in SQL)."""
    s = settings()
    return f"{s['project']}.{s['dataset']}.{table_name(name)}"


def prompt(name: str | None = None) -> str:
    """Instruction text of service `name` (default $SERVICE_NAME), read from its `prompt_file` under the config dir."""
    f = service_cfg(name).get("prompt_file")
    if not f:
        raise KeyError(f"service '{name}' has no prompt_file")
    return (config_dir() / f).read_text(encoding="utf-8").rstrip("\n")


def retry_cfg(kind: str, service: str | None = None) -> dict:
    """`retries.<kind>` of a service (default $SERVICE_NAME; falls back to the orchestrator's block when the service
    has none, e.g. in tests where SERVICE_NAME is unset)."""
    for svc in (service or os.environ.get("SERVICE_NAME"), "orchestrator"):
        if svc:
            r = (service_cfg(svc).get("retries") or {})
            if kind in r:
                return r[kind]
    raise KeyError(f"no retries.{kind} configured")


def agent_url(name: str) -> str:
    """Cloud Run URL of a service from `cloud_run_url_pattern` (no trailing slash)."""
    s = settings()
    return s["cloud_run_url_pattern"].format(prefix=s["service_prefix"], name=name, project_number=s["project_number"],
                                             region=s["region"]).rstrip("/")


def service_account(name: str) -> str:
    """Service account email of a service: <prefix><name>@<project>.iam.gserviceaccount.com."""
    s = settings()
    return f"{s['service_prefix']}{name}@{s['project']}.iam.gserviceaccount.com"
