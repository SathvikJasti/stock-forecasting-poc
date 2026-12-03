"""Serve the four agent services locally over A2A, one process each (same code as the Cloud Run services).
usage: python infra/local_agents.py [--orchestrator]     (Ctrl+C stops them)
Agent ports come from config (orchestrator.local_ports: data-steward 8101, forecaster 8102, stock-planner 8103,
transport 8104). --orchestrator also starts the orchestrator REST API (orchestrator.local_port, default 8100) so one
command brings up the whole local stack; then run the UI with: streamlit run services/ui/app.py --server.port 8501
(PYTHONPATH=repo root). Stop everything with infra/stop_local.sh."""
import os, pathlib, subprocess, sys, time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shared.config import settings  # noqa: E402

CONFIG_DIR = str(ROOT / "config")
PORTS = dict(settings()["orchestrator"]["local_ports"])
ORCH_PORT = int(settings()["orchestrator"].get("local_port", 8100))
WITH_ORCH = "--orchestrator" in sys.argv[1:]


def spawn(name: str, port: int, extra_env: dict | None = None) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(ROOT), "SERVICE_NAME": name, "STOCKPOC_CONFIG": CONFIG_DIR, **(extra_env or {})}
    return subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--port", str(port), "--log-level", "warning"],
                            cwd=ROOT / "services" / name, env=env)


def wait_up(name: str, port: int, path: str) -> None:
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://localhost:{port}{path}", timeout=1); print(f"{name} up on {port}", flush=True); return
        except Exception:
            time.sleep(1)
    print(f"WARNING: {name} did not answer on {port}", flush=True)


procs = []
try:
    for name, port in PORTS.items():
        procs.append(spawn(name, port, {"A2A_HOST": "localhost", "A2A_PORT": str(port), "A2A_PROTOCOL": "http"}))
    if WITH_ORCH:
        procs.append(spawn("orchestrator", ORCH_PORT, {"AGENTS_MODE": "local"}))
    for name, port in PORTS.items():
        wait_up(name, port, "/healthz")
    if WITH_ORCH:
        wait_up("orchestrator", ORCH_PORT, "/health")
    print("all up" + (f" (orchestrator on {ORCH_PORT})" if WITH_ORCH else ""), flush=True)
    for p in procs:
        p.wait()
finally:
    for p in procs:
        p.terminate()
