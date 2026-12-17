"""Cairn 风格确定性 Dispatcher 调度器测试：bootstrap/reason/explore 全路径、checkpoint、并发与健康窗口。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from arena.dispatcher.models import DispatchSettings, RuntimeConfig, TasksConfig, WorkerConfig
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.scheduler.loop import DispatcherLoop
from arena.dispatcher.tasks.common import (
    UNCONFIRMED_COMPLETE_HINT,
)
from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import GraphStore

DEFAULT_RUNTIME = RuntimeConfig(interval_s=0.05, max_workers=4, max_project_workers=4, worker_healthcheck="disabled")
DEFAULT_TASKS = TasksConfig(
    bootstrap_timeout_s=3.0,
    bootstrap_conclude_timeout_s=3.0,
    reason_timeout_s=3.0,
    reason_max_intents=2,
    explore_timeout_s=3.0,
    explore_conclude_timeout_s=3.0,
)


@pytest.fixture()
def service():
    store = GraphStore(":memory:", intent_timeout=30, reason_timeout=30)
    server = GraphServer(store)
    client = GraphClient(server.start())
    yield client, store
    server.stop()
    store.close()


def make_loop(
    tmp_path: Path,
    client: GraphClient,
    *,
    worker_env: dict[str, str] | None = None,
    confirm_complete=True,
    runtime: RuntimeConfig | None = None,
    tasks: TasksConfig | None = None,
    workers: tuple[WorkerConfig, ...] | None = None,
    env_controller=None,
    online_codes=(),
):
    worker = WorkerConfig(name="mock", type="mock", max_running=4, env=worker_env or {})
    settings = DispatchSettings(
        runtime=runtime or DEFAULT_RUNTIME,
        tasks=tasks or DEFAULT_TASKS,
        workers=workers or (worker,),
    )
    events: list[tuple[str, dict]] = []
    confirm = confirm_complete if callable(confirm_complete) else (lambda _code: bool(confirm_complete))
    loop = DispatcherLoop(
        settings=settings,
        client=client,
        backend=ProjectWorkspace(tmp_path / "ws"),
        confirm_complete=confirm,
        env_controller=env_controller,
        online_codes=online_codes,
        on_event=lambda name, payload: events.append((name, payload)),
        log=lambda _m: None,
    )
    return loop, events


def step(loop: DispatcherLoop) -> list[dict]:
    loop._reap_futures()
    summaries = loop.client.list_projects()
    loop._initialize_reason_checkpoints(summaries)
    loop._refresh_runtime_projects(summaries)
    loop._cancel_inactive_tasks(summaries)
    loop._reconcile_envs(summaries)
    loop._dispatch_available(summaries)
    return summaries


def settle(loop: DispatcherLoop, timeout: float = 15.0) -> None:
    end = time.time() + timeout
    while loop.futures:
        loop._reap_futures()
        if time.time() > end:
            raise AssertionError("dispatcher futures did not settle")
        time.sleep(0.02)


def seed_fact(client: GraphClient, code: str = "c1", description: str = "seed fact") -> str:
    client.create_project(code, "C1", "origin text", "goal text", bootstrap_enabled=False)
    intent = client.create_intent(code, ["origin"], "seed", "tester")
    client.heartbeat_intent(code, intent["id"], "tester")
    result = client.conclude_intent(code, intent["id"], "tester", description)
    return str(result["fact"]["id"])


# ------------------------------------------------------------------ bootstrap


def test_bootstrap_dispatch_completes_project(tmp_path: Path, service) -> None:
    client, _store = service
    client.create_project("c1", "C1", "origin text", "goal text")
    loop, events = make_loop(tmp_path, client)
    try:
        step(loop)
        assert len(loop.futures) == 1
        assert any(name == "task_dispatched" and payload["task"] == "bootstrap" for name, payload in events)
        settle(loop)
        detail = client.get_project("c1")
        assert detail["project"]["status"] == "completed"
        assert [fact["id"] for fact in detail["facts"]] == ["origin", "goal", "f001"]
        assert detail["intents"][0]["to"] == "f001"
        assert any(name == "task_finished" and payload["outcome"] == "success" for name, payload in events)
    finally:
        loop.close()


def test_bootstrap_unconfirmed_platform_keeps_fact_and_writes_hint(tmp_path: Path, service) -> None:
    client, _store = service
    client.create_project("c1", "C1", "origin text", "goal text")
    loop, _events = make_loop(tmp_path, client, confirm_complete=False)
    try:
        step(loop)
        settle(loop)
        detail = client.get_project("c1")
        assert detail["project"]["status"] == "active"
        assert len(detail["facts"]) == 3
        assert detail["hints"][-1]["content"] == UNCONFIRMED_COMPLETE_HINT
        assert detail["intents"][0]["to"] == "f001"
    finally:
        loop.close()


def test_bootstrap_timeout_and_parse_failure_use_conclude_fallback(tmp_path: Path, service, monkeypatch) -> None:
    client, _store = service
    import arena.dispatcher.tasks.bootstrap as bootstrap_module
    from arena.dispatcher.workers.adapters.mock import MockDriver

    recorded: list[tuple[str, str | None, list[str]]] = []

    class RecordingDriver(MockDriver):
        def build_execute(self, worker, prompt, session):
            result = super().build_execute(worker, prompt, session)
            recorded.append(("execute", session, list(result.argv)))
            return result

        def build_conclude(self, worker, prompt, session):
            argv = super().build_conclude(worker, prompt, session)
            recorded.append(("conclude", session, list(argv)))
            return argv

    monkeypatch.setattr(bootstrap_module, "get_driver", lambda _worker_type: RecordingDriver())
    client.create_project("c1", "C1", "origin text", "goal text")
    tasks = TasksConfig(
        bootstrap_timeout_s=0.25,
        bootstrap_conclude_timeout_s=3.0,
        reason_timeout_s=3.0,
        reason_max_intents=2,
        explore_timeout_s=3.0,
        explore_conclude_timeout_s=3.0,
    )
    loop, events = make_loop(tmp_path, client, worker_env={"MOCK_BOOTSTRAP_DELAY": "5"}, tasks=tasks)
    try:
        step(loop)
        settle(loop)
        detail = client.get_project("c1")
        assert detail["project"]["status"] == "active"
        assert detail["facts"][-1]["description"] == "mock bootstrap fact"
        assert detail["intents"][0]["to"] is not None
        assert any(
            name == "task_finished" and payload["task"] == "bootstrap" and payload["outcome"] == "success"
            for name, payload in events
        )
        # 超时后必须用同一 session 加 --resume 发送 conclude 提示词。
        execute = next(item for item in recorded if item[0] == "execute")
        conclude = next(item for item in recorded if item[0] == "conclude")
        assert execute[1] and conclude[1] == execute[1]
        assert "--session-id" in execute[2] and execute[2][execute[2].index("--session-id") + 1] == execute[1]
        assert "--session-id" in conclude[2] and conclude[2][conclude[2].index("--session-id") + 1] == execute[1]
        assert "--resume" in conclude[2] and "--resume" not in execute[2]

        client.create_project("c2", "C2", "origin text", "goal text")
        loop2, _e2 = make_loop(tmp_path, client, worker_env={"MOCK_BOOTSTRAP_OUTPUT": "not json"})
        step(loop2)
        settle(loop2)
        assert client.get_project("c2")["facts"][-1]["description"] == "mock bootstrap fact"
    finally:
        loop.close()
        if "loop2" in locals():
            loop2.close()


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"MOCK_BOOTSTRAP_OUTPUT": '{"accepted": false, "reason": "no"}'}, "rejected"),
        ({"MOCK_BOOTSTRAP_OUTPUT": "EXIT:2"}, "failed"),
        (
            {
                "MOCK_BOOTSTRAP_DELAY": "5",
                "MOCK_BOOTSTRAP_CONCLUDE_OUTPUT": "EXIT:1",
            },
            "failed",
        ),
        (
            {
                "MOCK_BOOTSTRAP_OUTPUT": "bad",
                "MOCK_BOOTSTRAP_CONCLUDE_OUTPUT": '{"accepted": true, "data": {"fact": {}}}',
            },
            "failed",
        ),
        (
            {
                "MOCK_BOOTSTRAP_OUTPUT": "bad output",
                "MOCK_BOOTSTRAP_CONCLUDE_OUTPUT": '{"accepted": false}',
            },
            "rejected",
        ),
    ],
)
def test_bootstrap_failure_paths_release_intent(tmp_path: Path, service, env: dict, expected: str) -> None:
    client, _store = service
    client.create_project("c1", "C1", "origin text", "goal text")
    tasks = TasksConfig(
        bootstrap_timeout_s=0.25,
        bootstrap_conclude_timeout_s=2.0,
        reason_timeout_s=2.0,
        reason_max_intents=2,
        explore_timeout_s=2.0,
        explore_conclude_timeout_s=2.0,
    )
    loop, events = make_loop(tmp_path, client, worker_env=env, tasks=tasks)
    try:
        step(loop)
        settle(loop)
        outcomes = [payload["outcome"] for name, payload in events if name == "task_finished"]
        assert expected in outcomes
        detail = client.get_project("c1")
        assert detail["project"]["status"] == "active"
        bootstrap = detail["intents"][0]
        assert bootstrap["worker"] is None and bootstrap["to"] is None
    finally:
        loop.close()


# -------------------------------------------------------------------- explore


def _make_project_with_intent(client: GraphClient, code: str = "c1") -> str:
    client.create_project(code, "C1", "origin text", "goal text", bootstrap_enabled=False)
    intent = client.create_intent(code, ["origin"], "probe target", "tester")
    return str(intent["id"])


def test_explore_dispatch_success_and_reason_order(tmp_path: Path, service) -> None:
    client, _store = service
    intent_id = _make_project_with_intent(client)
    loop, events = make_loop(tmp_path, client)
    try:
        step(loop)
        assert len(loop.futures) == 1
        settle(loop)
        detail = client.get_project("c1")
        assert detail["intents"][0]["to"] == "f001"
        assert detail["facts"][-1]["description"] == "mock explore fact"
        assert any(payload["task"] == "explore" and payload["intent"] == intent_id for _n, payload in events)
    finally:
        loop.close()


def test_explore_timeout_and_parse_failure_use_conclude_fallback(tmp_path: Path, service) -> None:
    client, _store = service
    _make_project_with_intent(client, "c1")
    tasks = TasksConfig(
        bootstrap_timeout_s=2.0,
        bootstrap_conclude_timeout_s=2.0,
        reason_timeout_s=2.0,
        reason_max_intents=2,
        explore_timeout_s=0.25,
        explore_conclude_timeout_s=2.0,
    )
    loop, _events = make_loop(tmp_path, client, worker_env={"MOCK_EXPLORE_EXECUTE_DELAY": "5"}, tasks=tasks)
    try:
        step(loop)
        settle(loop)
        assert client.get_project("c1")["facts"][-1]["description"] == "mock explore conclude fact"

        _make_project_with_intent(client, "c2")
        loop2, _e2 = make_loop(tmp_path, client, worker_env={"MOCK_EXPLORE_EXECUTE_OUTPUT": "bad json"})
        step(loop2)
        settle(loop2)
        assert client.get_project("c2")["facts"][-1]["description"] == "mock explore conclude fact"
    finally:
        loop.close()
        if "loop2" in locals():
            loop2.close()


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"MOCK_EXPLORE_EXECUTE_OUTPUT": '{"accepted": false}'}, "rejected"),
        ({"MOCK_EXPLORE_EXECUTE_OUTPUT": "EXIT:3"}, "failed"),
        (
            {"MOCK_EXPLORE_EXECUTE_DELAY": "5", "MOCK_EXPLORE_CONCLUDE_OUTPUT": "EXIT:1"},
            "failed",
        ),
        (
            {
                "MOCK_EXPLORE_EXECUTE_OUTPUT": "bad",
                "MOCK_EXPLORE_CONCLUDE_OUTPUT": '{"accepted": true, "data": {"description": ""}}',
            },
            "failed",
        ),
        (
            {
                "MOCK_EXPLORE_EXECUTE_OUTPUT": "bad",
                "MOCK_EXPLORE_CONCLUDE_OUTPUT": '{"accepted": false}',
            },
            "rejected",
        ),
    ],
)
def test_explore_failure_paths_release_intent(tmp_path: Path, service, env: dict, expected: str) -> None:
    client, _store = service
    _make_project_with_intent(client)
    tasks = TasksConfig(
        bootstrap_timeout_s=2.0,
        bootstrap_conclude_timeout_s=2.0,
        reason_timeout_s=2.0,
        reason_max_intents=2,
        explore_timeout_s=0.25,
        explore_conclude_timeout_s=2.0,
    )
    loop, events = make_loop(tmp_path, client, worker_env=env, tasks=tasks)
    try:
        step(loop)
        settle(loop)
        outcomes = [payload["outcome"] for name, payload in events if name == "task_finished"]
        assert expected in outcomes
        intent = client.get_project("c1")["intents"][0]
        assert intent["worker"] is None and intent["to"] is None
    finally:
        loop.close()
