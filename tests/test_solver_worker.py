import json
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from arena.config import ConfigError, SolverConfig
from arena.gateway import ModelError
from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import ConflictError, GraphStore
from arena.platform.base import SubmitResult
from arena.solver.runtime_config import SolverRuntimeConfig
from arena.solver.tasks import execute_task
from arena.solver.tools import SolverTools
from arena.solver.worker import SolverWorker


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def tc(name: str, args: dict, request_id: str = "call_1") -> dict:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": request_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
            }
        ]
    }


def tcs(*calls: tuple[str, dict]) -> dict:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call_{index}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for index, (name, args) in enumerate(calls)
                    ],
                }
            }
        ]
    }


def txt(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


class ScriptedModel:
    def __init__(self, items, clock: FakeClock | None = None, advance: float = 0.0) -> None:
        self.items = list(items)
        self.calls: list[dict] = []
        self.clock = clock
        self.advance = advance

    def chat(self, messages, *, tools=None, tool_choice=None, max_tokens=None, temperature=None, timeout_s=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools, "timeout_s": timeout_s})
        if self.clock is not None:
            self.clock.advance(self.advance)
        item = self.items.pop(0) if self.items else txt("nothing more")
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(messages)
        return item


class FakePlatform:
    def __init__(self, correct: bool = True) -> None:
        self.correct = correct
        self.calls: list[tuple[str, str]] = []

    def submit_flag(self, code: str, flag: str) -> SubmitResult:
        self.calls.append((code, flag))
        return SubmitResult(correct=self.correct, message="ok", total_flag_count=1)

    def challenge_completed(self, code: str) -> bool:
        return self.correct


@pytest.fixture()
def graph_env(tmp_path: Path):
    store = GraphStore(":memory:", intent_timeout=30, reason_timeout=30)
    server = GraphServer(store)
    client = GraphClient(server.start())
    client.create_project("ch1", "Challenge", "origin text", "goal text")
    client.add_hint("ch1", "hint", "dev")
    yield client
    server.stop()
    store.close()


def make_cfg(
    tmp_path: Path, client: GraphClient, *, deadline: float | None = None, **task_overrides
) -> SolverRuntimeConfig:
    task = SolverConfig(
        bootstrap_timeout_s=task_overrides.get("bootstrap_timeout_s", 5.0),
        explore_timeout_s=task_overrides.get("explore_timeout_s", 5.0),
        reason_timeout_s=task_overrides.get("reason_timeout_s", 5.0),
        wrap_timeout_s=task_overrides.get("wrap_timeout_s", 2.0),
        heartbeat_interval_s=task_overrides.get("heartbeat_interval_s", 0.2),
        max_turns=task_overrides.get("max_turns", 5),
        bash_auto_bg_s=0.1,
        bash_max_timeout_s=1.0,
        idle_backoff_s=0.01,
        jobs_limit=2,
    )
    return SolverRuntimeConfig(
        challenge="ch1",
        worker_id="w1",
        lane=0,
        workdir=tmp_path,
        graph_url=client.base_url,
        gateway_url="http://127.0.0.1:1/v1",
        model_name="test-model",
        platform_proxy_url="http://127.0.0.1:1",
        attempt_deadline=deadline if deadline is not None else time.time() + 3600.0,
        task=task,
    )


