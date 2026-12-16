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
    def __init__(self, correct: bool = True, not_started_once: bool = False, completed: bool = True) -> None:
        self.correct = correct
        self.calls: list[tuple[str, str]] = []
        self.started: list[str] = []
        self.not_started_once = not_started_once
        self.completed = completed

    def challenge_completed(self, code: str) -> bool:
        return self.completed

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
    client.create_project("ch1", "Challenge", "origin text", "goal text")
    client.add_hint("ch1", "hint", "dev")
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
    assert {"declare_intent", "declare_intents"} <= bootstrap_names
    explore_names = {item["function"]["name"] for item in tool_schemas("explore")}
    assert {"declare_intent", "declare_intents", "conclude_fact"} <= explore_names
    reason_names = {item["function"]["name"] for item in tool_schemas("reason")}
    assert {"read_graph", "complete_project", "declare_intent", "declare_intents", "noop"} <= reason_names
    assert "conclude_fact" not in reason_names and "bash" not in reason_names and "submit_flag" not in reason_names
    forbidden_reason = {
        "bash",
        "bash_output",
        "kill_job",
        "read_file",
        "write_file",
        "edit_file",
        "list_dir",
        "hint_add",
        "submit_flag",
        "target_info",
    }
    assert reason_names.isdisjoint(forbidden_reason)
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


def test_submit_flag_not_started_does_not_start_env(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    platform = FakePlatform(correct=True, not_started_once=True)
    tools = make_tools(tmp_path, graph, platform=platform)
    with pytest.raises(ToolError, match="platform error"):
        call(tools, "submit_flag", flag="flag{test}")
    assert platform.started == []
    assert len(platform.calls) == 1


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
    tools = make_tools(tmp_path, graph, platform=FakePlatform(completed=True))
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
    tools = make_tools(tmp_path, graph, platform=FakePlatform(completed=True))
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


def test_complete_requires_platform_confirmation(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph, platform=FakePlatform(completed=False))
    with pytest.raises(ToolError, match="not confirmed"):
        call(
            tools,
            "conclude_fact",
            description="I think it is solved",
            complete_from=["f001"],
            complete_description="claimed",
        )
    assert graph.get_project("ch1")["project"]["status"] == "active"
    assert graph.get_project("ch1")["intents"][0]["to"] is None
    content = json.loads(call(tools, "conclude_fact", description="fact without completion"))
    assert content["completion"] is None


def test_reason_complete_requires_platform_confirmation(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    graph.conclude_intent("ch1", "i001", "w1", "fact one")
    tools = make_tools(tmp_path, graph, task_kind="reason", intent_id=None, platform=FakePlatform(completed=False))
    with pytest.raises(ToolError, match="not confirmed"):
        call(tools, "complete_project", from_facts=["f001"], description="done")
    assert graph.get_project("ch1")["project"]["status"] == "active"


def test_declare_intents_multiple(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    graph.conclude_intent("ch1", "i001", "w1", "fact one")
    tools = make_tools(tmp_path, graph, task_kind="reason", intent_id=None, platform=FakePlatform())
    with pytest.raises(ToolError):
        call(tools, "declare_intents", intents=[])
    with pytest.raises(ToolError):
        call(tools, "declare_intents", intents=[{"from_facts": [], "description": "x"}])
    with pytest.raises(ToolError):
        call(tools, "declare_intents", intents=[{"from_facts": ["f001"], "description": "x"}] * 5)
    with pytest.raises(ToolError):
        call(tools, "declare_intents", intents=["bad"])
    with pytest.raises(ToolError):
        call(tools, "declare_intents", intents=[{"from_facts": ["f001"], "description": ""}])
    result = json.loads(
        call(
            tools,
            "declare_intents",
            intents=[
                {"from_facts": ["f001"], "description": "branch A"},
                {"from_facts": ["f001"], "description": "branch B"},
            ],
        )
    )
    assert len(result["intents"]) == 2
    assert {item["description"] for item in result["intents"]} == {"branch A", "branch B"}
    assert all(item["status"] == "unclaimed" for item in result["intents"])
    assert tools.final_action == "declare"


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
    tools = make_tools(tmp_path, graph, task_kind="reason", intent_id=None, platform=FakePlatform(completed=True))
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


def test_bootstrap_mid_task_declare_intent_does_not_finish(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env
    tools = make_tools(tmp_path, graph, platform=FakePlatform())
    result = json.loads(
        call(
            tools,
            "declare_intents",
            intents=[
                {"from_facts": ["origin"], "description": "parallel branch A"},
                {"from_facts": ["origin"], "description": "parallel branch B"},
            ],
        )
    )
    assert len(result["intents"]) == 2
    assert tools.final_action is None
    detail = graph.get_project("ch1")
    assert any(intent["description"] == "parallel branch A" for intent in detail["intents"])
    content = json.loads(call(tools, "conclude_fact", description="final summary"))
    assert content["fact"]["id"] == "f001"
    assert tools.final_action == "conclude"
    with pytest.raises(ToolError, match="already finished"):
        call(tools, "declare_intent", from_facts=["f001"], description="late")


def test_target_info_tool(tmp_path: Path, graph_env) -> None:
    graph, _ = graph_env

    class TargetPlatform(FakePlatform):
        def target_info(self, code: str) -> dict:
            return {"code": code, "online": True, "container_status": "available", "container_addr": ["10.1.2.3:80"]}

    tools = make_tools(tmp_path, graph, platform=TargetPlatform())
    info = json.loads(call(tools, "target_info"))
    assert info["container_addr"] == ["10.1.2.3:80"]
    assert info["container_status"] == "available"
    no_target = make_tools(tmp_path / "b", graph, platform=FakePlatform())
    with pytest.raises(ToolError, match="not available"):
        call(no_target, "target_info")
