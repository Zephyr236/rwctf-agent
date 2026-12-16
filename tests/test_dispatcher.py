import json
import threading
import time
from pathlib import Path

import pytest

from arena.config import DispatcherConfig
from arena.dispatcher.allocator import SolverAllocator
from arena.dispatcher.envcontrol import OnlineEnvController
from arena.dispatcher.llm import decide, parse_allocation
from arena.dispatcher.loop import Dispatcher
from arena.dispatcher.state import render_state
from arena.gateway import ModelError
from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import GraphError, GraphStore
from arena.platform.base import ChallengeMeta, PlatformError
from arena.resources import ResourceSnapshot


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------- llm parsing


def test_parse_allocation_valid_and_clamping() -> None:
    codes = ["ch1", "ch2", "ch3"]
    online = ["ch1", "ch3"]
    text = (
        "```json\n"
        + json.dumps(
            {
                "solvers": {"ch1": 2, "ch2": 1, "ch3": 0, "unknown": 5, "ch1x": 9},
                "envs": ["ch1", "ch2", "ch3", "ch1", "bogus", 123],
                "reason": " test reason ",
            }
        )
        + "\n```"
    )
    result = parse_allocation(text, codes=codes, online_codes=online, max_envs=2)
    assert result == {"solvers": {"ch1": 2, "ch2": 1, "ch3": 0}, "envs": ["ch1", "ch3"], "reason": "test reason"}


def test_parse_allocation_types_and_fallbacks() -> None:
    assert parse_allocation("no json", codes=["a"], online_codes=[], max_envs=1) is None
    assert parse_allocation('{"solvers": []}', codes=["a"], online_codes=[], max_envs=1) is None
    assert parse_allocation("{bad json}", codes=["a"], online_codes=[], max_envs=1) is None
    result = parse_allocation(
        json.dumps(
            {
                "solvers": {"a": True, "b": -1, "c": "3", "d": 2.0, "e": 1.5, "f": None, "g": [1]},
                "envs": None,
            }
        ),
        codes=["a", "b", "c", "d", "e", "f", "g", "ch1-abc"],
        online_codes=["c"],
        max_envs=1,
    )
    assert result["solvers"] == {}
    assert result["envs"] == []
    strict = parse_allocation(
        json.dumps({"solvers": {"c": 3, "d": "2", "e": 2.0, "f": 0}}),
        codes=["c", "d", "e", "f"],
        online_codes=[],
        max_envs=1,
    )
    assert strict["solvers"] == {"c": 3, "f": 0}
    assert (
        parse_allocation(json.dumps({"solvers": {"c": 1}, "envs": "bad"}), codes=["c"], online_codes=["c"], max_envs=1)
        is None
    )
    prefix = parse_allocation(
        json.dumps({"solvers": {"ch1": 1}, "envs": ["ch1"], "reason": 5}),
        codes=["ch1-abc"],
        online_codes=["ch1-abc"],
        max_envs=1,
    )
    assert prefix["solvers"] == {}
    assert prefix["envs"] == []
    assert prefix["reason"] == ""


def test_decide_with_stub_model() -> None:
    class Model:
        def __init__(self, item):
            self.item = item

        def chat(self, messages, timeout_s=None):
            if isinstance(self.item, Exception):
                raise self.item
            return self.item

    valid = {"choices": [{"message": {"content": json.dumps({"solvers": {"a": 1}, "envs": [], "reason": "ok"})}}]}
    result = decide(Model(valid), "state", codes=["a"], online_codes=[], max_envs=1, timeout_s=1)
    assert result["solvers"] == {"a": 1}
    assert decide(Model(ModelError("boom")), "state", codes=["a"], online_codes=[], max_envs=1, timeout_s=1) is None
    assert decide(Model({"choices": []}), "state", codes=["a"], online_codes=[], max_envs=1, timeout_s=1) is None
    assert (
        decide(
            Model({"choices": [{"message": {"content": None}}]}),
            "state",
            codes=["a"],
            online_codes=[],
            max_envs=1,
            timeout_s=1,
        )
        is None
    )


# ---------------------------------------------------------------- state render


