"""Worker agent 循环与 CLI 入口测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from arena.gateway import ModelError
from arena.worker import cli
from arena.worker.agent import WorkerAgent
from arena.worker.prompts import SYSTEM_PROMPT
from arena.worker.tools import WorkerTools


def assistant(content: str = "", tool_calls: list | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}]}


def tool_call(call_id: str, name: str, arguments: dict | str) -> dict:
    args = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}


class ScriptedModel:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def chat(self, messages, **kwargs):
        self.calls.append({"messages": json.loads(json.dumps(messages)), "kwargs": kwargs})
        if not self.responses:
            raise AssertionError("no scripted responses left")
        return self.responses.pop(0)


def make_agent(tmp_path: Path, responses: list[dict], **kwargs) -> tuple[WorkerAgent, ScriptedModel, WorkerTools]:
    model = ScriptedModel(responses)
    tools = WorkerTools(tmp_path, challenge="c1", platform=None)
    agent = WorkerAgent(tmp_path, "sess-1", model, tools, **kwargs)
    return agent, model, tools


def test_agent_final_answer_and_session_file(tmp_path: Path) -> None:
    agent, model, _tools = make_agent(tmp_path, [assistant('{"accepted": true, "data": {}}')])
    out = agent.run("hello prompt")
    assert out == '{"accepted": true, "data": {}}'
    saved = json.loads(agent.session_path.read_text())
    assert [item["role"] for item in saved] == ["system", "user", "assistant"]
    assert saved[1]["content"] == "hello prompt"
    assert model.calls[0]["kwargs"]["tool_choice"] == "auto"
    assert isinstance(model.calls[0]["kwargs"]["tools"], list)
    assert "tools" in model.calls[0]["kwargs"]


def test_agent_tool_call_roundtrip_merges_into_run(tmp_path: Path) -> None:
    agent, _model, _tools = make_agent(
        tmp_path,
        [
            assistant("", [tool_call("call_1", "write_file", {"path": "x.txt", "content": "data"})]),
            assistant('{"accepted": true, "data": {"description": "written"}}'),
        ],
    )
    out = agent.run("do task")
    assert "written" in out
    assert (tmp_path / "x.txt").read_text() == "data"
    saved = json.loads(agent.session_path.read_text())
    assert [item["role"] for item in saved] == ["system", "user", "assistant", "tool", "assistant"]
    assert "ok" in saved[3]["content"]


def test_agent_resume_appends_prompt_and_reuses_history(tmp_path: Path) -> None:
    agent, _model, _tools = make_agent(tmp_path, [assistant('{"accepted": true, "data": {"description": "a"}}')])
    agent.run("first")
    agent2, model2, _ = make_agent(tmp_path, [assistant('{"accepted": true, "data": {"description": "b"}}')])
    out = agent2.run("conclude now", resume=True)
    assert '"b"' in out
    messages = model2.calls[0]["messages"]
    assert messages[1]["content"] == "first"
    assert messages[-1]["content"] == "conclude now"
    assert sum(1 for m in messages if m["role"] == "system") == 1


def test_agent_corrupt_session_falls_back_to_fresh(tmp_path: Path) -> None:
    agent, _model, _ = make_agent(tmp_path, [assistant("final"), assistant("final2")])
    agent.session_path.parent.mkdir(parents=True, exist_ok=True)
    agent.session_path.write_text("{broken", encoding="utf-8")
    assert agent.run("p", resume=True) == "final"
    agent.session_path.write_text('{"not": "list"}', encoding="utf-8")
    assert agent.run("p2", resume=True) == "final2"


def test_agent_handles_bad_tool_calls(tmp_path: Path) -> None:
    responses = [
        assistant("", [{"function": None}]),
        assistant("", [tool_call("c1", "read_file", "{invalid json")]),
        assistant("", [tool_call("c2", "read_file", {"path": "missing"})]),
        assistant("done"),
    ]
    agent, _model, _ = make_agent(tmp_path, responses)
    assert agent.run("p") == "done"
    saved = json.loads(agent.session_path.read_text())
    tool_messages = [m for m in saved if m["role"] == "tool"]
    assert len(tool_messages) == 3
    assert "malformed" in tool_messages[0]["content"]
    assert "invalid JSON arguments" in tool_messages[1]["content"]
    assert "file not found" in tool_messages[2]["content"]


def test_agent_malformed_response_and_max_turns(tmp_path: Path, capsys) -> None:
    agent, _model, _ = make_agent(tmp_path, [{"choices": []}])
    with pytest.raises(ValueError, match="no choices"):
        agent.run("p")
    agent2, _m2, _ = make_agent(tmp_path, [{"choices": [{"message": "bad"}]}])
    with pytest.raises(ValueError, match="no message"):
        agent2.run("p")
    loop_responses = [assistant("thinking", [tool_call(f"c{i}", "list_dir", {})]) for i in range(5)]
    agent3, _m3, _ = make_agent(tmp_path, loop_responses, max_turns=2)
    out = agent3.run("p")
    assert out == "thinking"
    assert "max_turns" in capsys.readouterr().err


def test_cli_build_agent_and_main_paths(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("ARENA_GATEWAY_URL", raising=False)
    monkeypatch.delenv("ARENA_MODEL_NAME", raising=False)
    with pytest.raises(ValueError):
        cli.build_agent(tmp_path, "s")
    monkeypatch.setenv("ARENA_GATEWAY_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("ARENA_MODEL_NAME", "test-model")
    monkeypatch.setenv("ARENA_CHALLENGE", "c1")
    monkeypatch.setenv("ARENA_PLATFORM_PROXY_URL", "http://127.0.0.1:2")
    monkeypatch.setenv("ARENA_BASH_AUTO_BG_S", "bad-float")
    monkeypatch.setenv("ARENA_JOBS_LIMIT", "bad-int")
    agent = cli.build_agent(tmp_path, "sess")
    assert isinstance(agent, WorkerAgent)
    assert agent.tools.platform is not None
    assert agent.model_timeout_s == 600.0

    class FakeAgent:
        def __init__(self, output: str | Exception) -> None:
            self.output = output

        def run(self, prompt: str, *, resume: bool = False) -> str:
            if isinstance(self.output, Exception):
                raise self.output
            return self.output

    monkeypatch.setattr(cli, "build_agent", lambda workdir, sid: FakeAgent("OUT"))
    assert cli.main(["--session-id", "s", "--prompt", "p"]) == 0
    assert "OUT" in capsys.readouterr().out
    monkeypatch.setattr(cli, "build_agent", lambda workdir, sid: FakeAgent(ModelError("boom")))
    assert cli.main(["--session-id", "s", "--prompt", "p", "--resume"]) == 1
    assert "worker error" in capsys.readouterr().err
    monkeypatch.setattr(cli, "build_agent", lambda workdir, sid: (_ for _ in ()).throw(ValueError("bad cfg")))
    assert cli.main(["--session-id", "s", "--prompt", "p"]) == 2
    assert "worker config error" in capsys.readouterr().err


def test_system_prompt_limits_target_scope() -> None:
    assert "target_info" in SYSTEM_PROMPT
    assert "Do not scan" in SYSTEM_PROMPT
    assert "out of scope" in SYSTEM_PROMPT
    assert "/proc/1" in SYSTEM_PROMPT


def test_agent_compacts_long_history_and_repairs_dangling_tool_call(tmp_path: Path) -> None:
    import arena.worker.agent as agent_mod

    class Model:
        def __init__(self) -> None:
            self.calls: list[list[dict]] = []

        def chat(self, messages, **_kwargs):
            self.calls.append(messages)
            return {"choices": [{"message": {"content": "done"}}]}

    tools = WorkerTools(tmp_path, challenge="c1", platform=None)
    agent = WorkerAgent(tmp_path, "long", Model(), tools)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "initial challenge context"},
    ]
    for index in range(12):
        messages.append({"role": "assistant", "content": f"turn {index} " + ("x" * 60000)})
        messages.append({"role": "tool", "tool_call_id": f"t{index}", "content": "ok " + ("y" * 1000)})
    messages[-1] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "dangling", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
    }
    agent.session_path.parent.mkdir(parents=True, exist_ok=True)
    agent.session_path.write_text(json.dumps(messages), encoding="utf-8")
    sanitized = agent._load_messages(resume=True)
    assert sanitized[-1]["role"] == "tool" and sanitized[-1]["tool_call_id"] == "dangling"
    compacted = agent._compact_messages(sanitized)
    total = sum(len(json.dumps(item, ensure_ascii=False)) for item in compacted)
    assert total <= agent_mod.MAX_SESSION_CHARS + 20000
    assert compacted[0]["role"] == "system" and "initial challenge context" in compacted[1]["content"]
    assert any("Context compaction" in str(item.get("content")) for item in compacted)


def test_agent_retries_transient_model_errors(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("arena.worker.agent.time.sleep", lambda _s: None)

    class FlakyModel:
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, messages, **_kwargs):
            self.calls += 1
            if self.calls < 2:
                raise ModelError("temporary", status=502)
            return {"choices": [{"message": {"content": "ok"}}]}

    tools = WorkerTools(tmp_path, challenge="c1", platform=None)
    model = FlakyModel()
    agent = WorkerAgent(tmp_path, "flaky", model, tools)
    assert agent.run("p") == "ok"
    assert model.calls == 2

    class BadModel:
        def chat(self, messages, **_kwargs):
            raise ModelError("bad request", status=400)

    agent2 = WorkerAgent(tmp_path, "bad", BadModel(), tools)
    with pytest.raises(ModelError):
        agent2.run("p")
