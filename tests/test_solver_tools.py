import json
import time
from pathlib import Path

import pytest

from arena.config import SolverConfig
from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import GraphStore
from arena.platform.base import SubmitResult
from arena.solver.tools import SolverTools, ToolError, tool_schemas


class FakePlatform:
    def __init__(self, correct: bool = True, not_started_once: bool = False) -> None:
        self.correct = correct
        self.calls: list[tuple[str, str]] = []
        self.started: list[str] = []
        self.not_started_once = not_started_once

    def submit_flag(self, code: str, flag: str) -> SubmitResult:
        self.calls.append((code, flag))
        if self.not_started_once:
            self.not_started_once = False
            from arena.platform.base import PlatformHTTPError

            raise PlatformHTTPError(409, 'platform HTTP 409: {"code":"challenge_not_started"}')
        return SubmitResult(correct=self.correct, message="ok" if self.correct else "wrong", total_flag_count=1)

    def start_env(self, code: str) -> dict:
        self.started.append(code)
        return {"unique_code": code}


@pytest.fixture()
def graph_env(tmp_path: Path):
    store = GraphStore(":memory:", intent_timeout=30, reason_timeout=30)
    server = GraphServer(store)
    base_url = server.start()
    client = GraphClient(base_url)
    client.create_project("ch1", "Challenge", "origin text", "goal text", hints=[{"content": "hint", "creator": "dev"}])
    client.heartbeat_intent("ch1", "i001", "w1")
    yield client, store
    server.stop()
    store.close()


def make_tools(
    tmp_path: Path,
    graph: GraphClient,
    *,
    task_kind: str = "bootstrap",
    intent_id: str | None = "i001",
    platform=None,
    **cfg_overrides,
) -> SolverTools:
    config = SolverConfig(
        bash_auto_bg_s=cfg_overrides.get("bash_auto_bg_s", 0.15),
        bash_max_timeout_s=cfg_overrides.get("bash_max_timeout_s", 1.0),
        jobs_limit=cfg_overrides.get("jobs_limit", 2),
    )
    return SolverTools(
        workdir=tmp_path,
        challenge="ch1",
        worker_id="w1",
        graph=graph,
        platform=platform,
        intent_id=intent_id if task_kind != "reason" else None,
        task_kind=task_kind,
        config=config,
        output_limit=cfg_overrides.get("output_limit", 400),
        job_poll_s=0.01,
    )


def call(tools: SolverTools, name: str, **kwargs) -> str:
    return tools.dispatch(name, kwargs)


def test_schema_filtering() -> None:
    bootstrap_names = {item["function"]["name"] for item in tool_schemas("bootstrap")}
    assert "conclude_fact" in bootstrap_names and "complete_project" not in bootstrap_names
    reason_names = {item["function"]["name"] for item in tool_schemas("reason")}
    assert {"complete_project", "declare_intent", "noop"} <= reason_names
    assert "conclude_fact" not in reason_names
    with pytest.raises(ValueError):
        tool_schemas("other")


def test_bash_basic_truncation_and_errors(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph)
    result = json.loads(call(tools, "bash", command="echo hello"))
    assert result["exit_code"] == 0
    assert "hello" in result["output"]
    big = json.loads(call(tools, "bash", command="python3 -c \"print('x'*1000)\""))
    assert "truncated" in big["output"]
    with pytest.raises(ToolError):
        call(tools, "bash", command="")
    with pytest.raises(ToolError):
        call(tools, "bash", command="echo hi", timeout_s=-1)
    with pytest.raises(ToolError):
        call(tools, "bash_output", job_id="job999")
    with pytest.raises(ToolError):
        call(tools, "kill_job", job_id="nope")
    tools.close()


def test_bash_background_jobs_and_kill(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph)
    start = json.loads(call(tools, "bash", command="sleep 5", background=True))
    assert start["status"] == "running"
    job_id = start["job_id"]
    out = json.loads(call(tools, "bash_output", job_id=job_id))
    assert out["status"] == "running"
    killed = json.loads(call(tools, "kill_job", job_id=job_id))
    assert killed["status"] == "killed"
    assert killed["exit_code"] is not None
    slow = json.loads(call(tools, "bash", command="sleep 0.4; echo done"))
    assert slow["status"] == "running"
    time.sleep(0.6)
    out2 = json.loads(call(tools, "bash_output", job_id=slow["job_id"]))
    assert out2["status"] == "exited"
    assert out2["exit_code"] == 0
    assert "done" in out2["output"]
    tools.close()


def test_bash_auto_background_and_job_limit(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph, jobs_limit=1)
    first = json.loads(call(tools, "bash", command="sleep 1", timeout_s=0.05))
    assert first["status"] == "running"
    second = json.loads(call(tools, "bash", command="sleep 1", timeout_s=0.05))
    assert second["status"] == "killed"
    assert "job limit" in second["message"]
    tools.close()


