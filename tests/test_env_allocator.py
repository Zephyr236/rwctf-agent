import threading
import time
from pathlib import Path

import pytest

from arena.config import DispatcherConfig
from arena.dispatcher.allocator import SolverAllocator
from arena.dispatcher.envcontrol import OnlineEnvController
from arena.platform.base import PlatformError
from arena.resources import ResourceSnapshot


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------- env controller


class FakeEnvPlatform:
    def __init__(self) -> None:
        self.starts: list[str] = []
        self.closes: list[str] = []
        self.start_error: Exception | None = None
        self.close_error: Exception | None = None
        self.gate: threading.Event | None = None

    def start_env(self, code: str) -> dict:
        self.starts.append(code)
        if self.gate is not None:
            self.gate.wait(timeout=5)
        if self.start_error is not None:
            raise self.start_error
        return {"unique_code": code}

    def close_env(self, code: str) -> dict:
        self.closes.append(code)
        if self.close_error is not None:
            raise self.close_error
        return {"closed": True}


def test_env_controller_sync_lifecycle() -> None:
    platform = FakeEnvPlatform()
    clock = FakeClock()
    events: list[tuple[str, dict]] = []
    controller = OnlineEnvController(
        platform,
        max_online=2,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_event=lambda name, payload: events.append((name, payload)),
        spawn_threads=False,
    )
    controller.reconcile(["a", "b", "c"])
    assert platform.starts == ["a", "b"]
    view = controller.state_view()
    assert view["a"]["status"] == "ready" and view["a"]["epoch"] == 1
    assert view["a"]["remaining_s"] == 30.0
    assert "c" not in view or view["c"]["status"] == "idle"
    controller.reconcile(["a"])
    assert platform.closes == ["b"]
    view = controller.state_view()
    assert view["b"]["status"] == "idle" and view["b"]["started_at"] is None
    clock.advance(31.0)
    controller.reconcile(["a"])
    assert "a" in platform.closes
    assert controller.state_view()["a"]["status"] == "idle"
    clock.advance(6.0)
    controller.reconcile(["a"])
    assert platform.starts == ["a", "b", "a"]
    assert controller.state_view()["a"]["epoch"] == 2
    controller.close_all()
    assert platform.closes[-1] == "a"
    assert controller.state_view()["a"]["status"] == "idle"
    assert any(event[0] == "env_start" for event in events)
    assert any(event[0] == "env_stop" for event in events)


def test_env_controller_swap_closes_before_starting() -> None:
    order: list[tuple[str, str]] = []

    class OrderedPlatform(FakeEnvPlatform):
        def start_env(self, code: str) -> dict:
            order.append(("start", code))
            return super().start_env(code)

        def close_env(self, code: str) -> dict:
            order.append(("close", code))
            return super().close_env(code)

    platform = OrderedPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, retry_s=0.05, spawn_threads=False)
    controller.reconcile(["a"])
    assert platform.starts == ["a"]
    controller.reconcile(["b"])
    assert platform.closes == ["a"]
    assert platform.starts == ["a", "b"]
    assert order == [("start", "a"), ("close", "a"), ("start", "b")]
    view = controller.state_view()
    assert view["a"]["status"] == "idle" and view["b"]["status"] == "ready"
    assert sum(1 for item in view.values() if item["status"] == "ready") == 1


def test_env_controller_failures_and_retry() -> None:
    platform = FakeEnvPlatform()
    platform.start_error = PlatformError("busy")
    clock = FakeClock()
    events: list[tuple[str, dict]] = []
    controller = OnlineEnvController(
        platform,
        max_online=1,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_event=lambda name, payload: events.append((name, payload)),
        spawn_threads=False,
    )
    controller.reconcile(["a"])
    view = controller.state_view()
    assert view["a"]["status"] == "failed" and "busy" in view["a"]["last_error"]
    controller.reconcile(["a"])
    assert platform.starts == ["a"]
    platform.start_error = None
    clock.advance(6.0)
    controller.reconcile(["a"])
    assert platform.starts == ["a", "a"]
    assert controller.state_view()["a"]["status"] == "ready"
    platform.close_error = PlatformError("close failed")
    controller.reconcile([])
    view = controller.state_view()
    assert view["a"]["status"] == "close_failed" and "close failed" in view["a"]["last_error"]
    platform.close_error = None
    controller.reconcile(["b"])
    assert platform.starts == ["a", "a"]
    clock.advance(6.0)
    controller.reconcile(["b"])
    view = controller.state_view()
    assert view["a"]["status"] == "idle" and view["b"]["status"] == "ready"
    assert any(event[0] == "env_start_failed" for event in events)