def test_runtime_config_from_env(tmp_path: Path) -> None:
    env = {
        "ARENA_GRAPH_URL": "http://127.0.0.1:1",
        "ARENA_GATEWAY_URL": "http://127.0.0.1:2/v1",
        "ARENA_MODEL_NAME": "m",
        "ARENA_PLATFORM_PROXY_URL": "http://127.0.0.1:3",
        "ARENA_ATTEMPT_DEADLINE": "1234.5",
        "ARENA_BOOTSTRAP_TIMEOUT_S": "10",
        "ARENA_MAX_TURNS": "7",
    }
    cfg = SolverRuntimeConfig.from_env(env, challenge="c", worker_id="w", lane=2, workdir=tmp_path)
    assert cfg.task.bootstrap_timeout_s == 10.0
    assert cfg.task.max_turns == 7
    assert cfg.attempt_deadline == 1234.5
    assert cfg.lane == 2
    with pytest.raises(ConfigError):
        SolverRuntimeConfig.from_env({}, challenge="c", worker_id="w", lane=0, workdir=tmp_path)
    bad = dict(env)
    bad["ARENA_MAX_TURNS"] = "abc"
    with pytest.raises(ConfigError):
        SolverRuntimeConfig.from_env(bad, challenge="c", worker_id="w", lane=0, workdir=tmp_path)
    bad2 = dict(env)
    bad2["ARENA_BOOTSTRAP_TIMEOUT_S"] = "abc"
    with pytest.raises(ConfigError):
        SolverRuntimeConfig.from_env(bad2, challenge="c", worker_id="w", lane=0, workdir=tmp_path)


def test_worker_full_flow(tmp_path: Path, graph_env: GraphClient) -> None:
    model = ScriptedModel(
        [
            tcs(
                ("write_file", {"path": "notes.txt", "content": "hello"}),
                ("conclude_fact", {"description": "initial fact f1"}),
            ),
            tc("declare_intent", {"from_facts": ["f001"], "description": "explore direction"}),
            tc("conclude_fact", {"description": "explore conclusion f2"}),
            tc("complete_project", {"from_facts": ["f001", "f002"], "description": "goal satisfied"}),
        ]
    )
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(cfg, model_client=model, platform=FakePlatform(), log=lambda _m: None)
    status = worker.run()
    assert status == "completed"
    detail = graph_env.get_project("ch1")
    assert detail["project"]["status"] == "completed"
    assert [f["id"] for f in detail["facts"]] == ["origin", "goal", "f001", "f002"]
    assert len(model.calls) == 4
    first_prompt = model.calls[0]["messages"][1]["content"]
    assert "bootstrap" in first_prompt and "origin text" in first_prompt and "goal text" in first_prompt
    assert (cfg.workdir / "notes.txt").read_text(encoding="utf-8") == "hello"
    assert "explore" in model.calls[2]["messages"][1]["content"]
    assert "reason" in model.calls[1]["messages"][1]["content"]
    completed = [(i["description"], i["to"]) for i in detail["intents"]]
    assert ("goal satisfied", "goal") in completed


def test_worker_bootstrap_with_submit_flag(tmp_path: Path, graph_env: GraphClient) -> None:
    platform = FakePlatform(correct=True)
    model = ScriptedModel(
        [
            tc("submit_flag", {"flag": "flag{good}"}),
            tc(
                "conclude_fact",
                {
                    "description": "flag accepted by platform",
                    "complete_from": ["f001"],
                    "complete_description": "flag verified",
                },
            ),
        ]
    )
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(cfg, model_client=model, platform=platform, log=lambda _m: None)
    assert worker.step() == "worked"
    assert platform.calls == [("ch1", "flag{good}")]
    assert graph_env.get_project("ch1")["project"]["status"] == "completed"
    assert worker.step() == "completed"


def test_worker_bootstrap_conflict_returns_idle(tmp_path: Path, graph_env: GraphClient) -> None:
    graph_env.heartbeat_intent("ch1", "i001", "other-worker")
    model = ScriptedModel([])
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(cfg, model_client=model, platform=FakePlatform(), log=lambda _m: None)
    assert worker.step() == "idle"
    assert model.calls == []


def test_worker_reason_lease_conflict_returns_idle(tmp_path: Path, graph_env: GraphClient) -> None:
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    graph_env.conclude_intent("ch1", "i001", "w1", "fact")
    graph_env.claim_reason("ch1", "other", "trigger")
    model = ScriptedModel([])
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(cfg, model_client=model, platform=FakePlatform(), log=lambda _m: None)
    assert worker.step() == "idle"
    assert model.calls == []


