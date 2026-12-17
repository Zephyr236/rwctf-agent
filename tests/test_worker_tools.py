"""Worker CLI 工具集测试：bash/job、workspace 文件限制、平台代理工具。"""

from __future__ import annotations

import json
from pathlib import Path

from arena.platform.base import PlatformError, SubmitResult
from arena.worker.tools import MAX_TOOL_OUTPUT_CHARS, WorkerTools, agent_tool_schemas


class FakePlatform:
    def __init__(self) -> None:
        self.submits: list[tuple[str, str]] = []
        self.submit_error: Exception | None = None
        self.target_error: Exception | None = None
        self.info = {"code": "c1", "online": True, "container_status": "running", "container_addr": ["10.0.0.1:80"]}

    def submit_flag(self, code: str, flag: str) -> SubmitResult:
        self.submits.append((code, flag))
        if self.submit_error is not None:
            raise self.submit_error
        return SubmitResult(correct=True, message="ok", is_completed=True, correct_flag_count=1, total_flag_count=1)

    def target_info(self, code: str) -> dict:
        if self.target_error is not None:
            raise self.target_error
        return dict(self.info)


def make_tools(tmp_path: Path, platform: object | None = None, **kwargs) -> WorkerTools:
    return WorkerTools(tmp_path, challenge="c1", platform=platform, **kwargs)  # type: ignore[arg-type]