def test_render_state_contains_sections() -> None:
    text = render_state(
        {
            "resources": {"available_mb": 100.0, "total_mb": 200.0, "cpu_count": 2, "load1": 0.5, "source": "host"},
            "solvers": {"count": 1, "processes": [{"worker_id": "w1", "challenge": "ch1", "rss_mb": 10.0}]},
            "time": {"elapsed_s": 10.0, "remaining_s": 20.0},
            "max_online_envs": 2,
            "challenges": [
                {
                    "code": "ch1",
                    "title": "T",
                    "category": "web",
                    "online": True,
                    "solved": False,
                    "solver_count": 1,
                    "graph": {
                        "initial": False,
                        "fact_count": 3,
                        "unclaimed_intents": 1,
                        "working_intents": 0,
                        "hint_count": 1,
                        "recent_facts": ["fact one"],
                    },
                    "env": {"status": "ready", "elapsed_s": 5.0, "remaining_s": 25.0, "epoch": 1, "last_error": "oops"},
                },
                {
                    "code": "ch2",
                    "title": "U",
                    "online": False,
                    "solved": True,
                    "solver_count": 0,
                    "graph": {"initial": True, "fact_count": 2, "recent_facts": []},
                    "env": None,
                    "error": "graph broke",
                },
            ],
            "last_allocation": {"solvers": {"ch1": 1}, "envs": ["ch1"], "reason": "because"},
        }
    )
    assert "可用内存: 100.0 MB" in text
    assert "[ch1] T · 在线 · web · 进行中" in text
    assert "最近 Fact: fact one" in text
    assert "环境: ready" in text and "epoch=1" in text and "oops" in text
    assert "状态读取错误: graph broke" in text
    assert "上一次调度" in text and "because" in text
    assert "CPU: 2 核, load1: 0.5" in text
    assert "当前运行 solver 进程数: 1" in text
    assert "solver 进程: w1(ch1, 10MB)" in text
    assert "已用 10s, 剩余 20s" in text
    assert "在线环境并发上限: 2" in text
    assert "图: 初始态=否, facts=3, 未认领 intent=1, 进行中 intent=0, hints=1" in text
    assert "[ch2] U · 离线" in text and "已解出" in text
    from arena.dispatcher.state import _fmt_seconds

    assert _fmt_seconds(None) == "-"
    minimal = render_state({"resources": None, "solvers": None, "time": None, "challenges": None})
    assert "可用内存: ? MB" in minimal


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


def test_env_controller_unexpected_state_guard() -> None:
    platform = FakeEnvPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, spawn_threads=False)
    controller.reconcile(["a"])
    controller._states["a"].status = "idle"
    controller._do_start("a")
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


def test_allocator_memory_gate(tmp_path: Path) -> None:
    probe = FakeProbe(available_mb=160.0)
    allocator, events, _popen = make_allocator(tmp_path, probe=probe, memory_reserve_mb=100.0, per_solver_mb=50.0)
    summary = allocator.reconcile({"a": 3}, set())
    assert summary["spawned"] == 1
    assert any(event[0] == "spawn_blocked" for event in events)
    probe.available_mb = 1000.0
    summary = allocator.reconcile({"a": 3}, set())
    assert summary["spawned"] == 2
    assert allocator.running_counts() == {"a": 3}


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


# ---------------------------------------------------------------- dispatcher loop


class StubAllocator:
    def __init__(self) -> None:
        self.reconciled: list[tuple[dict, set]] = []
        self.stats_list: list[dict] = []
        self.counts: dict[str, int] = {}

    def stats(self) -> list[dict]:
        return list(self.stats_list)

    def running_counts(self) -> dict[str, int]:
        return dict(self.counts)

    def reconcile(self, solvers: dict, solved: set) -> dict:
        self.reconciled.append((dict(solvers), set(solved)))
        return {"spawned": 0, "stopped": 0, "active": 0}


class StubEnvController:
    def __init__(self) -> None:
        self.max_online = 2
        self.reconciled: list[list[str]] = []
        self.view: dict = {}

    def state_view(self) -> dict:
        return dict(self.view)

    def reconcile(self, desired) -> None:
        self.reconciled.append(list(desired))


class StubProbe:
    def snapshot(self) -> ResourceSnapshot:
        return ResourceSnapshot(total_mb=1000.0, available_mb=500.0, cpu_count=2, load1=0.1, source="stub")


