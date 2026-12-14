"""E2E of the session routes (sessions_api.py) against a running orchestrator, real pipeline:
  python infra/checks/e2e_sessions.py http://localhost:8100 data/demo
  python infra/checks/e2e_sessions.py https://stockpoc-orchestrator-246427074276.us-central1.run.app data/demo "$(gcloud auth print-identity-token)"
"""
import json
import pathlib
import sys
import time

import httpx

BASE, DEMO = sys.argv[1].rstrip("/"), pathlib.Path(sys.argv[2])
H = {"Authorization": f"Bearer {sys.argv[3]}"} if len(sys.argv) > 3 else {}
U = "e2e-sessions-user"
c = httpx.Client(base_url=BASE, headers=H, timeout=900)

s = c.post("/create_session", json={"user_id": U, "title": "Session API e2e"})
print("create", s.status_code, s.json())
sid = s.json()["session_id"]
files = [("files", (p.name, p.read_bytes())) for p in
         [DEMO / n for n in ("demand_NY.xlsx", "demand_NJ.xlsx", "demand_CA.xlsx", "stock_levels.xlsx")]]
t0 = time.time()
types = []
with c.stream("POST", "/query/stream", data={"user_id": U, "session_id": sid,
                                             "message": "Which drugs need express shipping and why?"},
              files=files) as r:
    print("stream status", r.status_code, r.headers.get("content-type"))
    for line in r.iter_lines():
        if line.startswith(":"):
            print(f"{time.time()-t0:6.1f}s keep-alive")
        if not line.startswith("data: "):
            continue
        e = json.loads(line[6:])
        types.append(e["type"])
        if e["type"] == "progress":
            if e["status"] in ("running", "done", "failed"):
                print(f"{time.time()-t0:6.1f}s progress {e['step']} {e['status']} {e.get('seconds')}")
        else:
            print(f"{time.time()-t0:6.1f}s", e["type"], json.dumps(e)[:400])
print("event types:", sorted(set(types)), "last:", types[-1])

q = c.post("/query", json={"user_id": U, "session_id": sid, "message": "How many series need ordering now?"})
print("query", q.status_code, json.dumps(q.json())[:500])
print("list_sessions", c.get(f"/list_sessions/{U}").json())
g = c.get(f"/get_session/{U}/{sid}").json()
print("get_session files", [(f["name"], f["status"]) for f in g["files"]], "versions",
      [(v["version"], v["status"], v["artifact"]) for v in g["versions"]], "messages", len(g["messages"]))
a = c.get(f"/list_artifacts/{U}/{sid}").json()
print("artifacts", a)
d = c.get(a["artifacts"][0]["url"])
print("get_artifact", d.status_code, d.headers.get("content-type"), d.headers.get("content-disposition"),
      len(d.content), d.content[:2])
print("other user", c.get(f"/get_session/other-user/{sid}").status_code)
print("delete", c.delete(f"/delete_session/{U}/{sid}").json())
print("after delete", c.get(f"/get_session/{U}/{sid}").status_code)