def test_worker_reason_noop_releases_lease(tmp_path: Path, graph_env: GraphClient) -> None:
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    graph_env.conclude_intent("ch1", "i001", "w1", "fact")
    graph_env.create_intent("ch1", ["f001"], "working direction", "w2", worker="w2")
    model = ScriptedModel([tc("noop", {})])
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(cfg, model_client=model, platform=FakePlatform(), log=lambda _m: None)
    assert worker.step() == "worked"
    assert graph_env.get_project("ch1")["project"]["reason"] is None
    reason_prompt = model.calls[0]["messages"][1]["content"]
    assert "working direction" in reason_prompt
    assert "f001" in reason_prompt
    assert "# 图摘要" in reason_prompt


def test_worker_claim_conflict_falls_back_to_reason(tmp_path: Path, graph_env: GraphClient) -> None:
    detail = graph_env.get_project("ch1")
    detail["project"]["status"] = "active"
    detail["facts"] = [
        {"id": "origin", "description": "O"},
        {"id": "goal", "description": "G"},
        {"id": "f001", "description": "F"},
    ]
    detail["intents"] = [
        {
            "id": "i002",
            "from": ["f001"],
            "to": None,
            "description": "d",
            "creator": "c",
            "worker": None,
            "status": "unclaimed",
        }
    ]
    detail["hints"] = []

    class StubGraph:
        def get_project(self, _code: str) -> dict:
            return json.loads(json.dumps(detail))

        def heartbeat_intent(self, *_args) -> dict:
            raise ConflictError("busy")

        def claim_reason(self, _code: str, _worker: str, _trigger: str) -> dict:
            return {"reason": {"worker": "w1"}}

        def export(self, _code: str, _fmt: str = "yaml") -> str:
            return "graph: yaml"

        def release_reason(self, _code: str, _worker: str) -> dict:
            return {"reason": None}

        def create_intent(self, *args, **kwargs) -> dict:
            return {}

    model = ScriptedModel([tc("noop", {})])
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(cfg, graph=StubGraph(), model_client=model, platform=FakePlatform(), log=lambda _m: None)
    assert worker.step() == "worked"
    assert "reason" in model.calls[0]["messages"][1]["content"]


def test_worker_initial_missing_bootstrap_creates_it(tmp_path: Path, graph_env: GraphClient) -> None:
    store = GraphStore(":memory:", intent_timeout=30, reason_timeout=30)
    server = GraphServer(store)
    client = GraphClient(server.start())
    try:
        client.create_project("ch1", "Challenge", "O", "G")

        class StubGraph:
            def __init__(self) -> None:
                self.created = False

            def get_project(self, _code: str) -> dict:
                detail = client.get_project("ch1")
                if not self.created:
                    detail["intents"] = []
                return detail

            def create_intent(self, *args, **kwargs) -> dict:
                self.created = True
                return {}

        stub = StubGraph()
        cfg = make_cfg(tmp_path / "work", client)
        worker = SolverWorker(
            cfg, graph=stub, model_client=ScriptedModel([]), platform=FakePlatform(), log=lambda _m: None
        )
        assert worker.step() == "idle"
        assert stub.created is True
    finally:
        server.stop()
        store.close()


def test_worker_lifecycle_states(tmp_path: Path, graph_env: GraphClient) -> None:
    cfg = make_cfg(tmp_path / "work", graph_env, deadline=1.0)
    clock = FakeClock(now=10.0)
    worker = SolverWorker(
        cfg, graph=graph_env, model_client=ScriptedModel([]), platform=FakePlatform(), clock=clock, log=lambda _m: None
    )
    assert worker.run() == "deadline"
    stop = threading.Event()
    stop.set()
    cfg2 = make_cfg(tmp_path / "work", graph_env)
    worker2 = SolverWorker(
        cfg2,
        graph=graph_env,
        model_client=ScriptedModel([]),
        platform=FakePlatform(),
        stop_event=stop,
        log=lambda _m: None,
    )
    assert worker2.run() == "stopped"
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    graph_env.conclude_intent("ch1", "i001", "w1", "f")
    graph_env.complete_project("ch1", ["f001"], "done", "w1")
    worker3 = SolverWorker(
        make_cfg(tmp_path / "work", graph_env),
        graph=graph_env,
        model_client=ScriptedModel([]),
        platform=FakePlatform(),
        log=lambda _m: None,
    )
    assert worker3.run() == "completed"