class StubModel:
    def __init__(self, items) -> None:
        self.items = list(items)
        self.calls = 0

    def chat(self, messages, timeout_s=None, **_kwargs):
        self.calls += 1
        item = self.items.pop(0) if self.items else {"choices": [{"message": {"content": "{}"}}]}
        if isinstance(item, Exception):
            raise item
        return item


def content_response(text: str) -> dict:
    return {"choices": [{"message": {"content": text}}]}


@pytest.fixture()
def graph_client():
    store = GraphStore(":memory:", intent_timeout=30, reason_timeout=30)
    server = GraphServer(store)
    client = GraphClient(server.start())
    client.create_project("ch1", "Online Challenge", "origin1", "goal1")
    client.create_project("ch2", "Offline Challenge", "origin2", "goal2")
    yield client
    server.stop()
    store.close()


def make_dispatcher(
    tmp_path: Path,
    client: GraphClient,
    model: StubModel,
    *,
    allocator=None,
    env=None,
    probe=None,
    runlog=None,
    clock=None,
) -> tuple[Dispatcher, list, StubAllocator, StubEnvController]:
    challenges = [
        ChallengeMeta.from_payload(
            {
                "unique_code": "ch1",
                "title": "Online Challenge",
                "category": "web",
                "tags": ["online"],
                "container_addr": ["1.2.3.4:80"],
                "data_plane": True,
            }
        ),
        ChallengeMeta.from_payload({"unique_code": "ch2", "title": "Offline Challenge", "category": "crypto"}),
    ]
    allocator = allocator or StubAllocator()
    env = env or StubEnvController()
    events: list[tuple[str, dict]] = []

    def _runlog(name: str, payload: dict) -> None:
        events.append((name, payload))
        if runlog is not None:
            runlog(name, payload)

    dispatcher = Dispatcher(
        config=DispatcherConfig(interval_s=0.01, model_timeout_s=1.0),
        challenges=challenges,
        graph=client,
        model_client=model,
        probe=probe or StubProbe(),
        allocator=allocator,
        env_controller=env,
        run_started_at=1000.0,
        deadline=2000.0,
        runlog=_runlog,
        dispatcher_json_path=tmp_path / "dispatcher.json",
        clock=clock or (lambda: 1000.0),
        log=lambda _m: None,
    )
    return dispatcher, events, allocator, env


def test_dispatcher_tick_valid_and_persist(tmp_path: Path, graph_client: GraphClient) -> None:
    model = StubModel(
        [content_response(json.dumps({"solvers": {"ch1": 2, "ch2": 1}, "envs": ["ch1", "ch2"], "reason": "go"}))]
    )
    dispatcher, events, allocator, env = make_dispatcher(tmp_path, graph_client, model)
    payload = dispatcher.tick()
    assert payload["solvers"] == {"ch1": 2, "ch2": 1}
    assert payload["envs"] == ["ch1"]
    assert payload["reason"] == "go"
    assert env.reconciled == [["ch1"]]
    assert allocator.reconciled == [({"ch1": 2, "ch2": 1}, set())]
    saved = json.loads((tmp_path / "dispatcher.json").read_text(encoding="utf-8"))
    assert saved["solvers"] == {"ch1": 2, "ch2": 1}
    assert saved["applied"]["spawned"] == 0
    assert any(event[0] == "dispatcher_decision" for event in events)


def test_dispatcher_fills_missing_codes_and_reuses_on_invalid(tmp_path: Path, graph_client: GraphClient) -> None:
    model = StubModel(
        [
            content_response(json.dumps({"solvers": {"ch1": 2, "ch2": 1}, "envs": ["ch1"], "reason": "first"})),
            content_response(json.dumps({"solvers": {"ch1": 3}, "envs": ["ch1"], "reason": "partial"})),
            content_response("not json at all"),
        ]
    )
    dispatcher, _events, allocator, env = make_dispatcher(tmp_path, graph_client, model)
    dispatcher.tick()
    second = dispatcher.tick()
    assert second["solvers"] == {"ch1": 3, "ch2": 1}
    third = dispatcher.tick()
    assert third["solvers"] == {"ch1": 3, "ch2": 1}
    assert third["reason"].startswith("reuse previous")
    assert len(allocator.reconciled) == 3
    assert len(env.reconciled) == 3


