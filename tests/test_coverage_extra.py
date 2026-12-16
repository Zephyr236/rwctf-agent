import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from arena.config import ConfigError, DispatcherConfig, Limits, ModelConfig, SolverConfig
from arena.gateway import ModelError
from arena.graph.client import GraphClient
from arena.graph.export import to_yaml
from arena.graph.server import GraphServer
from arena.graph.store import GraphError, GraphStore
from arena.platform.base import PlatformError, SubmitResult
from arena.solver import worker as worker_module
from arena.solver.runtime_config import SolverRuntimeConfig
from arena.solver.tasks import Heartbeat, _extract_message, _run_tool_calls, execute_task
from arena.solver.tools import SolverTools, ToolError, _Job
from arena.solver.worker import SolverWorker


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def tc(name: str, args: dict) -> dict:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                    ],
                }
            }
        ]
    }


def txt(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


class ScriptedModel:
    def __init__(self, items, clock: FakeClock | None = None) -> None:
        self.items = list(items)
        self.calls = 0
        self.clock = clock

    def chat(self, messages, *, tools=None, tool_choice=None, timeout_s=None, **_kwargs):
        self.calls += 1
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(messages)
        return item


class FakePlatform:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    def submit_flag(self, code: str, flag: str) -> SubmitResult:
        self.calls.append((code, flag))
        if self.fail:
            raise PlatformError("submit down")
        return SubmitResult(correct=False, message="wrong", total_flag_count=1)

    def challenge_completed(self, code: str) -> bool:
        return True


@pytest.fixture()
def graph():
    store = GraphStore(":memory:", intent_timeout=30, reason_timeout=30)
    server = GraphServer(store)
    client = GraphClient(server.start())
    client.create_project("ch1", "Challenge", "origin text", "goal text")
    yield client
    server.stop()
    store.close()


def make_cfg(tmp_path: Path, client: GraphClient, **task_overrides) -> SolverRuntimeConfig:
    base_task = SolverConfig(
        bootstrap_timeout_s=5.0,
        explore_timeout_s=5.0,
        reason_timeout_s=5.0,
        wrap_timeout_s=2.0,
        heartbeat_interval_s=0.02,
        max_turns=5,
        bash_auto_bg_s=0.1,
        bash_max_timeout_s=1.0,
        idle_backoff_s=0.01,
        jobs_limit=2,
    )
    task = SolverConfig(**{**base_task.__dict__, **task_overrides})
    return SolverRuntimeConfig(
        challenge="ch1",
        worker_id="w1",
        lane=0,
        workdir=tmp_path,
        graph_url=client.base_url,
        gateway_url="http://127.0.0.1:1/v1",
        model_name="m",
        platform_proxy_url="http://127.0.0.1:1",
        attempt_deadline=time.time() + 3600.0,
        task=task,
    )


def make_tools(
    tmp_path: Path, graph: GraphClient, *, task_kind: str = "bootstrap", intent_id: str | None = "i001", platform=None
) -> SolverTools:
    return SolverTools(
        workdir=tmp_path,
        challenge="ch1",
        worker_id="w1",
        graph=graph,
        platform=platform if platform is not None else FakePlatform(),
        intent_id=intent_id if task_kind != "reason" else None,
        task_kind=task_kind,
        config=SolverConfig(bash_auto_bg_s=0.1, bash_max_timeout_s=0.5, jobs_limit=2),
    )


def test_worker_main_deadline(monkeypatch, tmp_path: Path, graph: GraphClient) -> None:
    env = {
        "ARENA_GRAPH_URL": graph.base_url,
        "ARENA_GATEWAY_URL": "http://127.0.0.1:1/v1",
        "ARENA_MODEL_NAME": "m",
        "ARENA_PLATFORM_PROXY_URL": "http://127.0.0.1:1",
        "ARENA_ATTEMPT_DEADLINE": str(time.time() - 10),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert (
        worker_module.main(["--challenge", "ch1", "--lane", "0", "--worker-id", "wmain", "--workdir", str(tmp_path)])
        == 0
    )
    detail = graph.get_project("ch1")
    assert [fact["id"] for fact in detail["facts"]] == ["origin", "goal"]
    bootstrap = next(item for item in detail["intents"] if item["id"] == "i001")
    assert bootstrap["worker"] is None
    assert bootstrap["to"] is None


def test_worker_graph_export_errors_release(tmp_path: Path, graph: GraphClient) -> None:
    client = graph

    class ExportFailGraph:
        def get_project(self, code: str):
            return client.get_project(code)

        def export(self, *_args, **_kwargs):
            raise GraphError("export broken")

        def release_intent(self, code: str, intent_id: str, worker: str):
            return client.release_intent(code, intent_id, worker)

        def release_reason(self, code: str, worker: str):
            return client.release_reason(code, worker)

    cfg = make_cfg(tmp_path, client)
    worker = SolverWorker(
        cfg, graph=ExportFailGraph(), model_client=ScriptedModel([]), platform=FakePlatform(), log=lambda _m: None
    )
    detail = client.get_project("ch1")
    client.heartbeat_intent("ch1", "i001", "w1")
    worker._run_bootstrap("i001", detail)
    assert client.get_project("ch1")["intents"][0]["worker"] is None
    intent = client.create_intent("ch1", ["origin"], "direction", "w1", worker="w1")
    worker._run_explore(intent["id"], "direction")
    released = next(item for item in client.get_project("ch1")["intents"] if item["id"] == intent["id"])
    assert released["worker"] is None
    client.claim_reason("ch1", "w1", "trigger")
    worker._run_reason(detail)
    assert client.get_project("ch1")["project"]["reason"] is None


def test_worker_bootstrap_concluded_returns_idle(tmp_path: Path, graph: GraphClient) -> None:
    detail = graph.get_project("ch1")
    detail["intents"] = [
        {
            "id": "i001",
            "description": "bootstrap",
            "creator": "dispatcher.bootstrap",
            "to": "f999",
            "worker": "w1",
            "status": "concluded",
        }
    ]

    class StubGraph:
        def get_project(self, _code: str):
            return detail

    cfg = make_cfg(tmp_path, graph)
    worker = SolverWorker(
        cfg, graph=StubGraph(), model_client=ScriptedModel([]), platform=FakePlatform(), log=lambda _m: None
    )
    assert worker.step() == "idle"


def test_worker_heartbeat_during_slow_model(tmp_path: Path, graph: GraphClient, monkeypatch) -> None:
    beats: list[int] = []
    original_heartbeat = graph.heartbeat_intent

    def counted_heartbeat(code: str, intent_id: str, worker: str):
        beats.append(1)
        return original_heartbeat(code, intent_id, worker)

    monkeypatch.setattr(graph, "heartbeat_intent", counted_heartbeat)

    def slow(_messages):
        time.sleep(0.08)
        return tc("conclude_fact", {"description": "fact"})

    cfg = make_cfg(tmp_path, graph, heartbeat_interval_s=0.02)
    worker = SolverWorker(
        cfg, graph=graph, model_client=ScriptedModel([slow]), platform=FakePlatform(), log=lambda _m: None
    )
    assert worker.step() == "worked"
    assert graph.get_project("ch1")["facts"][-1]["description"] == "fact"
    assert len(beats) >= 2


def test_worker_run_idle_wait_then_stop(tmp_path: Path, graph: GraphClient) -> None:
    graph.heartbeat_intent("ch1", "i001", "other")
    stop = threading.Event()

    def stop_later() -> None:
        time.sleep(0.05)
        stop.set()

    thread = threading.Thread(target=stop_later)
    thread.start()
    worker = SolverWorker(
        make_cfg(tmp_path, graph),
        graph=graph,
        model_client=ScriptedModel([]),
        platform=FakePlatform(),
        stop_event=stop,
        log=lambda _m: None,
    )
    assert worker.run() == "stopped"
    thread.join()


def test_heartbeat_exception_is_swallowed() -> None:
    calls: list[int] = []

    def fn() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    beat = Heartbeat(fn, 0.02)
    beat.start()
    deadline = time.time() + 2
    while time.time() < deadline and len(calls) < 2:
        time.sleep(0.01)
    beat.stop()
    assert len(calls) >= 2
    beat.stop()


def test_task_helpers_and_tool_call_errors(tmp_path: Path, graph: GraphClient) -> None:
    assert _extract_message("not a dict") is None
    assert _extract_message({"choices": [1]}) is None
    assert _extract_message({"choices": [{"message": {"role": "assistant"}}]}) == {"role": "assistant"}
    tools = make_tools(tmp_path, graph)
    messages: list[dict] = []
    calls = [
        "not-a-dict",
        {"id": "c1", "function": {"name": "bash", "arguments": {"command": "echo hi"}}},
        {"id": "c2", "function": {"name": "bash", "arguments": ""}},
        {"id": "c3", "function": {"name": "no_such_tool", "arguments": "{}"}},
    ]
    assert _run_tool_calls(tools, calls, messages) is False
    assert len(messages) == 3
    assert "hi" in messages[0]["content"]
    assert '"error"' in messages[1]["content"]
    assert "invalid arguments for bash" in messages[1]["content"]
    assert "tool not allowed in bootstrap: no_such_tool" in messages[2]["content"]
    tools.close()


def test_wrap_up_model_error_and_none_message(tmp_path: Path, graph: GraphClient) -> None:
    clock = FakeClock()
    graph.heartbeat_intent("ch1", "i001", "w1")

    def advance(messages):
        clock.advance(10.0)
        return txt("thinking")

    tools = make_tools(tmp_path / "w1", graph)
    messages = [{"role": "user", "content": "go"}]
    logs: list[str] = []
    model = ScriptedModel([advance, ModelError("wrap model down")])
    outcome = execute_task(
        task_kind="bootstrap",
        messages=messages,
        model_client=model,
        tools=tools,
        timeout_s=0.5,
        wrap_timeout_s=2.0,
        max_turns=5,
        model_timeout_s=5.0,
        clock=clock,
        log=logs.append,
    )
    assert outcome.action == "release" and outcome.error == "wrap_fallback"
    assert any("wrap-up model error" in line for line in logs)
    tools.close()

    graph.heartbeat_intent("ch1", "i001", "w1")
    clock2 = FakeClock()
    tools2 = make_tools(tmp_path / "w2", graph)

    def advance2(messages):
        clock2.advance(10.0)
        return txt("thinking")

    messages2 = [{"role": "user", "content": "go"}]
    model2 = ScriptedModel([advance2, {"choices": []}])
    outcome2 = execute_task(
        task_kind="bootstrap",
        messages=messages2,
        model_client=model2,
        tools=tools2,
        timeout_s=0.5,
        wrap_timeout_s=2.0,
        max_turns=5,
        model_timeout_s=5.0,
        clock=clock2,
    )
    assert outcome2.action == "release" and outcome2.error == "wrap_fallback"
    tools2.close()


def test_wrap_up_stop_and_double_nudge(tmp_path: Path, graph: GraphClient) -> None:
    graph.heartbeat_intent("ch1", "i001", "w1")
    clock = FakeClock()
    stop = threading.Event()

    def advance(messages):
        clock.advance(10.0)
        return txt("thinking")

    def stop_now(messages):
        stop.set()
        return txt("wrapping")

    tools = make_tools(tmp_path / "w1", graph)
    outcome = execute_task(
        task_kind="bootstrap",
        messages=[{"role": "user", "content": "go"}],
        model_client=ScriptedModel([advance, stop_now]),
        tools=tools,
        timeout_s=0.5,
        wrap_timeout_s=5.0,
        max_turns=5,
        model_timeout_s=5.0,
        stop_event=stop,
        clock=clock,
    )
    assert outcome.error == "stopped" and outcome.action is None
    tools.close()

    graph.heartbeat_intent("ch1", "i001", "w1")
    clock2 = FakeClock()

    def advance2(messages):
        clock2.advance(10.0)
        return txt("thinking")

    tools2 = make_tools(tmp_path / "w2", graph)
    outcome2 = execute_task(
        task_kind="bootstrap",
        messages=[{"role": "user", "content": "go"}],
        model_client=ScriptedModel([advance2, txt("one"), txt("two")]),
        tools=tools2,
        timeout_s=0.5,
        wrap_timeout_s=5.0,
        max_turns=5,
        model_timeout_s=5.0,
        clock=clock2,
    )
    assert outcome2.action == "release" and outcome2.error == "wrap_fallback"
    tools2.close()


def test_wrap_up_release_failure(tmp_path: Path, graph: GraphClient) -> None:
    graph.heartbeat_intent("ch1", "i001", "w1")
    clock = FakeClock()

    def advance(messages):
        clock.advance(10.0)
        return txt("thinking")

    tools = make_tools(tmp_path / "w", graph)
    graph.conclude_intent("ch1", "i001", "w1", "already concluded elsewhere")
    outcome = execute_task(
        task_kind="bootstrap",
        messages=[{"role": "user", "content": "go"}],
        model_client=ScriptedModel([advance, txt("one"), txt("two")]),
        tools=tools,
        timeout_s=0.5,
        wrap_timeout_s=5.0,
        max_turns=5,
        model_timeout_s=5.0,
        clock=clock,
    )
    assert outcome.action is None and outcome.error.startswith("wrap_failed")
    tools.close()


def test_execute_task_stopped_after_max_turns(tmp_path: Path, graph: GraphClient) -> None:
    graph.heartbeat_intent("ch1", "i001", "w1")
    stop = threading.Event()
    tools = make_tools(tmp_path / "w", graph)

    def set_stop(messages):
        stop.set()
        return txt("hi")

    outcome = execute_task(
        task_kind="bootstrap",
        messages=[{"role": "user", "content": "go"}],
        model_client=ScriptedModel([set_stop]),
        tools=tools,
        timeout_s=5.0,
        wrap_timeout_s=2.0,
        max_turns=1,
        model_timeout_s=5.0,
        stop_event=stop,
        clock=FakeClock(),
    )
    assert outcome.error == "stopped"
    tools.close()


def test_execute_task_model_error_log_and_retry(tmp_path: Path, graph: GraphClient) -> None:
    graph.heartbeat_intent("ch1", "i001", "w1")
    tools = make_tools(tmp_path / "w", graph)
    logs: list[str] = []
    model = ScriptedModel([ModelError("temporary"), tc("conclude_fact", {"description": "fact"})])
    outcome = execute_task(
        task_kind="bootstrap",
        messages=[{"role": "user", "content": "go"}],
        model_client=model,
        tools=tools,
        timeout_s=0.05,
        wrap_timeout_s=1.0,
        max_turns=5,
        model_timeout_s=1.0,
        clock=FakeClock(),
        log=logs.append,
    )
    assert outcome.action == "conclude"
    assert any("model error" in line for line in logs)
    tools.close()


def test_tools_edge_cases(tmp_path: Path, graph: GraphClient, monkeypatch) -> None:
    with pytest.raises(ValueError):
        SolverTools(
            workdir=tmp_path,
            challenge="ch1",
            worker_id="w1",
            graph=graph,
            platform=FakePlatform(),
            intent_id=None,
            task_kind="nope",
            config=SolverConfig(),
        )
    platform = FakePlatform()
    tools = make_tools(tmp_path / "w", graph, platform=platform)
    assert "origin" in tools.dispatch("read_graph", None)
    with pytest.raises(ToolError, match="invalid arguments"):
        tools.dispatch("read_graph", {"unexpected": 1})
    platform.fail = True
    with pytest.raises(ToolError, match="platform error"):
        tools.dispatch("submit_flag", {"flag": "x"})
    (tmp_path / "w" / "dir").mkdir()
    with pytest.raises(ToolError, match="is a directory"):
        tools.dispatch("write_file", {"path": "dir", "content": "x"})
    with pytest.raises(ToolError, match="new must be a string"):
        tools.dispatch("edit_file", {"path": "dir2", "old": "a", "new": 123})
    (tmp_path / "w" / "broken").symlink_to(tmp_path / "w" / "missing")
    entries = json.loads(tools.dispatch("list_dir", {"path": "."}))
    assert any(item["name"] == "broken" and item["size"] == 0 for item in entries)
    fake_job = _Job(
        job_id="jobX", proc=subprocess.Popen(["true"]), log_path=tmp_path / "nope.log", offset=0, command="x"
    )
    fake_job.proc.wait()
    tools.jobs["jobX"] = fake_job
    out = json.loads(tools.dispatch("bash_output", {"job_id": "jobX"}))
    assert out["output"] == ""
    original_read = Path.read_text
    original_write = Path.write_text

    def broken_read(self, *args, **kwargs):
        raise OSError("read exploded")

    def broken_write(self, *args, **kwargs):
        raise OSError("write exploded")

    (tmp_path / "w" / "f.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(Path, "read_text", broken_read)
    with pytest.raises(ToolError, match="cannot read file"):
        tools.dispatch("read_file", {"path": "f.txt"})
    with pytest.raises(ToolError, match="cannot read file"):
        tools.dispatch("edit_file", {"path": "f.txt", "old": "x", "new": "y"})
    monkeypatch.setattr(Path, "read_text", original_read)
    monkeypatch.setattr(Path, "write_text", broken_write)
    with pytest.raises(ToolError, match="cannot write file"):
        tools.dispatch("write_file", {"path": "g.txt", "content": "x"})
    monkeypatch.setattr(Path, "write_text", original_write)
    tools.close()


def test_tools_require_final_and_kill_fallback(tmp_path: Path, graph: GraphClient) -> None:
    reasons = make_tools(tmp_path / "r", graph, task_kind="reason")
    with pytest.raises(ToolError, match="tool not allowed"):
        reasons._tool_conclude_fact(description="x")
    reasons.close()

    class StubbornProc:
        pid = 999999

        def __init__(self) -> None:
            self.terminated = False
            self.killed = False

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("cmd", timeout)

    tools = make_tools(tmp_path / "w", graph)
    proc = StubbornProc()
    tools._kill(proc)  # type: ignore[arg-type]
    assert proc.terminated is True and proc.killed is True
    tools.close()


def test_config_validation_branches() -> None:
    bad_models = [
        {"name": "", "base_url": "u", "api_key": "k", "allowed_models": ("",)},
        {"name": "m", "base_url": "", "api_key": "k", "allowed_models": ("m",)},
        {"name": "m", "base_url": "u", "api_key": "", "allowed_models": ("m",)},
        {"name": "m", "base_url": "u", "api_key": "k", "allowed_models": ()},
        {"name": "m", "base_url": "u", "api_key": "k", "allowed_models": ("m",), "timeout_s": 0},
        {"name": "m", "base_url": "u", "api_key": "k", "allowed_models": ("m",), "max_concurrency": 0},
        {"name": "m", "base_url": "u", "api_key": "k", "allowed_models": ("m",), "max_retries": -1},
    ]
    for kwargs in bad_models:
        with pytest.raises(ConfigError):
            ModelConfig(**kwargs).validate()
    good_model = ModelConfig(name="m", base_url="u", api_key="k", allowed_models=("m",))
    for bad in (
        Limits(max_online_envs=-1, env_duration_s=1, attempt_duration_s=1),
        Limits(max_online_envs=1, env_duration_s=0, attempt_duration_s=1),
        Limits(max_online_envs=1, env_duration_s=1, attempt_duration_s=0),
    ):
        with pytest.raises(ConfigError):
            bad.validate()
    for bad_solver in (
        SolverConfig(bootstrap_timeout_s=0),
        SolverConfig(max_turns=0),
        SolverConfig(jobs_limit=0),
    ):
        with pytest.raises(ConfigError):
            bad_solver.validate()
    for bad_dispatcher in (
        DispatcherConfig(interval_s=0),
        DispatcherConfig(memory_reserve_mb=-1),
        DispatcherConfig(per_solver_mb=-1),
    ):
        with pytest.raises(ConfigError):
            bad_dispatcher.validate()
    assert good_model.public_view()["name"] == "m"

    from arena.config import EnvConfig, load_env_config

    env = {
        "ARENA_SOLVER_API_BASE": "u",
        "ARENA_SOLVER_TOKEN": "t",
        "ARENA_MODEL_NAME": "m",
        "ARENA_MODEL_BASE_URL": "u",
        "ARENA_MODEL_API_KEY": "k",
        "ARENA_ALLOWED_MODELS": "m",
        "ARENA_MAX_ONLINE_ENVS": "1",
        "ARENA_ENV_DURATION_S": "10",
        "ARENA_ATTEMPT_DURATION_S": "10",
        "ARENA_MODEL_RETRY_BACKOFF_S": "abc",
    }
    with pytest.raises(ConfigError):
        load_env_config(env)
    env["ARENA_MODEL_RETRY_BACKOFF_S"] = "1"
    env["ARENA_MODEL_MAX_RETRIES"] = "x"
    with pytest.raises(ConfigError):
        load_env_config(env)
    env["ARENA_MODEL_MAX_RETRIES"] = "1"
    config = load_env_config(env)
    assert isinstance(config, EnvConfig)
    assert config.model.retry_backoff_s == 1.0


def test_yaml_export_edge_shapes() -> None:
    text = to_yaml(
        {
            "a": [{"x": {}, "y": [1, 2]}, {"x": {"k": 1}, "y": [3]}],
            "b": [{"x": 1}, {}, [], [1], [[2]]],
            "c": {"d": []},
        }
    )
    assert "a:" in text and "b:" in text and "- {}" in text and "- []" in text
    assert "- x:" in text
    assert "  y: []" not in text
    assert text.count("- []") == 1
    assert "  - 1" in text or "    - 1" in text