def test_worker_graph_error_is_handled(tmp_path: Path, graph_env: GraphClient) -> None:
    class BrokenGraph:
        def get_project(self, _code: str) -> dict:
            raise ConflictError("broken")

    worker = SolverWorker(
        make_cfg(tmp_path / "work", graph_env),
        graph=BrokenGraph(),
        model_client=ScriptedModel([]),
        platform=FakePlatform(),
        log=lambda _m: None,
    )
    assert worker.step() == "idle"


def test_wrap_up_release_when_model_never_concludes(tmp_path: Path, graph_env: GraphClient) -> None:
    clock = FakeClock()
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    model = ScriptedModel([txt("thinking"), txt("no tool")], clock=clock, advance=1.0)
    cfg = make_cfg(tmp_path / "work", graph_env)
    task = replace(cfg.task, bootstrap_timeout_s=0.5, wrap_timeout_s=0.5)
    worker = SolverWorker(
        replace(cfg, task=task),
        graph=graph_env,
        model_client=model,
        platform=FakePlatform(),
        clock=clock,
        log=lambda _m: None,
    )
    outcome = worker._execute("bootstrap", "i001", "prompt")
    assert outcome.action == "release"
    assert outcome.error == "wrap_fallback"
    assert graph_env.get_project("ch1")["intents"][0]["worker"] is None


def test_wrap_up_success(tmp_path: Path, graph_env: GraphClient) -> None:
    clock = FakeClock()
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    model = ScriptedModel(
        [txt("thinking"), tc("conclude_fact", {"description": "summary fact"})], clock=clock, advance=1.0
    )
    cfg = make_cfg(tmp_path / "work", graph_env)
    task = replace(cfg.task, bootstrap_timeout_s=0.5, wrap_timeout_s=5.0)
    worker = SolverWorker(
        replace(cfg, task=task),
        graph=graph_env,
        model_client=model,
        platform=FakePlatform(),
        clock=clock,
        log=lambda _m: None,
    )
    outcome = worker._execute("bootstrap", "i001", "prompt")
    assert outcome.action == "conclude"
    assert graph_env.get_project("ch1")["facts"][-1]["description"] == "summary fact"


def test_stop_event_releases_intent(tmp_path: Path, graph_env: GraphClient) -> None:
    stop = threading.Event()
    graph_env.heartbeat_intent("ch1", "i001", "w1")

    def stop_during_call(_messages):
        stop.set()
        return txt("interrupted")

    model = ScriptedModel([stop_during_call])
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(
        cfg, graph=graph_env, model_client=model, platform=FakePlatform(), stop_event=stop, log=lambda _m: None
    )
    outcome = worker._execute("bootstrap", "i001", "prompt")
    assert outcome.error == "stopped"
    assert graph_env.get_project("ch1")["intents"][0]["worker"] is None