def test_dispatcher_invalid_without_previous(tmp_path: Path, graph_client: GraphClient) -> None:
    model = StubModel([content_response("nonsense")])
    dispatcher, events, allocator, _env = make_dispatcher(tmp_path, graph_client, model)
    assert dispatcher.tick() is None
    assert allocator.reconciled == []
    assert any(event[0] == "dispatcher_no_decision" for event in events)


def test_dispatcher_model_error_and_graph_error(tmp_path: Path, graph_client: GraphClient) -> None:
    class BrokenGraph:
        def get_project(self, _code: str) -> dict:
            raise GraphError("graph down")

    challenges = [ChallengeMeta.from_payload({"unique_code": "ch1", "title": "T", "tags": ["online"]})]
    events: list = []
    dispatcher = Dispatcher(
        config=DispatcherConfig(interval_s=0.01, model_timeout_s=1.0),
        challenges=challenges,
        graph=BrokenGraph(),  # type: ignore[arg-type]
        model_client=StubModel([ModelError("down")]),
        probe=StubProbe(),
        allocator=StubAllocator(),
        env_controller=StubEnvController(),
        run_started_at=1000.0,
        deadline=2000.0,
        runlog=lambda name, payload: events.append((name, payload)),
        dispatcher_json_path=None,
        clock=lambda: 1000.0,
        log=lambda _m: None,
    )
    assert dispatcher.tick() is None
    text, state, solved = dispatcher.build_state()
    assert "graph down" in text
    assert state["challenges"][0]["error"] == "graph down"
    assert solved == set()


def test_dispatcher_detects_solved_challenge(tmp_path: Path, graph_client: GraphClient) -> None:
    graph_client.heartbeat_intent("ch1", "i001", "w1")
    graph_client.conclude_intent("ch1", "i001", "w1", "fact")
    graph_client.complete_project("ch1", ["f001"], "done", "w1")
    model = StubModel(
        [
            content_response(json.dumps({"solvers": {"ch1": 5, "ch2": 1}, "envs": ["ch1", "ch2"], "reason": "x"})),
            content_response(json.dumps({"solvers": {"ch1": 5, "ch2": 1}, "envs": ["ch1", "ch2"], "reason": "x"})),
        ]
    )
    dispatcher, _events, allocator, env = make_dispatcher(tmp_path, graph_client, model)
    _text, state, solved = dispatcher.build_state()
    assert solved == {"ch1"}
    assert state["challenges"][0]["solved"] is True
    payload = dispatcher.tick()
    assert payload is not None
    assert allocator.reconciled[0][1] == {"ch1"}
    env.max_online = 1
    dispatcher.tick()
    assert env.reconciled[-1] == ["ch1"]


def test_dispatcher_start_stop_thread(tmp_path: Path, graph_client: GraphClient) -> None:
    model = StubModel(
        [content_response(json.dumps({"solvers": {"ch1": 0, "ch2": 0}, "envs": [], "reason": "idle"}))] * 100
    )
    dispatcher, _events, allocator, _env = make_dispatcher(tmp_path, graph_client, model)
    dispatcher.start()
    deadline = time.time() + 2
    while time.time() < deadline and len(allocator.reconciled) < 2:
        time.sleep(0.005)
    dispatcher.stop()
    assert len(allocator.reconciled) >= 2


def test_dispatcher_enqueue_error_in_loop(tmp_path: Path, graph_client: GraphClient) -> None:
    class BoomModel:
        def chat(self, *_args, **_kwargs):
            raise RuntimeError("unexpected")

    challenges = [ChallengeMeta.from_payload({"unique_code": "ch1", "title": "T"})]
    events: list = []
    dispatcher = Dispatcher(
        config=DispatcherConfig(interval_s=0.01, model_timeout_s=1.0),
        challenges=challenges,
        graph=graph_client,
        model_client=BoomModel(),  # type: ignore[arg-type]
        probe=StubProbe(),
        allocator=StubAllocator(),
        env_controller=StubEnvController(),
        run_started_at=1000.0,
        deadline=2000.0,
        runlog=lambda name, payload: events.append((name, payload)),
        dispatcher_json_path=None,
        clock=lambda: 1000.0,
        log=lambda _m: None,
    )
    dispatcher.start()
    deadline = time.time() + 2
    while time.time() < deadline and not any(e[0] == "dispatcher_error" for e in events):
        time.sleep(0.005)
    dispatcher.stop()
    assert any(e[0] == "dispatcher_error" for e in events)