def test_env_controller_async_start_cancel_and_error_paths() -> None:
    platform = FakeEnvPlatform()
    platform.gate = threading.Event()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, retry_s=0.05, spawn_threads=True)
    controller.reconcile(["a"])
    deadline = time.time() + 2
    while time.time() < deadline and "a" not in controller.state_view():
        time.sleep(0.005)
    assert controller.state_view()["a"]["status"] == "starting"
    controller.reconcile([])
    platform.gate.set()
    deadline = time.time() + 3
    while time.time() < deadline and controller.state_view()["a"]["status"] != "idle":
        time.sleep(0.01)
    assert controller.state_view()["a"]["status"] == "idle"
    assert platform.starts == ["a"] and platform.closes == ["a"]
    platform.gate = None
    time.sleep(0.08)
    controller.reconcile(["a"])
    deadline = time.time() + 3
    while time.time() < deadline and controller.state_view()["a"]["status"] != "ready":
        time.sleep(0.01)
    assert controller.state_view()["a"]["status"] == "ready"
    controller.close_all()
    assert controller.state_view()["a"]["status"] == "idle"
    controller.close_all()


def test_env_controller_close_all_retries_close_failed() -> None:
    platform = FakeEnvPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, retry_s=5.0, spawn_threads=False)
    controller.reconcile(["a"])
    platform.close_error = PlatformError("close failed")
    controller.reconcile([])
    assert controller.state_view()["a"]["status"] == "close_failed"
    platform.close_error = None
    controller.close_all()
    view = controller.state_view()
    assert view["a"]["status"] == "idle"
    assert platform.closes == ["a", "a"]


def test_env_controller_unexpected_state_guard() -> None:
    platform = FakeEnvPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, spawn_threads=False)
    controller.reconcile(["a"])
    controller._states["a"].status = "idle"
    controller._do_start("a")
    # 平台启动已发出但状态不是 starting 时，必须立刻补关平台环境，且不得标记为 ready。
    assert platform.closes == ["a"]
    assert controller.state_view()["a"]["status"] == "idle"


# ---------------------------------------------------------------- allocator


class FakeProc:
    def __init__(self, pid: int, cmd: list[str], exit_on_terminate: bool = True) -> None:
        self.pid = pid
        self.cmd = list(cmd)
        self._rc: int | None = None
        self.terminated = False
        self.killed = False
        self.exit_on_terminate = exit_on_terminate

    def poll(self) -> int | None:
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        if self.exit_on_terminate:
            self._rc = 0

    def kill(self) -> None:
        self.killed = True
        self._rc = -9


class FakePopen:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.procs: list[FakeProc] = []
        self.next_pid = 900000
        self.exit_on_terminate = True

    def __call__(self, cmd, **kwargs):
        proc = FakeProc(self.next_pid, cmd, exit_on_terminate=self.exit_on_terminate)
        self.next_pid += 1
        self.calls.append({"cmd": list(cmd), "kwargs": kwargs})
        self.procs.append(proc)
        return proc


class FakeProbe:
    def __init__(self, available_mb: float = 4096.0) -> None:
        self.available_mb = available_mb
        self.rss: dict[int, float] = {}

    def snapshot(self) -> ResourceSnapshot:
        return ResourceSnapshot(total_mb=8192.0, available_mb=self.available_mb, cpu_count=4, load1=0.1, source="fake")

    def process_rss_mb(self, pid: int) -> float:
        return self.rss.get(pid, 0.0)