def test_model_errors_and_invalid_tool_arguments(tmp_path: Path, graph_env: GraphClient) -> None:
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    cfg = make_cfg(tmp_path / "work", graph_env)
    tools = SolverTools(
        workdir=tmp_path,
        challenge="ch1",
        worker_id="w1",
        graph=graph_env,
        platform=FakePlatform(),
        intent_id="i001",
        task_kind="bootstrap",
        config=cfg.task,
    )
    bad_args = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "not json"}},
                        {"id": "c2", "type": "function", "function": {"name": "bash", "arguments": "[]"}},
                    ],
                }
            }
        ]
    }
    empty = {"choices": []}
    model = ScriptedModel(
        [ModelError("temporary failure"), empty, bad_args, tc("conclude_fact", {"description": "final fact"})]
    )
    messages = [{"role": "user", "content": "go"}]
    outcome = execute_task(
        task_kind="bootstrap",
        messages=messages,
        model_client=model,
        tools=tools,
        timeout_s=5.0,
        wrap_timeout_s=2.0,
        max_turns=10,
        model_timeout_s=5.0,
    )
    assert outcome.action == "conclude"
    tool_messages = [m for m in messages if m["role"] == "tool"]
    assert any("invalid arguments" in m["content"] for m in tool_messages)
    tools.close()


def test_reason_timeout_releases_lease(tmp_path: Path, graph_env: GraphClient) -> None:
    clock = FakeClock()
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    graph_env.conclude_intent("ch1", "i001", "w1", "fact")
    graph_env.claim_reason("ch1", "w1", "no_unclaimed_intents")
    model = ScriptedModel([txt("thinking")], clock=clock, advance=1.0)
    cfg = make_cfg(tmp_path / "work", graph_env)
    task = replace(cfg.task, reason_timeout_s=0.5)
    worker = SolverWorker(
        replace(cfg, task=task),
        graph=graph_env,
        model_client=model,
        platform=FakePlatform(),
        clock=clock,
        log=lambda _m: None,
    )
    outcome = worker._execute("reason", None, "reason prompt")
    assert outcome.error == "wrap_fallback"
    assert outcome.action == "noop"
    assert graph_env.get_project("ch1")["project"]["reason"] is None


def test_execute_task_nudge_limit(tmp_path: Path, graph_env: GraphClient) -> None:
    clock = FakeClock()
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    cfg = make_cfg(tmp_path / "work", graph_env)
    tools = SolverTools(
        workdir=tmp_path,
        challenge="ch1",
        worker_id="w1",
        graph=graph_env,
        platform=FakePlatform(),
        intent_id="i001",
        task_kind="bootstrap",
        config=cfg.task,
    )
    model = ScriptedModel([txt("a"), txt("b"), txt("c"), txt("d"), txt("wrap"), tc("release_intent", {"reason": "x"})])
    messages = [{"role": "user", "content": "go"}]
    outcome = execute_task(
        task_kind="bootstrap",
        messages=messages,
        model_client=model,
        tools=tools,
        timeout_s=10.0,
        wrap_timeout_s=5.0,
        max_turns=20,
        model_timeout_s=5.0,
        clock=clock,
    )
    assert outcome.action == "release"
    tools.close()


def test_reason_graph_summary_truncates_long_facts(tmp_path: Path, graph_env: GraphClient) -> None:
    graph_env.heartbeat_intent("ch1", "i001", "w1")
    graph_env.conclude_intent("ch1", "i001", "w1", "A" * 800)
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(cfg, model_client=ScriptedModel([]), platform=FakePlatform(), log=lambda _m: None)
    detail = graph_env.get_project("ch1")
    summary = worker._reason_graph_summary(detail)
    assert "…" in summary and len(summary) < 1000
    assert "f001" in summary


def test_bootstrap_wrong_flag_records_rejection_and_keeps_active(tmp_path: Path, graph_env: GraphClient) -> None:
    platform = FakePlatform(correct=False)
    model = ScriptedModel(
        [
            tc("submit_flag", {"flag": "rwctf{wrong}"}),
            tc("conclude_fact", {"description": "flag rwctf{wrong} rejected by platform; continue"}),
        ]
    )
    cfg = make_cfg(tmp_path / "work", graph_env)
    worker = SolverWorker(cfg, model_client=model, platform=platform, log=lambda _m: None)
    assert worker.step() == "worked"
    detail = graph_env.get_project("ch1")
    assert detail["project"]["status"] == "active"
    assert "rejected" in detail["facts"][-1]["description"]
