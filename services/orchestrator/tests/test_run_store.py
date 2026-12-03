"""BigQueryRunStore write-behind: update() never blocks, the writer coalesces to the newest state, flush() is synchronous."""
import threading
import time

from runs import BigQueryRunStore


class _Job:
    def result(self):
        return None


class FakeClient:
    def __init__(self):
        self.sqls = []

    def query(self, sql, job_config=None):
        self.sqls.append(sql)
        return _Job()


class _Bq:
    class QueryJobConfig:
        def __init__(self, **kw):
            pass

    class ScalarQueryParameter:
        def __init__(self, *a):
            pass

    class ArrayQueryParameter:
        def __init__(self, *a):
            pass


class FakeSink:
    """query() takes `delay` seconds (a slow BigQuery) and records (sql, params)."""
    def __init__(self, delay=0.0):
        self.client, self.bq, self.delay = FakeClient(), _Bq, delay
        self.calls, self.lock = [], threading.Lock()
        self.active = 0
        self.max_active = 0

    def query(self, sql, **params):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(self.delay)
        with self.lock:
            self.active -= 1
            self.calls.append((sql, params))
        return []

    def updates(self):
        return [(s, p) for s, p in self.calls if s.startswith("UPDATE")]


def make(delay=0.0):
    sink = FakeSink(delay)
    return sink, BigQueryRunStore(sink)


def test_update_does_not_block_and_get_serves_memory():
    sink, st = make(delay=0.3)
    st.create("r1", ["gs://b/raw/r1/a.xlsx"])
    t0 = time.monotonic()
    for i in range(10):
        st.update("r1", steps=[{"step": "load", "status": f"s{i}"}])
    st.update("r1", status="running")
    assert time.monotonic() - t0 < 0.2
    r = st.get("r1")
    assert r["steps"][0]["status"] == "s9" and r["status"] == "running"
    assert r["files"] == ["gs://b/raw/r1/a.xlsx"]


def test_writes_are_coalesced_to_latest_state():
    sink, st = make(delay=0.2)
    st.create("r1", ["f"])
    for i in range(20):
        st.update("r1", steps=[{"n": i}])
    st.update("r1", status="completed", output_uri="gs://b/out.xlsx")
    st.flush("r1")
    ups = sink.updates()
    assert len(ups) <= 3                      # far fewer than 21 updates
    last_steps = [p["d"][1] for s, p in ups if "d" in p]
    assert last_steps[-1] == '[{"n": 19}]'
    assert any(p.get("s") == ("STRING", "completed") for s, p in ups)
    assert any(p.get("o") == ("STRING", "gs://b/out.xlsx") for s, p in ups)


def test_flush_is_synchronous_and_final():
    sink, st = make(delay=0.1)
    st.create("r1", ["f"])
    st.update("r1", steps=[{"x": 1}], status="completed")
    st.flush("r1")
    ups = sink.updates()
    assert ups and any(p.get("s") == ("STRING", "completed") for s, p in ups)
    n = len(sink.updates())
    st.flush("r1")                             # nothing pending: no extra write
    assert len(sink.updates()) == n


def test_writes_are_serialised():
    sink, st = make(delay=0.05)
    for r in ("a", "b", "c"):
        st.create(r, ["f"])
        for i in range(5):
            st.update(r, steps=[{"i": i}])
    for r in ("a", "b", "c"):
        st.flush(r)
    assert sink.max_active == 1


def test_steps_snapshot_is_copied():
    sink, st = make()
    st.create("r1", ["f"])
    steps = [{"status": "pending"}]
    st.update("r1", steps=steps)
    steps[0]["status"] = "mutated"
    assert st.get("r1")["steps"][0]["status"] == "pending"
    st.flush("r1")
    assert '"pending"' in sink.updates()[-1][1]["d"][1]


def test_failed_write_is_retried_by_flush():
    sink, st = make()
    boom = {"n": 1}
    orig = sink.query

    def flaky(sql, **p):
        if sql.startswith("UPDATE") and boom["n"] > 0:
            boom["n"] -= 1
            raise RuntimeError("bq down")
        return orig(sql, **p)
    sink.query = flaky
    st.create("r1", ["f"])
    st.update("r1", status="completed")
    time.sleep(0.3)                            # writer tries once and fails, re-queues
    st.flush("r1")
    assert any(p.get("s") == ("STRING", "completed") for s, p in sink.updates())
