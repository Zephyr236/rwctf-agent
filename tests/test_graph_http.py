import json
import urllib.error
import urllib.request

import pytest

from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    GraphError,
    GraphStore,
    NotFoundError,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def service():
    clock = FakeClock()
    store = GraphStore(":memory:", clock=clock, intent_timeout=10, reason_timeout=10)
    server = GraphServer(store)
    base_url = server.start()
    yield server, store, GraphClient(base_url), clock
    server.stop()
    store.close()


def raw_request(url: str, method: str = "GET", body: bytes | None = None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_health_settings_and_unknown_endpoint(service) -> None:
    server, _store, client, _clock = service
    assert client.health() == {"status": "ok"}
    assert client.settings() == {"intent_timeout": 10.0, "reason_timeout": 10.0}
    status, body = raw_request(server.base_url + "/nope")
    assert status == 400 and "unknown endpoint" in json.loads(body)["error"]
    status, body = raw_request(server.base_url + "/projects/x/unknown", "POST", b"{}")
    assert status == 400
    status, body = raw_request(server.base_url + "/projects", "POST", b"{not-json")
    assert status == 400
    status, body = raw_request(server.base_url + "/projects", "POST", b"[]")
    assert status == 400


def test_full_http_lifecycle(service) -> None:
    _server, _store, client, _clock = service
    detail = client.create_project("ch1", "Title", "Origin", "Goal", hints=[{"content": "h", "creator": "dev"}])
    assert detail["project"]["id"] == "ch1"
    assert detail["project"]["bootstrap_enabled"] is True
    assert client.list_projects()[0]["fact_count"] == 2
    assert client.get_project("ch1")["project"]["title"] == "Title"
    yaml_text = client.export("ch1", "yaml")
    assert 'origin: "Origin"' in yaml_text
    assert client.export("ch1", "json")["project"]["goal"] == "Goal"
    hint = client.add_hint("ch1", "new hint", "dev")
    assert hint["content"] == "new hint"
    claimed = client.heartbeat_intent("ch1", "i001", "w1")
    assert claimed["worker"] == "w1"
    fact_result = client.conclude_intent("ch1", "i001", "w1", "fact one")
    assert fact_result["fact"]["id"] == "f001"
    intent = client.create_intent("ch1", ["f001"], "next step", "w1", worker="w1")
    assert intent["status"] == "working"
    assert client.heartbeat_intent("ch1", intent["id"], "w1")["worker"] == "w1"
    released = client.release_intent("ch1", intent["id"], "w1")
    assert released["status"] == "unclaimed"
    meta = client.claim_reason("ch1", "w1", "new_facts")
    assert meta["reason"]["worker"] == "w1"
    assert client.heartbeat_reason("ch1", "w1")["reason"]["worker"] == "w1"
    assert client.release_reason("ch1", "w1")["reason"] is None
    completed = client.complete_project("ch1", ["f001"], "done", "w1")
    assert completed["project"]["status"] == "completed"
    with pytest.raises(ForbiddenError):
        client.create_intent("ch1", ["f001"], "x", "w1")
    reopened = client.reopen_project("ch1", "wrong flag", "judge")
    assert reopened["project"]["status"] == "active"


def test_http_error_mapping(service) -> None:
    _server, _store, client, _clock = service
    with pytest.raises(NotFoundError, match="not found"):
        client.get_project("missing")
    client.create_project("ch1", "T", "O", "G")
    with pytest.raises(ConflictError):
        client.create_project("ch1", "T", "O", "G")
    with pytest.raises(BadRequestError, match="goal"):
        client.create_intent("ch1", ["goal"], "x", "c")
    client.heartbeat_intent("ch1", "i001", "w1")
    with pytest.raises(ConflictError):
        client.heartbeat_intent("ch1", "i001", "w2")
    status, _body = raw_request(client.base_url + "/projects/ch1/reason/bogus", "POST", b"{}")
    assert status == 400


def test_raise_for_unknown_status() -> None:
    from arena.graph.client import _raise_for

    with pytest.raises(GraphError, match="boom"):
        _raise_for(500, "boom")
    with pytest.raises(GraphError, match="status 500"):
        _raise_for(500, "")


def test_client_unreachable_raises_graph_error() -> None:
    client = GraphClient("http://127.0.0.1:1", timeout=0.5)
    with pytest.raises(GraphError):
        client.health()
