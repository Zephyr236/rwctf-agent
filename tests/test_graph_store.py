import threading
from pathlib import Path

import pytest

from arena.graph.export import to_yaml
from arena.graph.store import (
    BOOTSTRAP_CREATOR,
    BadRequestError,
    ConflictError,
    ForbiddenError,
    GraphStore,
    NotFoundError,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_store(clock: FakeClock | None = None, **kwargs: float) -> tuple[GraphStore, FakeClock]:
    clock = clock or FakeClock()
    store = GraphStore(
        ":memory:",
        clock=clock,
        intent_timeout=kwargs.get("intent_timeout", 10.0),
        reason_timeout=kwargs.get("reason_timeout", 10.0),
    )
    return store, clock


def create(store: GraphStore, pid: str = "ch1") -> None:
    store.create_project(pid, "Challenge", "origin text", "goal text")


def test_create_project_initial_state() -> None:
    store, _ = make_store()
    detail = store.create_project("ch1", "Title", "O", "G")
    store.add_hint("ch1", "h1", "platform")
    detail = store.get_project("ch1")
    assert detail.project.id == "ch1"
    assert detail.project.status == "active"
    assert [fact.id for fact in detail.facts] == ["origin", "goal"]
    intents = {intent.id: intent for intent in detail.intents}
    assert intents["i001"].from_facts == ("origin",)
    assert intents["i001"].description == "bootstrap"
    assert intents["i001"].creator == BOOTSTRAP_CREATOR
    assert intents["i001"].status == "unclaimed"
    assert detail.hints[0].id == "h001"
    with pytest.raises(ConflictError):
        store.create_project("ch1", "Title", "O", "G")
    with pytest.raises(BadRequestError):
        store.create_project("ch2", "", "O", "G")
    with pytest.raises(BadRequestError):
        store.add_hint("ch1", "", "x")


def test_intent_validation_and_bootstrap_uniqueness() -> None:
    store, _ = make_store()
    create(store)
    with pytest.raises(NotFoundError):
        store.create_intent("missing", ["origin"], "d", "c")
    with pytest.raises(BadRequestError):
        store.create_intent("ch1", ["goal"], "d", "c")
    with pytest.raises(BadRequestError):
        store.create_intent("ch1", [], "d", "c")
    with pytest.raises(NotFoundError):
        store.create_intent("ch1", ["f999"], "d", "c")
    with pytest.raises(BadRequestError):
        store.create_intent("ch1", ["origin"], "d", "c", worker="other")
    with pytest.raises(BadRequestError):
        store.create_intent("ch1", ["origin"], " ", "c")
    with pytest.raises(ConflictError):
        store.create_intent("ch1", ["origin"], "bootstrap", BOOTSTRAP_CREATOR)


def test_claim_heartbeat_release_and_timeout() -> None:
    store, clock = make_store()
    create(store)
    intent = store.heartbeat_intent("ch1", "i001", "w1")
    assert intent.status == "working"
    assert intent.worker == "w1"
    with pytest.raises(ConflictError):
        store.heartbeat_intent("ch1", "i001", "w2")
    with pytest.raises(ConflictError):
        store.release_intent("ch1", "i001", "w2")
    assert store.heartbeat_intent("ch1", "i001", "w1").worker == "w1"
    clock.advance(11)
    claimed = store.heartbeat_intent("ch1", "i001", "w2")
    assert claimed.worker == "w2"
    released = store.release_intent("ch1", "i001", "w2")
    assert released.status == "unclaimed"
    assert store.release_intent("ch1", "i001", "w2").status == "unclaimed"
    with pytest.raises(NotFoundError):
        store.heartbeat_intent("ch1", "i999", "w1")
    with pytest.raises(BadRequestError):
        store.heartbeat_intent("ch1", "i001", "")


def test_conclude_atomic_and_concluded_immutable() -> None:
    store, _ = make_store()
    create(store)
    store.heartbeat_intent("ch1", "i001", "w1")
    with pytest.raises(ConflictError):
        store.conclude_intent("ch1", "i001", "w2", "fact")
    fact, intent = store.conclude_intent("ch1", "i001", "w1", "found something")
    assert fact.id == "f001"
    assert intent.to == "f001"
    assert intent.status == "concluded"
    assert intent.worker == "w1"
    with pytest.raises(ConflictError):
        store.conclude_intent("ch1", "i001", "w1", "again")
    with pytest.raises(ConflictError):
        store.heartbeat_intent("ch1", "i001", "w1")
    with pytest.raises(ConflictError):
        store.release_intent("ch1", "i001", "w1")


def test_unclaimed_intent_can_be_concluded_directly() -> None:
    store, _ = make_store()
    create(store)
    intent = store.create_intent("ch1", ["origin"], "explore", "creator")
    assert intent.worker is None
    fact, concluded = store.conclude_intent("ch1", intent.id, "worker-x", "result")
    assert fact.id == "f001"
    assert concluded.worker == "worker-x"


def test_multi_source_intent_hyperedge() -> None:
    store, _ = make_store()
    create(store)
    store.conclude_intent("ch1", "i001", "w1", "fact one")
    intent = store.create_intent("ch1", ["origin", "f001"], "combine facts", "w1")
    assert intent.from_facts == ("origin", "f001")
    fact, concluded = store.conclude_intent("ch1", intent.id, "w1", "combined fact")
    assert concluded.from_facts == ("origin", "f001")
    data = store.export_dict("ch1")
    entry = next(item for item in data["intents"] if item["id"] == intent.id)
    assert entry["from"] == ["origin", "f001"] and entry["to"] == fact.id
    completed = store.complete_project("ch1", ["origin", "f001", "f002"], "all facts support goal", "w1")
    assert completed["intent"]["from"] == ["origin", "f001", "f002"]


def test_facts_are_append_only_and_preserved() -> None:
    store, _ = make_store()
    create(store)
    _, first = store.conclude_intent("ch1", "i001", "w1", "first fact")
    assert first.to == "f001"
    second_intent = store.create_intent("ch1", ["f001"], "second", "w1")
    second_fact, _ = store.conclude_intent("ch1", second_intent.id, "w1", "second fact")
    assert second_fact.id == "f002"
    detail = store.get_project("ch1")
    assert [(f.id, f.description) for f in detail.facts] == [
        ("origin", "origin text"),
        ("goal", "goal text"),
        ("f001", "first fact"),
        ("f002", "second fact"),
    ]


def test_reason_lease_lifecycle() -> None:
    store, clock = make_store()
    create(store)
    meta = store.claim_reason("ch1", "w1", "new_facts")
    assert meta.reason is not None and meta.reason.worker == "w1"
    assert meta.reason.trigger == "new_facts"
    assert store.claim_reason("ch1", "w1", "again").reason.worker == "w1"
    with pytest.raises(ConflictError):
        store.claim_reason("ch1", "w2", "trigger")
    with pytest.raises(ConflictError):
        store.heartbeat_reason("ch1", "w2")
    assert store.heartbeat_reason("ch1", "w1").reason.worker == "w1"
    with pytest.raises(ConflictError):
        store.release_reason("ch1", "w2")
    clock.advance(11)
    meta = store.claim_reason("ch1", "w2", "new_facts")
    assert meta.reason.worker == "w2"
    released = store.release_reason("ch1", "w2")
    assert released.reason is None
    assert store.release_reason("ch1", "w2").reason is None
    with pytest.raises(ConflictError):
        store.heartbeat_reason("ch1", "w2")


def test_complete_and_reopen() -> None:
    store, _ = make_store()
    create(store)
    _fact, _ = store.conclude_intent("ch1", "i001", "w1", "key finding")
    result = store.complete_project("ch1", ["f001"], "goal met", "w1")
    assert result["project"]["status"] == "completed"
    assert result["intent"]["to"] == "goal"
    with pytest.raises(ForbiddenError):
        store.heartbeat_intent("ch1", "i002", "w1")
    with pytest.raises(ForbiddenError):
        store.create_intent("ch1", ["f001"], "d", "c")
    assert store.add_hint("ch1", "note", "w1").content == "note"
    with pytest.raises(ForbiddenError):
        store.complete_project("ch1", ["f001"], "x", "w1")
    reopened = store.reopen_project("ch1", "flag rejected", "judge")
    assert reopened["project"]["status"] == "active"
    assert reopened["fact"]["description"] == "flag rejected"
    assert reopened["intent"]["description"] == "external_feedback"
    assert reopened["intent"]["from"] == ["f001"]
    with pytest.raises(BadRequestError):
        store.reopen_project("ch1", "again", "judge")
    detail = store.get_project("ch1")
    assert any(intent.description == "external_feedback" for intent in detail.intents)
    store.complete_project("ch1", ["f002"], "goal met again", "w1")


def test_complete_validation() -> None:
    store, _ = make_store()
    create(store)
    with pytest.raises(BadRequestError):
        store.complete_project("ch1", ["goal"], "x", "w")
    with pytest.raises(NotFoundError):
        store.complete_project("ch1", ["f999"], "x", "w")


def test_list_projects_and_hints() -> None:
    store, _ = make_store()
    create(store)
    store.heartbeat_intent("ch1", "i001", "w1")
    store.create_intent("ch1", ["origin"], "other", "w2")
    store.add_hint("ch1", "hint text", "dev")
    summary = store.list_projects()[0]
    assert summary["fact_count"] == 2
    assert summary["intent_count"] == 2
    assert summary["working_intent_count"] == 1
    assert summary["unclaimed_intent_count"] == 1
    assert summary["hint_count"] == 1
    with pytest.raises(NotFoundError):
        store.add_hint("missing", "x", "y")
    with pytest.raises(NotFoundError):
        store.get_project("missing")


def test_export_dict_and_yaml() -> None:
    store, _ = make_store()
    store.create_project("ch1", "Title", "Origin", "Goal")
    store.add_hint("ch1", "hint", "dev")
    detail = store.get_project("ch1")
    data = store.export_dict("ch1")
    assert data["project"]["origin"] == "Origin"
    assert data["project"]["goal"] == "Goal"
    assert data["hints"][0]["content"] == "hint"
    assert data["facts"][0] == {"id": "origin", "description": "Origin"}
    yaml_text = to_yaml(data)
    assert 'title: "Title"' in yaml_text
    assert 'origin: "Origin"' in yaml_text
    assert '- id: "origin"' in yaml_text
    assert detail.project.id == "ch1"
    nested = to_yaml({"a": [], "b": {}, "c": [{"x": 1, "y": {"z": [1, 2]}}], "d": [[], {}]})
    assert "a: []" in nested and "b: {}" in nested
    assert to_yaml([{"to": ["f001"], "empty": []}]).startswith("- to:\n")
    assert "中文" in to_yaml({"x": "中文"})


def test_settings() -> None:
    store, _ = make_store(intent_timeout=5.0, reason_timeout=7.0)
    assert store.settings() == {"intent_timeout": 5.0, "reason_timeout": 7.0}
    store.close()


def test_store_creates_parent_directory(tmp_path_factory: pytest.TempPathFactory) -> None:
    path = tmp_path_factory.mktemp("nested") / "a" / "b" / "graph.db"
    store = GraphStore(path)
    store.create_project("ch1", "T", "O", "G")
    assert store.get_project("ch1").project.id == "ch1"
    store.close()


def test_persistence_across_restart(tmp_path_factory: pytest.TempPathFactory) -> None:
    path = tmp_path_factory.mktemp("db") / "graph.db"
    store = GraphStore(path, intent_timeout=10, reason_timeout=10)
    store.create_project("ch1", "T", "O", "G")
    store.heartbeat_intent("ch1", "i001", "w1")
    store.conclude_intent("ch1", "i001", "w1", "fact")
    store.close()
    reopened = GraphStore(path, intent_timeout=10, reason_timeout=10)
    detail = reopened.get_project("ch1")
    assert [f.id for f in detail.facts] == ["origin", "goal", "f001"]
    assert detail.intents[0].to == "f001"
    reopened.close()


def test_concurrent_claims_only_one_wins() -> None:
    store, _ = make_store()
    create(store)
    barrier = threading.Barrier(8)
    results: list[str] = []
    lock = threading.Lock()

    def worker(name: str) -> None:
        barrier.wait()
        try:
            store.heartbeat_intent("ch1", "i001", name)
            outcome = "claimed"
        except ConflictError:
            outcome = "conflict"
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("claimed") == 1
    assert results.count("conflict") == 7


def test_create_project_bootstrap_disabled(tmp_path: Path) -> None:
    store = GraphStore(tmp_path / "g.db")
    try:
        detail = store.create_project("p1", "P1", "origin", "goal", bootstrap_enabled=False)
        assert detail.project.bootstrap_enabled is False
        assert detail.intents == ()
        # 禁用 bootstrap 时后续仍可手动创建普通 intent
        intent = store.create_intent("p1", ["origin"], "manual", "w1", worker="w1")
        assert intent.status == "working"
    finally:
        store.close()


def test_graph_store_secures_file_db_permissions(tmp_path: Path) -> None:
    path = tmp_path / "g.db"
    path.write_bytes(b"")
    path.chmod(0o644)
    store = GraphStore(path)
    try:
        assert (path.stat().st_mode & 0o777) == 0o600
    finally:
        store.close()
