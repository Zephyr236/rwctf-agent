import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from arena.config import DispatcherConfig
from arena.dispatcher.llm import decide, parse_allocation
from arena.dispatcher.loop import Dispatcher
from arena.dispatcher.state import render_state
from arena.gateway import ModelError
from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import GraphError, GraphStore
from arena.platform.base import ChallengeMeta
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
    # 在线题数超过并发上限时 envs 必须被截断到 max_envs。
    clamped = parse_allocation(
        json.dumps({"solvers": {"ch1": 1, "ch3": 1}, "envs": ["ch1", "ch3"], "reason": "x"}),
        codes=["ch1", "ch3"],
        online_codes=["ch1", "ch3"],
        max_envs=1,
    )
    assert clamped["envs"] == ["ch1"]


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
            "resources": {
                "available_mb": 100.0,
                "total_mb": 200.0,
                "swap_total_mb": 2048.0,
                "swap_used_mb": 512.0,
                "oom_kills": 1,
                "cpu_count": 2,
                "load1": 0.5,
                "source": "host",
            },
            "memory_gate": {
                "reserve_mb": 256.0,
                "per_solver_mb": 64.0,
                "max_new_solvers": 12,
            },
            "solvers": {"count": 1, "processes": [{"worker_id": "w1", "challenge": "ch1", "rss_mb": 10.0}]},
            "time": {"elapsed_s": 10.0, "remaining_s": 20.0},
            "gateway": {
                "max_concurrency": 4,
                "stats": {"in_flight": 1, "waiting": 2, "requests": 3, "completed": 2, "errors": 0, "retries": 1},
            },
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
    assert "Swap: 已用 512.0 MB / 共 2048.0 MB" in text
    assert "容器 OOM 次数: 1" in text
    assert "内存安全阀: 预留 256.0 MB, 每 solver 估算 64.0 MB" in text
    assert "最多还可新增约 12 个 solver" in text
    assert "模型网关: 硬上限 4" in text and "在途 1, 排队 2" in text
    assert "图: 初始态=否, facts=3, 未认领 intent=1, 进行中 intent=0, hints=1" in text
    assert "[ch2] U · 离线" in text and "已解出" in text
    from arena.dispatcher.state import _fmt_seconds

    assert _fmt_seconds(None) == "-"
    minimal = render_state({"resources": None, "solvers": None, "time": None, "challenges": None})
    assert "可用内存: ? MB" in minimal


# ---------------------------------------------------------------- dispatcher loop


class StubAllocator:
    def __init__(self) -> None:
        self.reconciled: list[tuple[dict, set]] = []
        self.stats_list: list[dict] = []
        self.counts: dict[str, int] = {}

    def memory_view(self) -> dict:
        return {
            "total_mb": 1000.0,
            "available_mb": 500.0,
            "reserve_mb": 256.0,
            "per_solver_mb": 64.0,
            "max_new_solvers": 3,
        }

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

    def health(self) -> dict:
        return {
            "status": "ok",
            "max_concurrency": 4,
            "stats": {"in_flight": 1, "waiting": 2, "requests": 3, "completed": 2, "errors": 0, "retries": 1},
        }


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
    solved_provider=None,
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
    if solved_provider is None:

        def solved_provider() -> set[str]:
            found: set[str] = set()
            for challenge in challenges:
                try:
                    if client.get_project(challenge.code)["project"]["status"] == "completed":
                        found.add(challenge.code)
                except GraphError:
                    continue
            return found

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
        solved_provider=solved_provider,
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
    assert (tmp_path / "env-state.json").exists()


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
    assert len(env.reconciled) == 5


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


def test_dispatcher_sticky_envs_protects_working_challenges(tmp_path: Path, graph_client: GraphClient) -> None:
    model = StubModel([])
    dispatcher, _events, _allocator, env = make_dispatcher(tmp_path, graph_client, model)
    dispatcher.last_allocation = {"solvers": {"ch1": 1}, "envs": ["ch1"], "reason": "old"}
    state = {
        "challenges": [
            {"code": "ch1", "online": True, "solver_count": 1, "graph": {"working_intents": 1}},
            {"code": "ch2", "online": True, "solver_count": 1, "graph": {"working_intents": 0}},
        ]
    }
    assert dispatcher._sticky_envs(["ch2"], state, set()) == ["ch1", "ch2"]
    env.max_online = 1
    assert dispatcher._sticky_envs(["ch2"], state, set()) == ["ch1"]
    assert dispatcher._sticky_envs(["ch2"], state, {"ch1"}) == ["ch2"]
    state["challenges"][0]["graph"]["working_intents"] = 0
    assert dispatcher._sticky_envs(["ch2"], state, set()) == ["ch2"]
    env.max_online = 2
    state["challenges"][0]["graph"]["reason_active"] = True
    assert dispatcher._sticky_envs(["ch2"], state, set()) == ["ch1", "ch2"]
    state["challenges"][0]["graph"]["reason_active"] = False
    state["challenges"][0]["graph"]["recent_concluded"] = 2
    assert dispatcher._sticky_envs(["ch2"], state, set()) == ["ch1", "ch2"]
    state["challenges"][0]["graph"]["recent_concluded"] = 0
    state["challenges"][0]["graph"]["unclaimed_intents"] = 1
    assert dispatcher._sticky_envs(["ch2"], state, set()) == ["ch1", "ch2"]
    # 没有实际 solver（当前与拟分配都为 0）：不再锁住环境，避免阻塞题白占槽位。
    state["challenges"][0]["solver_count"] = 0
    assert dispatcher._sticky_envs(["ch2"], state, set(), {"ch1": 0, "ch2": 1}) == ["ch2"]


def test_dispatcher_solved_provider_and_gateway_metrics(tmp_path: Path, graph_client: GraphClient) -> None:
    model = StubModel(
        [
            content_response(json.dumps({"solvers": {"ch1": 1, "ch2": 1}, "envs": ["ch1"], "reason": "go"})),
        ]
    )
    dispatcher, events, allocator, _env = make_dispatcher(
        tmp_path, graph_client, model, solved_provider=lambda: {"ch2"}
    )
    text, state, solved = dispatcher.build_state()
    assert solved == {"ch2"}
    assert state["challenges"][1]["solved"] is True
    assert state["challenges"][0]["solved"] is False
    assert state["gateway"]["max_concurrency"] == 4
    assert "模型网关: 硬上限 4" in text
    payload = dispatcher.tick()
    assert payload is not None
    assert allocator.reconciled[0][1] == {"ch2"}
    assert any(name == "dispatcher_decision" for name, _ in events)


def test_dispatcher_tick_emits_sticky_event(tmp_path: Path, graph_client: GraphClient) -> None:
    graph_client.heartbeat_intent("ch1", "i001", "w1")
    model = StubModel(
        [content_response(json.dumps({"solvers": {"ch1": 1, "ch2": 0}, "envs": ["ch2"], "reason": "swap"}))]
    )
    dispatcher, events, _allocator, env = make_dispatcher(tmp_path, graph_client, model)
    dispatcher.challenges[1] = replace(dispatcher.challenges[1], online=True)
    dispatcher.last_allocation = {"solvers": {"ch1": 1, "ch2": 0}, "envs": ["ch1"], "reason": "old"}
    dispatcher.tick()
    assert env.reconciled[-1] == ["ch1", "ch2"]
    assert any(name == "env_sticky_kept" for name, _ in events)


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