def make_allocator(
    tmp_path: Path,
    *,
    popen: FakePopen | None = None,
    probe: FakeProbe | None = None,
    clock=FakeClock,
    challenge_order=None,
    **overrides,
) -> tuple[SolverAllocator, list, FakePopen]:
    popen = popen or FakePopen()
    probe = probe or FakeProbe()
    events: list[tuple[str, dict]] = []
    config = DispatcherConfig(
        interval_s=overrides.get("interval_s", 1.0),
        model_timeout_s=1.0,
        memory_reserve_mb=overrides.get("memory_reserve_mb", 100.0),
        per_solver_mb=overrides.get("per_solver_mb", 50.0),
        env_retry_s=1.0,
        close_grace_s=overrides.get("close_grace_s", 0.2),
        solver_uid=overrides.get("solver_uid"),
        solver_gid=overrides.get("solver_gid"),
    )
    clock_obj = clock() if isinstance(clock, type) else clock
    allocator = SolverAllocator(
        solver_env={
            "ARENA_MODEL_API_KEY": "top-secret",
            "ARENA_MODEL_API_KEY_FILE": "/x",
            "ARENA_SOLVER_TOKEN": "solver-secret",
            "ARENA_SOLVER_TOKEN_FILE": "/y",
            "ARENA_SOLVER_API_BASE": "http://127.0.0.1:9",
            "BENCHMARK_TOKEN": "bench-secret",
            "KEEP": "1",
            "PATH": "/usr/bin",
            "ARENA_GRAPH_URL": "http://127.0.0.1:1",
            "ARENA_MODEL_NAME": "m",
        },
        python_executable="python-test",
        repo_root=Path("/repo"),
        work_root=tmp_path / "work",
        probe=probe,
        config=config,
        challenge_order=challenge_order or ["a", "b"],
        clock=clock_obj,
        on_event=lambda name, payload: events.append((name, payload)),
        popen_factory=popen,
        sleep=clock_obj.advance if hasattr(clock_obj, "advance") else (lambda _s: None),
    )
    return allocator, events, popen


def test_allocator_spawn_env_and_paths(tmp_path: Path) -> None:
    allocator, events, popen = make_allocator(tmp_path)
    summary = allocator.reconcile({"a": 1, "b": 1}, set())
    assert summary == {"spawned": 2, "stopped": 0, "active": 2}
    assert allocator.running_counts() == {"a": 1, "b": 1}
    call = popen.calls[0]
    env = call["kwargs"]["env"]
    for forbidden in (
        "ARENA_MODEL_API_KEY",
        "ARENA_MODEL_API_KEY_FILE",
        "ARENA_SOLVER_TOKEN",
        "ARENA_SOLVER_TOKEN_FILE",
        "ARENA_SOLVER_API_BASE",
        "BENCHMARK_TOKEN",
    ):
        assert forbidden not in env
    assert "KEEP" not in env
    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == str(tmp_path / "work" / "a" / "lane-0")
    assert env["TMPDIR"] == str(tmp_path / "work" / "a" / "lane-0" / ".tmp")
    assert env["ARENA_GRAPH_URL"] == "http://127.0.0.1:1"
    assert env["ARENA_MODEL_NAME"] == "m"
    assert env["PYTHONPATH"].startswith("/repo")
    assert "arena.solver.worker" in call["cmd"]
    assert "--worker-id" in call["cmd"] and "solver-a-0" in call["cmd"]
    assert call["kwargs"]["cwd"] == str(tmp_path / "work" / "a" / "lane-0")
    assert (tmp_path / "work" / "a" / "lane-0").exists()
    assert (tmp_path / "work" / "a" / "lane-0.log").exists()
    assert any(event[0] == "solver_start" for event in events)


def test_allocator_reconcile_stop_and_solved(tmp_path: Path) -> None:
    allocator, _events, popen = make_allocator(tmp_path)
    allocator.reconcile({"a": 2, "b": 1}, set())
    assert len(allocator.active) == 3
    summary = allocator.reconcile({"a": 1, "b": 0}, set())
    assert summary["stopped"] == 2
    assert allocator.running_counts() == {"a": 1}
    assert all(proc.terminated for proc in popen.procs[-2:])
    allocator.reconcile({"a": 2}, set())
    assert allocator.running_counts() == {"a": 2}
    summary = allocator.reconcile({"a": 2}, {"a"})
    assert summary["stopped"] == 2
    assert allocator.running_counts() == {}
    allocator.reconcile({"zzz": 1}, set())
    assert allocator.running_counts() == {}


