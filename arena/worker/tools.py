"""Worker CLI 工具集：bash/文件操作（限制在 workspace 内）与平台提交/目标查询代理。"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arena.platform.base import PlatformError
from arena.platform.proxy import SubmitProxyClient

MAX_TOOL_OUTPUT_CHARS = 12000
FORBIDDEN_COMMAND_FRAGMENTS = (
    "/proc/1",
    "/opt/arena",
    "169.254.169.254",
    "10.201.0.0/24",
    "10.201.0.%d",
    "range(1, 255)",
    "range(1,255)",
)


class ToolError(Exception):
    """工具参数或执行错误（转为 JSON error 返回给模型）。"""


@dataclass
class _Job:
    job_id: str
    proc: subprocess.Popen[bytes]
    log_path: Path
    offset: int
    command: str


def _fn(
    name: str, description: str, properties: dict[str, Any] | None = None, required: list[str] | None = None
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties or {}, "required": required or []},
        },
    }


def agent_tool_schemas() -> list[dict[str, Any]]:
    """Worker CLI 暴露给模型的工具 schema 列表。"""
    return [
        _fn(
            "bash",
            "Run a shell command in the workspace. Long-running commands move to the background as jobN.",
            {
                "command": {"type": "string", "description": "shell command"},
                "timeout_s": {"type": "number", "description": "max seconds to wait before backgrounding"},
                "background": {"type": "boolean", "description": "start directly in background"},
            },
            ["command"],
        ),
        _fn("bash_output", "Read new output from a background job.", {"job_id": {"type": "string"}}, ["job_id"]),
        _fn("kill_job", "Kill a background job.", {"job_id": {"type": "string"}}, ["job_id"]),
        _fn(
            "read_file",
            "Read a file inside the workspace.",
            {"path": {"type": "string"}, "max_chars": {"type": "integer"}},
            ["path"],
        ),
        _fn(
            "write_file",
            "Write a file inside the workspace.",
            {"path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"],
        ),
        _fn(
            "edit_file",
            "Replace the first occurrence of old text in a file.",
            {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
            ["path", "old", "new"],
        ),
        _fn("list_dir", "List directory contents.", {"path": {"type": "string"}}),
        _fn(
            "submit_flag",
            "Submit a flag to the platform. Returns whether the platform accepted it.",
            {"flag": {"type": "string"}},
            ["flag"],
        ),
        _fn(
            "target_info",
            "Query the platform for this challenge's current target address (container_addr) and container status. "
            "Call again after an environment restarts because the address may change.",
        ),
    ]


class WorkerTools:
    """在单个 workspace 内执行工具；平台操作经本地代理，不接触平台 token。"""

    def __init__(
        self,
        workdir: Path,
        *,
        challenge: str,
        platform: SubmitProxyClient | None,
        bash_auto_bg_s: float = 45.0,
        bash_max_timeout_s: float = 120.0,
        jobs_limit: int = 4,
    ) -> None:
        self.workdir = Path(workdir).resolve()
        self.challenge = challenge
        self.platform = platform
        self.bash_auto_bg_s = float(bash_auto_bg_s)
        self.bash_max_timeout_s = float(bash_max_timeout_s)
        self.jobs_limit = int(jobs_limit)
        self.jobs: dict[str, _Job] = {}
        self.jobs_dir = self.workdir / ".arena" / "jobs"

    def schemas(self) -> list[dict[str, Any]]:
        return agent_tool_schemas()

    def execute(self, name: str, args: dict[str, Any]) -> str:
        """按名字分发工具调用；所有错误转成 JSON error 文本返回模型。"""
        try:
            if not isinstance(args, dict):
                raise ToolError("arguments must be an object")
            handler = getattr(self, f"_tool_{name}", None)
            if not callable(handler):
                raise ToolError(f"unknown tool: {name}")
            return handler(**args)
        except (ToolError, TypeError, ValueError, KeyError, OSError) as exc:
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"[:500]}, ensure_ascii=False)

    def _require_str(self, value: Any, key: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ToolError(f"{key} must be a non-empty string")
        return value

    def _resolve(self, rel_path: str) -> Path:
        raw = self._require_str(rel_path, "path")
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self.workdir / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.workdir):
            raise ToolError("path escapes the workspace")
        return resolved

    def _tool_bash(self, command: str, timeout_s: float | None = None, background: bool = False) -> str:
        """运行 bash；超过自动转后台时限则返回 job_id；后台数量达上限时杀掉并返回输出。"""
        command = self._require_str(command, "command")
        for fragment in FORBIDDEN_COMMAND_FRAGMENTS:
            if fragment in command:
                raise ToolError("command violates competition scope rules")
        if timeout_s is not None and (not isinstance(timeout_s, (int, float)) or timeout_s <= 0):
            raise ToolError("timeout_s must be a positive number")
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.jobs_dir / f"pending-{time.time_ns()}.log"
        with open(log_path, "wb") as log_handle:
            proc = subprocess.Popen(
                ["/bin/bash", "-lc", command],
                cwd=str(self.workdir),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        if background:
            job = self._register(proc, log_path, command)
            return json.dumps({"job_id": job.job_id, "status": "running"})
        wait = timeout_s if timeout_s is not None else self.bash_auto_bg_s
        wait = max(0.05, min(float(wait), self.bash_max_timeout_s))
        try:
            exit_code = proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            if len(self.jobs) < self.jobs_limit:
                job = self._register(proc, log_path, command)
                return json.dumps(
                    {
                        "job_id": job.job_id,
                        "status": "running",
                        "message": "still running in background; use bash_output or kill_job",
                    }
                )
            self._kill_process(proc)
            text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
            return json.dumps(
                {
                    "status": "killed",
                    "exit_code": proc.poll(),
                    "output": self._tail(text),
                    "message": "job limit reached",
                }
            )
        text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
        return json.dumps({"exit_code": exit_code, "output": self._tail(text)})

    def _register(self, proc: subprocess.Popen[bytes], log_path: Path, command: str) -> _Job:
        job_id = f"job{len(self.jobs) + 1}"
        job = _Job(job_id=job_id, proc=proc, log_path=log_path, offset=0, command=command)
        self.jobs[job_id] = job
        return job

    def _require_job(self, job_id: str) -> _Job:
        job = self.jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None:
            raise ToolError(f"unknown job: {job_id}")
        return job

    def _tool_bash_output(self, job_id: str) -> str:
        job = self._require_job(job_id)
        text = job.log_path.read_text(encoding="utf-8", errors="replace") if job.log_path.exists() else ""
        chunk = text[job.offset :]
        job.offset = len(text)
        running = job.proc.poll() is None
        payload: dict[str, Any] = {
            "job_id": job.job_id,
            "status": "running" if running else "exited",
            "output": self._tail(chunk),
        }
        if not running:
            payload["exit_code"] = job.proc.returncode
        return json.dumps(payload)

    def _tool_kill_job(self, job_id: str) -> str:
        job = self._require_job(job_id)
        self._kill_process(job.proc)
        return json.dumps({"job_id": job.job_id, "status": "killed", "exit_code": job.proc.poll()})

    def _kill_process(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), 15)
        except (ProcessLookupError, PermissionError):
            proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            proc.wait(timeout=2)

    def _tool_read_file(self, path: str, max_chars: int = 20000) -> str:
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError("file not found")
        text = target.read_text(encoding="utf-8", errors="replace")
        truncated = False
        if isinstance(max_chars, int) and max_chars > 0 and len(text) > max_chars:
            text = text[:max_chars]
            truncated = True
        return json.dumps({"content": text, "truncated": truncated}, ensure_ascii=False)

    def _tool_write_file(self, path: str, content: str) -> str:
        if not isinstance(content, str):
            raise ToolError("content must be a string")
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return json.dumps({"ok": True, "bytes": len(content.encode("utf-8"))})

    def _tool_edit_file(self, path: str, old: str, new: str) -> str:
        if not isinstance(old, str) or not old:
            raise ToolError("old must be a non-empty string")
        if not isinstance(new, str):
            raise ToolError("new must be a string")
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError("file not found")
        text = target.read_text(encoding="utf-8", errors="replace")
        if old not in text:
            raise ToolError("old text not found")
        target.write_text(text.replace(old, new, 1), encoding="utf-8")
        return json.dumps({"ok": True, "replaced": 1})

    def _tool_list_dir(self, path: str = ".") -> str:
        target = self._resolve(path)
        if not target.is_dir():
            raise ToolError("directory not found")
        entries = []
        for item in sorted(target.iterdir(), key=lambda p: p.name):
            entries.append(item.name + ("/" if item.is_dir() else ""))
        return json.dumps({"entries": entries}, ensure_ascii=False)

    def _tool_submit_flag(self, flag: str) -> str:
        flag = self._require_str(flag, "flag")
        if self.platform is None:
            raise ToolError("platform submit is not configured")
        try:
            result = self.platform.submit_flag(self.challenge, flag.strip())
        except PlatformError as exc:
            return json.dumps({"error": str(exc)[:300]}, ensure_ascii=False)
        return json.dumps(result.to_dict(), ensure_ascii=False)

    def _tool_target_info(self) -> str:
        if self.platform is None:
            raise ToolError("target_info is not configured")
        try:
            return json.dumps(self.platform.target_info(self.challenge), ensure_ascii=False)
        except PlatformError as exc:
            return json.dumps({"error": str(exc)[:300]}, ensure_ascii=False)

    def _tail(self, text: str) -> str:
        if len(text) <= MAX_TOOL_OUTPUT_CHARS:
            return text
        return text[-MAX_TOOL_OUTPUT_CHARS:]
