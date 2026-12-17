"""Cairn 风格确定性 Dispatcher 调度器测试：bootstrap/reason/explore 全路径、checkpoint、并发与健康窗口。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from arena.dispatcher.models import DispatchSettings, ReasonCheckpoint, RuntimeConfig, TasksConfig, WorkerConfig
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.scheduler.loop import DispatcherLoop
from arena.dispatcher.scheduler.worker_select import choose_worker
from arena.dispatcher.tasks.common import (
    UNCONFIRMED_COMPLETE_HINT,
    best_effort_release,
    cancel_reason,
    did_timeout,
    platform_confirmed,
    preview,
    project_allows_conclude_fallback,
    project_status,
    task_healthcheck_enabled,
    write_conclude_result,
    write_conclude_result_with_fact_id,
)
from arena.dispatcher.tasks.reason import _apply_reason_complete, _apply_reason_intents
from arena.dispatcher.workers.adapters.mock import MockDriver
from arena.dispatcher.workers.health import HealthResult, gateway_health_url, http_ping_health
from arena.dispatcher.workers.registry import DRIVERS, get_driver
from arena.graph.client import ApiResult, GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import GraphError, GraphStore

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
    clock=None,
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
        **({"clock": clock} if clock is not None else {}),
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


# --------------------------------------------------------------------- reason


def test_reason_dispatch_intents_noop_complete_and_checkpoint(tmp_path: Path, service) -> None:
    client, _store = service
    fact_id = seed_fact(client)
    intents_payload = json.dumps(
        {
            "accepted": True,
            "data": {
                "intents": [
                    {"from": [fact_id], "description": "next one"},
                    {"from": [fact_id], "description": "next two"},
                ]
            },
        }
    )
    runtime_one = RuntimeConfig(
        interval_s=0.05,
        max_workers=2,
        max_running_projects=0,
        max_project_workers=1,
        worker_healthcheck="disabled",
    )
    loop, events = make_loop(tmp_path, client, worker_env={"MOCK_REASON_OUTPUT": intents_payload}, runtime=runtime_one)
    try:
        step(loop)
        assert len(loop.futures) == 1
        settle(loop)
        detail = client.get_project("c1")
        open_intents = [item for item in detail["intents"] if item["to"] is None]
        assert [item["description"] for item in open_intents] == ["next one", "next two"]
        assert detail["project"]["reason"] is None
        assert loop.reason_checkpoints["c1"].open_intent_count == 0
        # 新的 open intents 会优先以 explore 派发；仅认领最新一条（按 created_at/id），另一条保持未认领。
        step(loop)
        explore_events = [
            payload for name, payload in events if name == "task_dispatched" and payload.get("task") == "explore"
        ]
        assert len(explore_events) == 1
        after_dispatch = client.get_project("c1")
        open_after = [item for item in after_dispatch["intents"] if item["to"] is None]
        newest = max(open_after, key=lambda item: (str(item.get("created_at") or ""), str(item.get("id"))))
        assert newest["description"] == "next two"
        assert explore_events[0]["intent"] == newest["id"]
        assert newest.get("worker") is not None
        assert sum(1 for item in open_after if item.get("worker") is None) == 1
        settle(loop)

        # 有 open intent 时 reason 可返回 noop（max_project_workers=1 确保只派发 reason，不并发 explore）。
        client.create_project("c2", "C2", "origin text", "goal text", bootstrap_enabled=False)
        seed_intent = client.create_intent("c2", ["origin"], "waiting", "tester")
        runtime_one = RuntimeConfig(
            interval_s=0.05,
            max_workers=1,
            max_running_projects=1,
            max_project_workers=1,
            worker_healthcheck="disabled",
        )
        loop_noop, events_noop = make_loop(tmp_path, client, runtime=runtime_one)
        try:
            loop_noop._initialize_reason_checkpoints(client.list_projects())
            client.add_hint("c2", "new situation", "tester")
            # 先把其他项目标记完成，避免干扰 c2 的 reason 派发。
            for other in ("c1",):
                if client.get_project(other)["project"]["status"] == "active":
                    client.complete_project(other, ["origin"], "done", "admin")
            step(loop_noop)
            assert any(
                payload["task"] == "reason" and payload["project"] == "c2"
                for name, payload in events_noop
                if name == "task_dispatched"
            )
            settle(loop_noop)
            detail_c2 = client.get_project("c2")
            assert [item["id"] for item in detail_c2["intents"]] == [seed_intent["id"]]
            assert len(detail_c2["facts"]) == 2
            assert detail_c2["project"]["status"] == "active"
            assert any(
                name == "task_finished"
                and payload["project"] == "c2"
                and payload["task"] == "reason"
                and payload["outcome"] == "success"
                for name, payload in events_noop
            )
        finally:
            loop_noop.close()
    finally:
        loop.close()


def test_reason_complete_platform_confirmed_and_unconfirmed(tmp_path: Path, service) -> None:
    client, _store = service
    fact_id = seed_fact(client)
    complete_payload = json.dumps(
        {"accepted": True, "data": {"complete": {"from": [fact_id], "description": "all done"}}}
    )
    loop, _events = make_loop(
        tmp_path, client, confirm_complete=True, worker_env={"MOCK_REASON_OUTPUT": complete_payload}
    )
    try:
        step(loop)
        settle(loop)
        assert client.get_project("c1")["project"]["status"] == "completed"
    finally:
        loop.close()

    fact2 = seed_fact(client, "c2")
    payload2 = json.dumps({"accepted": True, "data": {"complete": {"from": [fact2], "description": "done"}}})
    loop2, events2 = make_loop(tmp_path, client, confirm_complete=False, worker_env={"MOCK_REASON_OUTPUT": payload2})
    try:
        step(loop2)
        settle(loop2)
        detail = client.get_project("c2")
        assert detail["project"]["status"] == "active"
        assert detail["hints"][-1]["content"] == UNCONFIRMED_COMPLETE_HINT
        assert any(payload["outcome"] == "rejected" for name, payload in events2 if name == "task_finished")
        assert ("c2", "reason", "mock") in loop2.worker_rejected_until
    finally:
        loop2.close()


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"MOCK_REASON_OUTPUT": "bad json"}, "failed"),
        ({"MOCK_REASON_OUTPUT": '{"accepted": false}'}, "rejected"),
        ({"MOCK_REASON_OUTPUT": "EXIT:4"}, "failed"),
        ({"MOCK_REASON_DELAY": "5"}, "failed"),
    ],
)
def test_reason_failure_paths_release_lease(tmp_path: Path, service, env: dict, expected: str) -> None:
    client, _store = service
    seed_fact(client)
    tasks = TasksConfig(
        bootstrap_timeout_s=2.0,
        bootstrap_conclude_timeout_s=2.0,
        reason_timeout_s=0.25,
        reason_max_intents=2,
        explore_timeout_s=2.0,
        explore_conclude_timeout_s=2.0,
    )
    loop, events = make_loop(tmp_path, client, worker_env=env, confirm_complete=True, tasks=tasks)
    try:
        step(loop)
        settle(loop)
        outcomes = [payload["outcome"] for name, payload in events if name == "task_finished"]
        assert expected in outcomes
        detail = client.get_project("c1")
        assert detail["project"]["reason"] is None
        assert detail["project"]["status"] == "active"
    finally:
        loop.close()


def test_apply_reason_result_error_status_handling() -> None:
    class FakeClient:
        def __init__(self, complete_results: list[ApiResult], intent_results: list[ApiResult]) -> None:
            self.complete_results = list(complete_results)
            self.intent_results = list(intent_results)
            self.hints: list[tuple] = []

        def complete_project_api(self, *_args):
            return self.complete_results.pop(0)

        def create_intent_api(self, *_args):
            return self.intent_results.pop(0)

        def add_hint_api(self, *args):
            self.hints.append(args)
            return ApiResult(200)

    ok_client = FakeClient([ApiResult(200)], [])
    assert (
        _apply_reason_complete(
            ok_client,
            "p",
            "w",
            {"from": ["f1"], "description": "d"},
            execute_ms=1,
            total_ms=2,
            confirm_complete=lambda c: True,
        )
        == "success"
    )
    forbidden = FakeClient([ApiResult(403)], [])
    assert (
        _apply_reason_complete(
            forbidden,
            "p",
            "w",
            {"from": ["f1"], "description": "d"},
            execute_ms=1,
            total_ms=2,
            confirm_complete=lambda c: True,
        )
        == "success"
    )
    failed = FakeClient([ApiResult(500)], [])
    assert (
        _apply_reason_complete(
            failed,
            "p",
            "w",
            {"from": ["f1"], "description": "d"},
            execute_ms=1,
            total_ms=2,
            confirm_complete=lambda c: True,
        )
        == "failed"
    )
    unconfirmed = FakeClient([ApiResult(200)], [])
    assert (
        _apply_reason_complete(
            unconfirmed,
            "p",
            "w",
            {"from": ["f1"], "description": "d"},
            execute_ms=1,
            total_ms=2,
            confirm_complete=lambda c: False,
        )
        == "rejected"
    )
    assert unconfirmed.hints == [("p", UNCONFIRMED_COMPLETE_HINT, "dispatcher.judge")]

    one = {"from": ["f1"], "description": "x"}
    assert (
        _apply_reason_intents(FakeClient([], [ApiResult(200)]), "p", "w", [one], execute_ms=1, total_ms=2) == "success"
    )
    assert (
        _apply_reason_intents(FakeClient([], [ApiResult(403)]), "p", "w", [one], execute_ms=1, total_ms=2) == "success"
    )
    assert (
        _apply_reason_intents(FakeClient([], [ApiResult(409)]), "p", "w", [one], execute_ms=1, total_ms=2) == "failed"
    )
    assert (
        _apply_reason_intents(FakeClient([], [ApiResult(500)]), "p", "w", [one], execute_ms=1, total_ms=2) == "failed"
    )
    mixed = FakeClient([], [ApiResult(409), ApiResult(200)])
    assert _apply_reason_intents(mixed, "p", "w", [one, one], execute_ms=1, total_ms=2) == "success"


# ------------------------------------------------------------- scheduler core


def test_reason_trigger_and_project_state_helpers(tmp_path: Path, service) -> None:
    client, _store = service
    loop, _events = make_loop(tmp_path, client)
    try:
        project = {
            "project": {"id": "p", "status": "active", "bootstrap_enabled": True, "reason": None},
            "facts": [{"id": "origin", "description": "o"}, {"id": "goal", "description": "g"}],
            "intents": [],
            "hints": [],
        }
        assert loop._is_initial_project(project) is True
        assert loop._project_requires_bootstrap(project) is True
        assert loop._reason_trigger(project) == "initial"
        loop.reason_checkpoints["p"] = ReasonCheckpoint(fact_count=2, hint_count=0, open_intent_count=1)
        assert loop._reason_trigger(project) == "open_intents:1->0"
        project["facts"].append({"id": "f001", "description": "f"})
        assert loop._reason_trigger(project) == "facts:2->3,open_intents:1->0"
        project["hints"].append({"id": "h001", "content": "h"})
        assert "hints:0->1" in (loop._reason_trigger(project) or "")
        project["intents"].append({"id": "i001", "to": None, "worker": None})
        loop.reason_checkpoints["p"] = ReasonCheckpoint(fact_count=3, hint_count=1, open_intent_count=1)
        assert loop._reason_trigger(project) is None
        project["facts"].append({"id": "f002", "description": "f2"})
        assert loop._reason_trigger(project) == "facts:3->4"

        bootstrap_intent = {
            "id": "i000",
            "description": "bootstrap",
            "creator": "dispatcher.bootstrap",
            "from": ["origin"],
            "to": None,
            "worker": None,
            "created_at": "2026-01-01T00:00:00Z",
        }
        assert loop._is_bootstrap_intent(bootstrap_intent) is True
        assert loop._is_bootstrap_intent({"description": "x"}) is False
        with_reason = dict(project)
        with_reason["facts"] = project["facts"][:2]
        with_reason["intents"] = [bootstrap_intent]
        assert loop._is_initial_project(with_reason) is True
        assert loop._get_bootstrap_intent(with_reason)["id"] == "i000"
        assert loop._get_bootstrap_intent(project) is None
        with_reason["project"] = dict(with_reason["project"], bootstrap_enabled=False)
        assert loop._project_requires_bootstrap(with_reason) is False
        running = dict(
            with_reason,
            intents=[
                bootstrap_intent,
                {"id": "i001", "to": None, "worker": "x", "description": "d", "from": ["origin"]},
            ],
        )
        assert loop._unclaimed_intents("p", running) == []
    finally:
        loop.close()


def test_create_bootstrap_intent_and_api_status_paths(tmp_path: Path, service) -> None:
    client, _store = service
    client.create_project("c1", "C1", "o", "g", bootstrap_enabled=False)
    loop, _events = make_loop(tmp_path, client)
    try:
        intent = loop._create_bootstrap_intent("c1")
        assert intent is not None and intent["description"] == "bootstrap"
        assert loop._create_bootstrap_intent("c1") is None  # duplicate -> 409
        assert loop._create_bootstrap_intent("missing") is None  # 404
        closed = GraphClient(client.base_url, timeout=5)
        closed.base_url = "http://127.0.0.1:9"
        result = closed.heartbeat_api("c1", "i001", "w")
        assert result.status_code == 0 and not result.ok
    finally:
        loop.close()


def test_worker_selection_health_and_rejection_windows(tmp_path: Path, service) -> None:
    client, _store = service
    w1 = WorkerConfig(name="w1", type="mock", max_running=1, priority=0)
    w2 = WorkerConfig(name="w2", type="mock", max_running=1, priority=1)
    ordered = choose_worker([w2, w1], {"w1": 3, "w2": 0})
    assert [worker.name for worker in ordered] == ["w1", "w2"]
    single = choose_worker([w1], {})[0]
    assert single.name == "w1"

    loop, _events = make_loop(tmp_path, client, workers=(w1, w2))
    try:
        worker, _blocked = loop._select_worker("p", "bootstrap")
        assert worker is not None and worker.name == "w1"
        loop.worker_unhealthy_until["w1"] = time.time() + 100
        worker, _ = loop._select_worker("p", "bootstrap")
        assert worker is not None and worker.name == "w2"
        loop.worker_rejected_until[("p", "bootstrap", "w2")] = time.time() + 100
        worker, blocked = loop._select_worker("p", "bootstrap")
        assert worker is None and blocked["blocked_unhealthy"] == ["w1"] and blocked["blocked_rejected"] == ["w2"]
        assert loop._worker_counts() == {}
    finally:
        loop.close()


def test_startup_healthcheck_configs_and_unhealthy_worker(tmp_path: Path, service, monkeypatch) -> None:
    client, _store = service
    loop, _ = make_loop(tmp_path, client)
    try:
        loop.run_startup_healthchecks()
        assert loop._startup_healthchecks_checked is True
        loop._startup_healthchecks_checked = False
        loop.run_startup_healthchecks()  # idempotent second call
    finally:
        loop.close()

    runtime = RuntimeConfig(
        interval_s=0.05,
        max_workers=1,
        max_project_workers=1,
        healthcheck_timeout_s=0.05,
        worker_healthcheck="startup_and_task",
    )
    bad_worker = WorkerConfig(name="bad", type="agent_cli", max_running=1, env={"ARENA_GATEWAY_URL": ""})
    loop2, _ = make_loop(tmp_path, client, workers=(bad_worker,), runtime=runtime)
    try:
        with pytest.raises(RuntimeError):
            loop2.run_startup_healthchecks()
    finally:
        loop2.close()

    runtime3 = RuntimeConfig(
        interval_s=0.05,
        max_workers=1,
        max_project_workers=1,
        healthcheck_timeout_s=0.1,
        worker_healthcheck="startup_and_task",
    )

    class UnhealthyDriver:
        type_name = "unhealthy"

        def check_health(self, worker, *, timeout):
            return HealthResult(ok=False, status=503, detail="down")

    monkeypatch.setitem(DRIVERS, "unhealthy", UnhealthyDriver())
    client.create_project("c1", "C1", "o", "g")
    uworker = WorkerConfig(name="u", type="unhealthy", max_running=1)
    loop3, events = make_loop(tmp_path, client, workers=(uworker,), runtime=runtime3)
    try:
        step(loop3)
        settle(loop3)
        assert any(payload["outcome"] == "unhealthy" for name, payload in events if name == "task_finished")
        assert loop3.worker_unhealthy_until["u"] > time.time()
        assert client.get_project("c1")["intents"][0]["worker"] is None
    finally:
        loop3.close()


def test_server_settings_validation(tmp_path: Path, service) -> None:
    client, _store = service
    loop, _ = make_loop(tmp_path, client)
    try:
        loop._validate_server_settings()  # timeout 30 > interval
        loop.settings = DispatchSettings(
            runtime=RuntimeConfig(interval_s=20.0, max_workers=1, max_project_workers=1, worker_healthcheck="disabled"),
            tasks=DEFAULT_TASKS,
            workers=(WorkerConfig(name="m", type="mock"),),
        )
        loop._validate_server_settings()  # 30 < 2*20 -> warning only
        loop.settings = DispatchSettings(
            runtime=RuntimeConfig(interval_s=31.0, max_workers=1, max_project_workers=1, worker_healthcheck="disabled"),
            tasks=DEFAULT_TASKS,
            workers=(WorkerConfig(name="m", type="mock"),),
        )
        with pytest.raises(RuntimeError):
            loop._validate_server_settings()
    finally:
        loop.close()


def test_dispatch_limits_max_workers_projects_and_project_workers(tmp_path: Path, service) -> None:
    client, _store = service
    slow_env = {"MOCK_BOOTSTRAP_DELAY": "5"}

    # 1) max_workers=1 limits total concurrently dispatched tasks across two ready projects.
    client.create_project("wa", "WA", "o", "g")
    client.create_project("wb", "WB", "o", "g")
    runtime_w = RuntimeConfig(
        interval_s=0.05,
        max_workers=1,
        max_running_projects=5,
        max_project_workers=5,
        worker_healthcheck="disabled",
    )
    loop_w, _ = make_loop(tmp_path, client, worker_env=slow_env, runtime=runtime_w)
    try:
        step(loop_w)
        assert len(loop_w.futures) == 1
        step(loop_w)
        assert len(loop_w.futures) == 1
    finally:
        loop_w.close()
    client.complete_project("wa", ["origin"], "done", "admin")
    client.complete_project("wb", ["origin"], "done", "admin")

    # 2) max_running_projects=1 admits only one active project at a time.
    client.create_project("ra", "RA", "o", "g")
    client.create_project("rb", "RB", "o", "g")
    runtime_r = RuntimeConfig(
        interval_s=0.05,
        max_workers=5,
        max_running_projects=1,
        max_project_workers=5,
        worker_healthcheck="disabled",
    )
    loop_r, _ = make_loop(tmp_path, client, worker_env=slow_env, runtime=runtime_r)
    try:
        step(loop_r)
        assert len(loop_r.futures) == 1
        assert len(loop_r.runtime_project_ids) == 1
    finally:
        loop_r.close()
    client.complete_project("ra", ["origin"], "done", "admin")
    client.complete_project("rb", ["origin"], "done", "admin")

    # 3) max_project_workers=1 limits concurrent tasks within one project (two unclaimed intents).
    client.create_project("pa", "PA", "o", "g", bootstrap_enabled=False)
    client.create_intent("pa", ["origin"], "probe one", "tester")
    client.create_intent("pa", ["origin"], "probe two", "tester")
    runtime_p = RuntimeConfig(
        interval_s=0.05,
        max_workers=5,
        max_running_projects=5,
        max_project_workers=1,
        worker_healthcheck="disabled",
    )
    loop_p, _ = make_loop(tmp_path, client, runtime=runtime_p)
    try:
        step(loop_p)
        assert len(loop_p.futures) == 1
    finally:
        loop_p.close()


def test_cancel_inactive_task_and_shutdown(tmp_path: Path, service) -> None:
    client, _store = service
    client.create_project("c1", "C1", "o", "g")
    runtime = RuntimeConfig(interval_s=0.05, max_workers=1, max_project_workers=1, worker_healthcheck="disabled")
    loop, events = make_loop(tmp_path, client, worker_env={"MOCK_BOOTSTRAP_DELAY": "5"}, runtime=runtime)
    try:
        step(loop)
        assert len(loop.futures) == 1
        client.complete_project("c1", ["origin"], "manual done", "admin")
        summaries = client.list_projects()
        assert summaries[0]["status"] == "completed"
        loop._cancel_inactive_tasks(summaries)
        settle(loop)
        assert any(payload["outcome"] == "cancelled" for name, payload in events if name == "task_finished")
        loop.close()
        loop.close()  # idempotent
    finally:
        loop.close()


def test_run_loop_completes_stops_and_catches_graph_error(tmp_path: Path, service) -> None:
    import threading

    client, _store = service
    client.create_project("c1", "C1", "o", "g")
    runtime = RuntimeConfig(interval_s=0.05, max_workers=2, max_project_workers=2, worker_healthcheck="disabled")
    loop, _events = make_loop(tmp_path, client, runtime=runtime)
    loop.run(stop_event=threading.Event(), deadline=time.time() + 10)
    assert client.get_project("c1")["project"]["status"] == "completed"

    client.create_project("c2", "C2", "o", "g")
    loop2, _ = make_loop(tmp_path, client, runtime=runtime)
    stop = threading.Event()
    stop.set()
    loop2.run(stop_event=stop, deadline=time.time() + 10)
    assert client.get_project("c2")["project"]["status"] == "active"

    loop3, _ = make_loop(tmp_path, client, runtime=runtime)
    loop3.run(stop_event=threading.Event(), deadline=time.time() - 1)
    loop3.close()

    class BrokenClient:
        def list_projects(self):
            raise GraphError("down")

    monkeypatch_runtime = RuntimeConfig(
        interval_s=0.01, max_workers=1, max_project_workers=1, worker_healthcheck="disabled"
    )
    broken = DispatcherLoop(
        settings=DispatchSettings(
            runtime=monkeypatch_runtime, tasks=DEFAULT_TASKS, workers=(WorkerConfig(name="m", type="mock"),)
        ),
        client=BrokenClient(),  # type: ignore[arg-type]
        backend=ProjectWorkspace(tmp_path / "ws"),
        confirm_complete=lambda _c: True,
        log=lambda _m: None,
    )
    broken.run(stop_event=None, deadline=time.time() + 0.05)
    broken.close()


def test_env_reconcile_and_online_gating(tmp_path: Path, service) -> None:
    client, _store = service
    client.create_project("a", "A", "o", "g")
    client.create_project("b", "B", "o", "g", bootstrap_enabled=False)

    class FakeEnvController:
        max_online = 1

        def __init__(self) -> None:
            self.reconciled: list[list[str]] = []
            self.ready = ["a"]

        def reconcile(self, desired):
            self.reconciled.append(list(desired))

        def state_view(self):
            return {code: {"status": "ready" if code in self.ready else "starting"} for code in ("a", "b")}

    fake_env = FakeEnvController()
    runtime = RuntimeConfig(interval_s=0.05, max_workers=2, max_project_workers=2, worker_healthcheck="disabled")
    loop, _ = make_loop(tmp_path, client, runtime=runtime, env_controller=fake_env, online_codes=("a", "b"))
    try:
        step(loop)
        assert fake_env.reconciled[-1] == ["a"]
        assert "a" in loop._env_ready_codes and "b" not in loop._env_ready_codes
        settle(loop)
        # b 未就绪时不派发；即使 a 已完成，b 变为就绪后接管环境槽。
        fake_env.ready = ["b"]
        step(loop)
        assert fake_env.reconciled[-1] == ["b"]
        assert "b" in loop._env_ready_codes
        settle(loop)
    finally:
        loop.close()

    loop2, _ = make_loop(tmp_path, client)
    try:
        loop2._reconcile_envs(client.list_projects())
        assert loop2._env_ready_codes == set()
    finally:
        loop2.close()


def test_common_helpers_and_health_module(monkeypatch) -> None:
    class Result:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    assert preview("a  b\nc", limit=4) == "a b ..."
    assert preview("short", limit=10) == "short"
    assert did_timeout(Result(cancelled=False, timed_out=True, returncode=0)) is True
    assert did_timeout(Result(cancelled=True, timed_out=True, returncode=0)) is False
    assert did_timeout(Result(cancelled=False, timed_out=False, returncode=124)) is True
    assert cancel_reason(Result(cancelled=True, cancel_reason="stop"), None) == "stop"
    assert cancel_reason(Result(cancelled=False, cancel_reason=None), Result(reason="shutdown")) == "shutdown"
    assert cancel_reason(Result(cancelled=False, cancel_reason=None), None) is None
    runtime = RuntimeConfig(worker_healthcheck="startup_and_task")
    assert task_healthcheck_enabled(runtime) is True
    assert task_healthcheck_enabled(DEFAULT_RUNTIME) is False
    assert platform_confirmed(None, "p") is False
    assert platform_confirmed(lambda _c: (_ for _ in ()).throw(RuntimeError("x")), "p") is False
    assert platform_confirmed(lambda _c: True, "p") is True

    class Client:
        def __init__(self) -> None:
            self.calls: list[tuple] = []

        def get_project(self, project_id: str):
            self.calls.append(("get", project_id))
            if project_id == "bad":
                raise GraphError("x")
            return {"project": {"status": "active" if project_id == "ok" else "completed"}}

        def release_intent_api(self, *args):
            self.calls.append(("release", args))
            return ApiResult(200)

        def release_reason_api(self, *args):
            return ApiResult(500)

        def conclude_intent_api(self, *args):
            return ApiResult(500)

        def add_hint_api(self, *args):
            return ApiResult(200)

        def complete_project_api(self, *args):
            return ApiResult(200)

    cl = Client()
    assert project_status(cl, "ok") == "active"
    assert project_status(cl, "done") == "completed"
    assert project_status(cl, "bad") == ""
    assert project_allows_conclude_fallback(cl, "ok", worker_name="w", intent_id="i") is True
    assert project_allows_conclude_fallback(cl, "done", worker_name="w", intent_id="i") is False
    best_effort_release(cl, "p", "i", "w")
    res = write_conclude_result_with_fact_id(cl, "p", "i", "w", "d", source="test", phase_ms=1)
    assert res.status == "failed"
    assert write_conclude_result(cl, "p", "i", "w", "d", source="test", phase_ms=1, total_ms=2) == "failed"

    assert gateway_health_url("http://127.0.0.1:5/v1") == "http://127.0.0.1:5/health"
    assert gateway_health_url("http://127.0.0.1:5") == "http://127.0.0.1:5/health"
    assert http_ping_health("http://127.0.0.1:9", 0.05).ok is False
    assert isinstance(get_driver("mock"), MockDriver)
    with pytest.raises(ValueError):
        get_driver("unknown-driver")