def test_allocator_dynamic_memory_gate(tmp_path: Path) -> None:
    probe = FakeProbe(available_mb=4096.0)
    allocator, _events, popen = make_allocator(tmp_path, probe=probe, memory_reserve_mb=0, per_solver_mb=0)
    view = allocator.memory_view()
    assert view["reserve_mb"] == pytest.approx(655.4, abs=0.2)
    assert view["per_solver_mb"] == pytest.approx(64.0)
    assert view["max_new_solvers"] == int((4096.0 - 655.36) // 64.0)
    allocator.reconcile({"a": 1}, set())
    proc = popen.procs[0]
    probe.rss[proc.pid] = 100.0
    view2 = allocator.memory_view()
    assert view2["per_solver_mb"] == pytest.approx(150.0)


def test_allocator_memory_gate(tmp_path: Path) -> None:
    probe = FakeProbe(available_mb=140.0)
    allocator, events, _popen = make_allocator(tmp_path, probe=probe, memory_reserve_mb=100.0, per_solver_mb=50.0)
    summary = allocator.reconcile({"a": 1}, set())
    assert summary["spawned"] == 0
    assert any(event[0] == "spawn_blocked" for event in events)
    probe.available_mb = 160.0
    summary = allocator.reconcile({"a": 1}, set())
    assert summary["spawned"] == 1
    assert allocator.running_counts() == {"a": 1}
    # 现有 solver 的占用已经反映在 available_mb 里，不能按 active 数重复扣减。
    summary = allocator.reconcile({"a": 2}, set())
    assert summary["spawned"] == 1
    assert allocator.running_counts() == {"a": 2}
    probe.available_mb = 149.0
    summary = allocator.reconcile({"a": 3}, set())
    assert summary["spawned"] == 0
    assert allocator.running_counts() == {"a": 2}


def test_allocator_reap_stats_and_hard_kill(tmp_path: Path) -> None:
    clock = FakeClock()
    popen = FakePopen()
    probe = FakeProbe()
    allocator, events, _ = make_allocator(tmp_path, popen=popen, probe=probe, clock=clock, close_grace_s=0.2)
    allocator.reconcile({"a": 1}, set())
    proc = popen.procs[0]
    probe.rss[proc.pid] = 20.0
    stats = allocator.stats()
    assert stats[0]["rss_mb"] == 20.0
    proc._rc = 0
    allocator.reap()
    assert allocator.active == {}
    assert any(event[0] == "solver_exit" for event in events)
    popen.exit_on_terminate = False
    allocator.reconcile({"a": 1}, set())
    second = popen.procs[-1]
    allocator.reconcile({"a": 0}, set())
    assert second.terminated is True and second.killed is False
    allocator.reap()
    clock.advance(0.3)
    allocator.reap()
    assert second.killed is True
    allocator.stop_all()
    assert allocator.active == {}


def test_allocator_stop_all(tmp_path: Path) -> None:
    clock = FakeClock()
    allocator, _events, popen = make_allocator(tmp_path, clock=clock)
    allocator.reconcile({"a": 2}, set())
    allocator.stop_all()
    assert allocator.active == {}
    assert all(proc.terminated for proc in popen.procs)


def test_env_controller_writes_hints_on_expiry_and_restart() -> None:
    platform = FakeEnvPlatform()
    clock = FakeClock()
    hints: list[tuple[str, str, str]] = []
    controller = OnlineEnvController(
        platform,
        max_online=1,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_hint=lambda code, content, creator: hints.append((code, content, creator)),
        spawn_threads=False,
    )
    controller.reconcile(["a"])
    assert hints == []
    clock.advance(31.0)
    controller.reconcile(["a"])
    assert any("即将关闭并重建" in content for _, content, _ in hints)
    assert not any("container_addr" in content or "list_challenges" in content for _, content, _ in hints)
    clock.advance(6.0)
    controller.reconcile(["a"])
    assert any("已重新创建" in content for _, content, _ in hints)
    assert not any("container_addr" in content or "list_challenges" in content for _, content, _ in hints)
    controller.reconcile(["b"])
    assert any("已由调度器关闭" in content for _, content, _ in hints)


def test_env_controller_hint_callback_failure_is_ignored() -> None:
    platform = FakeEnvPlatform()
    clock = FakeClock()

    def broken_hint(_code: str, _content: str, _creator: str) -> None:
        raise RuntimeError("hint store down")

    controller = OnlineEnvController(
        platform,
        max_online=1,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_hint=broken_hint,
        spawn_threads=False,
    )
    controller.reconcile(["a"])
    clock.advance(31.0)
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "idle"


def test_allocator_drops_privileges_when_configured(tmp_path: Path) -> None:
    allocator, _events, popen = make_allocator(tmp_path, solver_uid=1000, solver_gid=1000)
    allocator.reconcile({"a": 2, "b": 1}, set())
    uids = sorted(call["kwargs"]["user"] for call in popen.calls)
    gids = sorted(call["kwargs"]["group"] for call in popen.calls)
    assert uids == [1000, 1001, 1002]
    assert gids == [1000, 1001, 1002]
    plain, _plain_events, plain_popen = make_allocator(tmp_path / "plain")
    plain.reconcile({"a": 1}, set())
    assert "user" not in plain_popen.calls[0]["kwargs"]


def test_env_controller_stale_start_still_closes_platform_env() -> None:
    platform = FakeEnvPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, spawn_threads=False)
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "ready"
    # 模拟平台启动响应到达前状态已被其他路径改成 closing/idle：必须补关已启动的平台环境。
    controller._states["a"].status = "idle"
    controller._do_start("a")
    assert platform.closes == ["a"]
    assert controller.state_view()["a"]["status"] == "idle"


