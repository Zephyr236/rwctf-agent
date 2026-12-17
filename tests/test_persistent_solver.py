"""持久 solver 模式（per-challenge 长会话）任务与调度测试。"""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

from arena.dispatcher.models import DispatchSettings, RuntimeConfig, TasksConfig, WorkerConfig
from arena.dispatcher.runtime.cancellation import TaskCancellation
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.scheduler.loop import DispatcherLoop
from arena.dispatcher.tasks.solve import run_solve_task, solver_session_id
from arena.dispatcher.workers.adapters.mock import MockDriver
from arena.dispatcher.workers.health import HealthResult
from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import GraphStore


def make_service():
    store = GraphStore(":memory:", intent_timeout=30, reason_timeout=30)
    server = GraphServer(store)
    client = GraphClient(server.start())
    client.create_project("p1", "P1", "origin text", "goal text")
    return store, server, client


def make_settings(worker_env: dict[str, str] | None = None, **tasks_kwargs) -> DispatchSettings:
    tasks = TasksConfig(
        bootstrap_timeout_s=3.0,
        bootstrap_conclude_timeout_s=3.0,
        reason_timeout_s=3.0,
        reason_max_intents=2,
        explore_timeout_s=3.0,
        explore_conclude_timeout_s=3.0,
        solve_timeout_s=tasks_kwargs.pop("solve_timeout_s", 3.0),
        **tasks_kwargs,
    )
    worker = WorkerConfig(name="mock", type="mock", task_types=("solve",), max_running=2, env=worker_env or {})
    runtime = RuntimeConfig(
        interval_s=0.05,
        max_workers=2,
        max_project_workers=1,
        worker_healthcheck="disabled",
        persistent_solver=True,
    )
    return DispatchSettings(runtime=runtime, tasks=tasks, workers=(worker,))


def test_run_solve_task_fresh_resumed_cancelled_failed_and_timeout(tmp_path: Path) -> None:
    store, server, client = make_service()
    backend = ProjectWorkspace(tmp_path / "ws")
    try:
        project = client.get_project("p1")
        worker = WorkerConfig(name="mock", type="mock", task_types=("solve",))
        settings = make_settings()
        assert run_solve_task(settings, client, backend, project, "facts: []", worker, TaskCancellation()) == "success"

        session_path = backend.workspace_dir("p1") / ".arena" / "sessions" / f"{solver_session_id('p1')}.json"
        session_path.parent.mkdir(parents=True, exist_ok=True)
        session_path.write_text("[]", encoding="utf-8")
        assert run_solve_task(settings, client, backend, project, "facts: []", worker, TaskCancellation()) == "success"

        cancelled = TaskCancellation()
        cancelled.cancel("stop")
        assert run_solve_task(settings, client, backend, project, "facts: []", worker, cancelled) == "cancelled"

        failed_settings = make_settings({"MOCK_SOLVE_OUTPUT": "EXIT:2"})
        assert (
            run_solve_task(
                failed_settings, client, backend, project, "facts: []", failed_settings.workers[0], TaskCancellation()
            )
            == "failed"
        )

        slow_settings = make_settings({"MOCK_SOLVE_DELAY": "5"}, solve_timeout_s=0.1)
        assert (
            run_solve_task(
                slow_settings, client, backend, project, "facts: []", slow_settings.workers[0], TaskCancellation()
            )
            == "timeout"
        )
    finally:
        server.stop()
        store.close()


def test_run_solve_task_health_unhealthy_and_resume_argv(tmp_path: Path, monkeypatch) -> None:
    store, server, client = make_service()
    backend = ProjectWorkspace(tmp_path / "ws")
    seen: list[list[str]] = []

    class RecordingDriver(MockDriver):
        healthy = False

        def check_health(self, worker, *, timeout):
            return HealthResult(ok=self.healthy, status=200 if self.healthy else 503)

        def build_resume(self, worker, prompt, session):
            argv = super().build_resume(worker, prompt, session)
            seen.append(list(argv))
            return argv

    driver = RecordingDriver()
    import arena.dispatcher.tasks.solve as solve_module

    monkeypatch.setattr(solve_module, "get_driver", lambda _worker_type: driver)
    try:
        project = client.get_project("p1")
        worker = WorkerConfig(name="mock", type="mock", task_types=("solve",))
        settings = make_settings()
        settings = replace(settings, runtime=replace(settings.runtime, worker_healthcheck="startup_and_task"))
        assert (
            run_solve_task(settings, client, backend, project, "facts: []", worker, TaskCancellation()) == "unhealthy"
        )
        driver.healthy = True
        session_path = backend.workspace_dir("p1") / ".arena" / "sessions" / f"{solver_session_id('p1')}.json"
        session_path.parent.mkdir(parents=True, exist_ok=True)
        session_path.write_text("[]", encoding="utf-8")
        assert run_solve_task(settings, client, backend, project, "facts: []", worker, TaskCancellation()) == "success"
        assert seen and "--resume" in seen[0] and "--session-id" in seen[0]
    finally:
        server.stop()
        store.close()