def test_schemas_and_dispatch_errors(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    names = {item["function"]["name"] for item in agent_tool_schemas()}
    assert {"bash", "read_file", "write_file", "edit_file", "list_dir", "submit_flag", "target_info"} <= names
    bash_schema = agent_tool_schemas()[0]["function"]["parameters"]
    assert bash_schema["properties"]
    assert bash_schema["required"] == ["command"]
    err = json.loads(tools.execute("nope", {}))
    assert "unknown tool" in err["error"]
    raw_error = tools.execute("不存在", {})
    assert "不存在" in raw_error
    err = json.loads(tools.execute("read_file", "not-a-dict"))  # type: ignore[arg-type]
    assert "arguments must be an object" in err["error"]


def test_bash_foreground_background_output_and_kill(tmp_path: Path) -> None:
    tools = make_tools(tmp_path, bash_auto_bg_s=0.2, bash_max_timeout_s=5, jobs_limit=1)
    result = json.loads(tools.execute("bash", {"command": "echo hello", "timeout_s": 5}))
    assert result["exit_code"] == 0 and "hello" in result["output"]
    bad_timeout = json.loads(tools.execute("bash", {"command": "echo x", "timeout_s": -1}))
    assert "timeout_s" in bad_timeout["error"]
    started = json.loads(tools.execute("bash", {"command": "sleep 5", "timeout_s": 0.05}))
    assert started["status"] == "running" and started["job_id"] == "job1"
    out = json.loads(tools.execute("bash_output", {"job_id": "job1"}))
    assert out["status"] == "running"
    killed = json.loads(tools.execute("kill_job", {"job_id": "job1"}))
    assert killed["status"] == "killed"
    out2 = json.loads(tools.execute("bash_output", {"job_id": "job1"}))
    assert out2["status"] == "exited"
    assert "unknown job" in json.loads(tools.execute("bash_output", {"job_id": "nope"}))["error"]


def test_bash_job_limit_kills_and_background_flag(tmp_path: Path) -> None:
    tools = make_tools(tmp_path, bash_auto_bg_s=0.05, bash_max_timeout_s=5, jobs_limit=1)
    bg = json.loads(tools.execute("bash", {"command": "sleep 5", "background": True}))
    assert bg["status"] == "running"
    second = json.loads(tools.execute("bash", {"command": "echo hi; sleep 5", "timeout_s": 0.2}))
    assert second["status"] == "killed" and "job limit" in second["message"]
    tools.execute("kill_job", {"job_id": bg["job_id"]})


def test_bash_error_and_stdin_like_failure(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    err = json.loads(tools.execute("bash", {"command": "   "}))
    assert "command" in err["error"]
    guarded = json.loads(tools.execute("bash", {"command": "cat /proc/1/environ"}))
    assert "scope rules" in guarded["error"]
    guarded2 = json.loads(tools.execute("bash", {"command": "ls /opt/arena"}))
    assert "scope rules" in guarded2["error"]
    result = json.loads(tools.execute("bash", {"command": "echo err >&2; exit 3"}))
    assert result["exit_code"] == 3 and "err" in result["output"]


def test_file_tools_and_workspace_sandbox(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    written = json.loads(tools.execute("write_file", {"path": "sub/a.txt", "content": "one two"}))
    assert written == {"ok": True, "bytes": 7}
    read = json.loads(tools.execute("read_file", {"path": "sub/a.txt"}))
    assert read == {"content": "one two", "truncated": False}
    truncated = json.loads(tools.execute("read_file", {"path": "sub/a.txt", "max_chars": 3}))
    assert truncated == {"content": "one", "truncated": True}
    edited = json.loads(tools.execute("edit_file", {"path": "sub/a.txt", "old": "two", "new": "three"}))
    assert edited == {"ok": True, "replaced": 1}
    assert (tmp_path / "sub/a.txt").read_text() == "one three"
    listing = json.loads(tools.execute("list_dir", {"path": "."}))
    assert "sub/" in listing["entries"]
    assert (
        "old text not found"
        in json.loads(tools.execute("edit_file", {"path": "sub/a.txt", "old": "x", "new": "y"}))["error"]
    )
    assert "file not found" in json.loads(tools.execute("read_file", {"path": "missing"}))["error"]
    assert "directory not found" in json.loads(tools.execute("list_dir", {"path": "missing"}))["error"]
    assert "escapes" in json.loads(tools.execute("read_file", {"path": "../outside.txt"}))["error"]
    assert "escapes" in json.loads(tools.execute("write_file", {"path": "/etc/passwd", "content": "x"}))["error"]
    assert (
        "old must be" in json.loads(tools.execute("edit_file", {"path": "sub/a.txt", "old": "", "new": "x"}))["error"]
    )
    assert "content must be a string" in json.loads(tools.execute("write_file", {"path": "x", "content": 1}))["error"]


def test_bash_tail_truncation_and_default_listdir(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    (tmp_path / "f.txt").write_text("abc")
    assert json.loads(tools.execute("list_dir", {}))["entries"] == ["f.txt"]
    long_text = "x" * (MAX_TOOL_OUTPUT_CHARS + 10)
    assert tools._tail(long_text) == "x" * MAX_TOOL_OUTPUT_CHARS
    assert tools._tail("short") == "short"


def test_submit_and_target_tools(tmp_path: Path) -> None:
    platform = FakePlatform()
    tools = make_tools(tmp_path, platform)
    result = json.loads(tools.execute("submit_flag", {"flag": "test-value"}))
    assert result["correct"] is True and result["is_completed"] is True
    assert platform.submits == [("c1", "test-value")]
    info = json.loads(tools.execute("target_info", {}))
    assert info["container_addr"] == ["10.0.0.1:80"]
    platform.submit_error = PlatformError("submit down")
    err = json.loads(tools.execute("submit_flag", {"flag": "x"}))
    assert "submit down" in err["error"]
    platform.target_error = PlatformError("target down")
    err = json.loads(tools.execute("target_info", {}))
    assert "target down" in err["error"]
    assert "flag must be" in json.loads(tools.execute("submit_flag", {"flag": ""}))["error"]
    none_tools = make_tools(tmp_path, None)
    assert "not configured" in json.loads(none_tools.execute("submit_flag", {"flag": "x"}))["error"]
    assert "not configured" in json.loads(none_tools.execute("target_info", {}))["error"]