def test_file_tools_and_boundaries(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    workdir = tmp_path / "work"
    tools = make_tools(workdir, graph)
    written = json.loads(call(tools, "write_file", path="sub/a.txt", content="hello world"))
    assert written["bytes_written"] == 11
    assert call(tools, "read_file", path="sub/a.txt") == "hello world"
    long_text = call(tools, "read_file", path="sub/a.txt", max_chars=5)
    assert long_text.startswith("hello") and "truncated" in long_text
    edited = json.loads(call(tools, "edit_file", path="sub/a.txt", old="world", new="there"))
    assert edited["replaced"] == 1
    assert call(tools, "read_file", path="sub/a.txt") == "hello there"
    listing = json.loads(call(tools, "list_dir", path="."))
    assert any(item["name"] == "sub" for item in listing)
    assert json.loads(call(tools, "list_dir", path="sub/a.txt"))[0]["type"] == "file"
    with pytest.raises(ToolError):
        call(tools, "read_file", path="../escape.txt")
    with pytest.raises(ToolError):
        call(tools, "write_file", path="/tmp/nope.txt", content="x")
    with pytest.raises(ToolError):
        call(tools, "read_file", path="missing.txt")
    with pytest.raises(ToolError):
        call(tools, "edit_file", path="sub/a.txt", old="absent", new="x")
    with pytest.raises(ToolError):
        call(tools, "edit_file", path="sub/a.txt", old="", new="x")
    with pytest.raises(ToolError):
        call(tools, "read_file", path="sub")
    with pytest.raises(ToolError):
        call(tools, "write_file", path="sub/a.txt", content=123)
    with pytest.raises(ToolError):
        call(tools, "read_file", path="")
    tools.close()


def test_graph_and_platform_tools(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    platform = FakePlatform(correct=True)
    tools = make_tools(tmp_path, graph, platform=platform)
    yaml_text = call(tools, "read_graph")
    assert "origin" in yaml_text and "Challenge" in yaml_text
    hint = json.loads(call(tools, "hint_add", content="short hint"))
    assert hint["content"] == "short hint"
    result = json.loads(call(tools, "submit_flag", flag="flag{test}"))
    assert result["correct"] is True
    assert platform.calls == [("ch1", "flag{test}")]
    with pytest.raises(ToolError):
        call(tools, "submit_flag", flag="")
    with pytest.raises(ToolError):
        call(tools, "hint_add", content="")
    with pytest.raises(ToolError):
        call(tools, "unknown_tool")
    with pytest.raises(ToolError):
        tools.dispatch("bash", "not-a-dict")


def test_submit_flag_starts_challenge_when_not_started(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    platform = FakePlatform(correct=True, not_started_once=True)
    tools = make_tools(tmp_path, graph, platform=platform)
    result = json.loads(call(tools, "submit_flag", flag="flag{test}"))
    assert result["correct"] is True
    assert platform.started == ["ch1"]
    assert len(platform.calls) == 2


def test_submit_flag_without_platform(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph, platform=None)
    with pytest.raises(ToolError, match="not configured"):
        call(tools, "submit_flag", flag="x")


def test_conclude_fact_normal_and_complete(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph)
    with pytest.raises(ToolError):
        call(tools, "conclude_fact", description="x", complete_from=[], complete_description="d")
    with pytest.raises(ToolError):
        call(tools, "conclude_fact", description="x", complete_from=["f001"])
    with pytest.raises(ToolError):
        call(tools, "conclude_fact", description="")
    content = json.loads(call(tools, "conclude_fact", description="found fact"))
    assert content["fact"]["id"] == "f001"
    assert content["completion"] is None
    assert tools.final_action == "conclude"
    with pytest.raises(ToolError, match="already finished"):
        call(tools, "conclude_fact", description="again")
    with pytest.raises(ToolError):
        call(tools, "release_intent", reason="x")
    detail = graph.get_project("ch1")
    assert detail["project"]["status"] == "active"
    assert detail["facts"][-1]["description"] == "found fact"


def test_conclude_fact_with_completion(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph)
    content = json.loads(
        call(
            tools,
            "conclude_fact",
            description="flag accepted",
            complete_from=["f001"],
            complete_description="flag verified by platform",
        )
    )
    assert content["completion"]["project"]["status"] == "completed"
    assert graph.get_project("ch1")["project"]["status"] == "completed"


def test_conclude_fact_self_completion(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph)
    content = json.loads(
        call(
            tools,
            "conclude_fact",
            description="flag accepted",
            complete_from=["self"],
            complete_description="goal met",
        )
    )
    assert content["completion"]["project"]["status"] == "completed"
    assert content["completion"]["intent"]["from"] == ["f001"]


def test_release_intent(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph)
    content = json.loads(call(tools, "release_intent", reason="stuck"))
    assert content["intent"]["status"] == "unclaimed"
    assert tools.final_action == "release"
    with pytest.raises(ToolError):
        call(tools, "release_intent", reason="again")


def test_reason_tools(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    graph.conclude_intent("ch1", "i001", "w1", "fact one")
    tools = make_tools(tmp_path, graph, task_kind="reason", intent_id=None)
    with pytest.raises(ToolError):
        call(tools, "conclude_fact", description="x")
    with pytest.raises(ToolError):
        call(tools, "declare_intent", from_facts=[], description="x")
    with pytest.raises(ToolError):
        call(tools, "declare_intent", from_facts=["f001"], description="")
    with pytest.raises(ToolError):
        call(tools, "complete_project", from_facts=[], description="x")
    with pytest.raises(ToolError):
        call(tools, "complete_project", from_facts=["f001"], description="")
    intent = json.loads(call(tools, "declare_intent", from_facts=["f001"], description="next direction"))
    assert intent["status"] == "unclaimed"
    assert tools.final_action == "declare"
    with pytest.raises(ToolError, match="already finished"):
        call(tools, "noop")


def test_reason_complete_and_graph_error(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    graph.conclude_intent("ch1", "i001", "w1", "fact one")
    tools = make_tools(tmp_path, graph, task_kind="reason", intent_id=None)
    with pytest.raises(ToolError, match="graph error"):
        call(tools, "complete_project", from_facts=["f999"], description="bad")
    result = json.loads(call(tools, "complete_project", from_facts=["f001"], description="done"))
    assert result["project"]["status"] == "completed"
    assert tools.final_action == "complete"


def test_reason_noop(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph, task_kind="reason", intent_id=None)
    assert json.loads(call(tools, "noop"))["ok"] is True
    assert tools.final_action == "noop"