def test_dispatcher_persistent_solver_dispatch_cooldown_and_platform_completion(tmp_path: Path) -> None:
    store, server, client = make_service()
    backend = ProjectWorkspace(tmp_path / "ws")
    now = [0.0]
    confirmed = [False]
    settings = make_settings()
    loop = DispatcherLoop(
        settings=settings,
        client=client,
        backend=backend,
        confirm_complete=lambda code: confirmed[0] if code == "p1" else (_ for _ in ()).throw(RuntimeError("x")),
        log=lambda _m: None,
        clock=lambda: now[0],
    )
    try:
        summaries = client.list_projects()
        assert loop._try_dispatch_project(summaries[0]) is True
        assert loop._try_dispatch_solve("p1") is False
        deadline = time.time() + 10
        while time.time() < deadline and not all(f.done() for f in loop.futures):
            time.sleep(0.02)
        assert all(f.done() for f in loop.futures)
        loop._reap_futures()
        assert client.get_project("p1")["project"]["status"] == "active"
        assert loop._solver_retry_after["p1"] > now[0]
        assert loop._try_dispatch_solve("p1") is False

        now[0] = 10.0
        confirmed[0] = True
        assert loop._try_dispatch_solve("p1") is False
        assert client.get_project("p1")["project"]["status"] == "completed"

        # confirm 抛异常时安全返回 False，不会误完成。
        loop2 = DispatcherLoop(
            settings=settings,
            client=client,
            backend=backend,
            confirm_complete=lambda _code: (_ for _ in ()).throw(RuntimeError("down")),
            log=lambda _m: None,
        )
        try:
            assert loop2._maybe_complete_on_platform("p1", "mock") is False
        finally:
            loop2.close()

        # 没有可处理 solve 任务的 worker 时不派发。
        no_solve = DispatchSettings(
            runtime=settings.runtime,
            tasks=settings.tasks,
            workers=(WorkerConfig(name="boot", type="mock", task_types=("bootstrap",)),),
        )
        loop3 = DispatcherLoop(
            settings=no_solve,
            client=client,
            backend=backend,
            confirm_complete=lambda _c: False,
            log=lambda _m: None,
        )
        try:
            assert loop3._try_dispatch_solve("p1") is False
        finally:
            loop3.close()
    finally:
        loop.close()
        server.stop()
        store.close()


def test_dispatcher_reconciles_platform_completion_and_cancels_running_solver(tmp_path: Path) -> None:
    store, server, client = make_service()
    backend = ProjectWorkspace(tmp_path / "ws")
    now = [0.0]
    confirmed = [False]
    settings = make_settings({"MOCK_SOLVE_DELAY": "5"})
    loop = DispatcherLoop(
        settings=settings,
        client=client,
        backend=backend,
        confirm_complete=lambda _code: confirmed[0],
        log=lambda _m: None,
        clock=lambda: now[0],
    )
    try:
        assert loop._try_dispatch_solve("p1") is True
        assert len(loop.futures) == 1
        summaries = client.list_projects()
        confirmed[0] = True
        loop._reconcile_platform_completions(summaries)
        assert client.get_project("p1")["project"]["status"] == "completed"
        # 同一节拍内再次调用会因 platform_check_s 限流跳过。
        loop._reconcile_platform_completions(summaries)
        time.sleep(0.2)
    finally:
        loop.close()
        server.stop()
        store.close()


def test_env_rotation_fairness_covers_never_held_online_projects(tmp_path: Path) -> None:
    store, server, client = make_service()
    for code in ("b", "c", "d"):
        client.create_project(code, code.upper(), "o", "g")
    backend = ProjectWorkspace(tmp_path / "ws")

    class FakeEnv:
        max_online = 1

        def reconcile(self, desired):
            self.last = list(desired)

        def state_view(self):
            return {code: {"status": "ready"} for code in ("p1", "b", "c", "d")}

    env = FakeEnv()
    now = [0.0]
    settings = make_settings()
    from dataclasses import replace as _replace

    settings = _replace(settings, runtime=_replace(settings.runtime, env_slot_max_s=10.0))
    loop = DispatcherLoop(
        settings=settings,
        client=client,
        backend=backend,
        confirm_complete=lambda _c: False,
        env_controller=env,
        online_codes=("p1", "b", "c", "d"),
        log=lambda _m: None,
        clock=lambda: now[0],
    )
    summaries = client.list_projects()
    try:
        loop._reconcile_envs(summaries)
        assert loop._env_holders == ["p1"]
        for step, expected in enumerate(("b", "c", "d"), start=1):
            now[0] = step * 10.0
            loop._reconcile_envs(summaries)
            assert loop._env_holders == [expected]
        now[0] = 40.0
        loop._reconcile_envs(summaries)
        assert loop._env_holders == ["p1"]
    finally:
        loop.close()
        server.stop()
        store.close()
