"""Fleet history is visible only to its authenticated owner and has no web write path."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routers import sessions


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, fields):
        return self

    async def __aiter__(self):
        for row in self.rows:
            yield row


@pytest.fixture
def web(monkeypatch):
    stamp = datetime(2026, 12, 19)
    rows = [dict(user_id="me", profile="fleet-historian-6552", title="First question",
                 created_at=stamp, updated_at=stamp, thread="fleet-example", state="done",
                 messages=[dict(role="user",content=q),
                           dict(role="assistant",content="Answer [1]",sources=[{"excerpt":"verbatim"}])])
            for q in ["First question", "Follow-up"]]
    collection = MagicMock()
    collection.find.side_effect = lambda query, fields: Cursor([
        {k:v for k,v in row.items() if k in fields}
        for row in rows if all(row[k] == value for k,value in query.items())])
    app = FastAPI()
    app.state.db = SimpleNamespace(client={"rag_fleet_historian_6552":{"fleet_ask_turns":collection}})
    monkeypatch.setattr(sessions.settings, "tenant_id", "quellex")
    monkeypatch.setattr(sessions.settings, "require_auth", True)
    user = SimpleNamespace(id="me", is_active=True)
    app.dependency_overrides[sessions.get_current_user] = lambda: user
    app.include_router(sessions.router, prefix="/sessions")
    with TestClient(app) as client:
        yield client, user


def test_owner_can_read_thread_with_quotes(web):
    client, user = web
    rows = client.get("/sessions?folder_id=fleet-ask").json()["sessions"]
    assert len(rows) == 1 and rows[0]["read_only"] and not rows[0]["messages"]
    thread = client.get("/sessions/fleet-example").json()
    assert thread["stats"]["total_messages"] == len(thread["messages"]) == 4
    assert thread["messages"][2]["content"] == "Follow-up"
    assert thread["messages"][3]["sources"][0]["excerpt"] == "verbatim"
    user.id = "someone-else"
    assert client.get("/sessions?folder_id=fleet-ask").json()["sessions"] == []
    assert client.get("/sessions/fleet-example").status_code == 404
    user.is_active = False
    assert client.get("/sessions?folder_id=fleet-ask").status_code == 404


@pytest.mark.parametrize("method,path", [
    ("PUT",""), ("DELETE",""), ("POST","/messages"),
    ("POST","/messages/stream"), ("DELETE","/messages"),
])
def test_read_only_even_for_owner(web, method, path):
    client, _ = web
    response = client.request(method, "/sessions/fleet-example" + path, json={"content":"extra","title":"renamed"})
    assert response.status_code == 403