def test_runner_env_hint_appends_target_address(tmp_path: Path) -> None:
    from arena.graph.client import GraphClient
    from arena.graph.server import GraphServer
    from arena.graph.store import GraphStore
    from arena.platform.base import ChallengeMeta
    from arena.runner import _make_env_hint

    store = GraphStore(":memory:")
    server = GraphServer(store)
    client = GraphClient(server.start())
    try:
        client.create_project("c1", "C1", "origin", "goal")

        class Platform:
            def list_challenges(self) -> list[ChallengeMeta]:
                return [
                    ChallengeMeta.from_payload(
                        {"unique_code": "c1", "title": "C1", "data_plane": True, "container_addr": ["10.9.9.9:80"]}
                    )
                ]

        hint = _make_env_hint(Platform(), client)
        hint("c1", "环境已重新创建（旧地址可能已失效）", "t")
        hints = client.get_project("c1")["hints"]
        assert any("10.9.9.9:80" in item["content"] for item in hints)
    finally:
        server.stop()
        store.close()


def test_env_controller_platform_429_cooldown_retry() -> None:
    from arena.platform.base import PlatformHTTPError

    class CooldownPlatform(FakeEnvPlatform):
        def __init__(self) -> None:
            super().__init__()
            self.first = True

        def start_env(self, code: str) -> dict:
            self.starts.append(code)
            if self.first:
                self.first = False
                raise PlatformHTTPError(429, '{"code":"environment_cooldown","retryAfterSeconds":5}')
            return {"unique_code": code}

    platform = CooldownPlatform()
    clock = FakeClock()
    events: list[tuple[str, dict]] = []
    controller = OnlineEnvController(
        platform,
        max_online=1,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_event=lambda name, payload: events.append((name, payload)),
        spawn_threads=False,
    )
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "failed"
    assert any(name == "env_start_failed" for name, _ in events)
    controller.reconcile(["a"])
    assert len(platform.starts) == 1
    clock.advance(6.0)
    controller.reconcile(["a"])
    assert len(platform.starts) == 2
    assert controller.state_view()["a"]["status"] == "ready"


def test_env_controller_zero_duration_never_expires() -> None:
    platform = FakeEnvPlatform()
    clock = FakeClock()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=0, spawn_threads=False, clock=clock)
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "ready"
    assert controller.state_view()["a"]["remaining_s"] is None
    clock.advance(100000.0)
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "ready"
    assert platform.closes == []
