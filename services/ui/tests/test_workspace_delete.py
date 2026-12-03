"""UI: "Delete chat" in the workspace header (confirm step), client call."""
import httpx

from test_workspaces import FakeClient, _app, _client


class DelClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.deleted = []

    def delete_workspace(self, ws_id):
        self.deleted.append(ws_id)


def test_client_delete_workspace():
    seen = []
    c = _client(lambda req: (seen.append((req.method, req.url.path)), httpx.Response(204))[1])
    c.delete_workspace("w")
    assert seen == [("DELETE", "/workspaces/w")]


def test_delete_chat_needs_confirmation_then_returns_home(monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "ui")
    fake = DelClient()
    at = _app(fake)
    at.button(key="del_btn").click().run()
    assert not at.exception, at.exception
    assert fake.deleted == [] and at.button(key="del_yes") is not None
    at.button(key="del_no").click().run()
    assert fake.deleted == [] and at.session_state["view"] == "workspace"
    at.button(key="del_btn").click().run()
    at.button(key="del_yes").click().run()
    assert not at.exception, at.exception
    assert fake.deleted == ["ws-1"]
    assert at.session_state["view"] == "home" and at.session_state["current"] is None
