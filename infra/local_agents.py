"""Serve the four agent services locally over A2A, one process each (same code as the Cloud Run services).
usage: python infra/local_agents.py     (Ctrl+C stops them)   ports: data-steward 8101, forecaster 8102,
stock-planner 8103, transport 8104. Orchestrator settings `agents.<name>.url` default to these."""
import os, pathlib, subprocess, sys, time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
PORTS = {"data-steward": 8101, "forecaster": 8102, "stock-planner": 8103, "transport": 8104}
procs = []
try:
    for name, port in PORTS.items():
        env = {**os.environ, "PYTHONPATH": str(ROOT), "A2A_HOST": "localhost", "A2A_PORT": str(port), "A2A_PROTOCOL": "http"}
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--port", str(port), "--log-level", "warning"],
                                      cwd=ROOT / "services" / name, env=env))
    for name, port in PORTS.items():
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://localhost:{port}/healthz", timeout=1); print(f"{name} up on {port}", flush=True); break
            except Exception:
                time.sleep(1)
    print("all agents up", flush=True)
    for p in procs:
        p.wait()
finally:
    for p in procs:
        p.terminate()
