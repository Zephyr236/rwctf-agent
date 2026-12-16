"""solver 工具集：bash、工作目录内文件、图、Hint 与平台提交。

按任务类型（bootstrap/explore/reason）过滤可用工具；文件工具限制在 workdir 内；
平台调用只走本地代理，solver 不持有平台 token（INV-8）。
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arena.config import SolverConfig
from arena.graph.client import GraphClient
from arena.graph.store import GraphError
from arena.platform.base import PlatformClient, PlatformError

COMMON_TOOLS = (
    "bash",
    "bash_output",
    "kill_job",
    "read_file",
    "write_file",
    "edit_file",
    "list_dir",
    "read_graph",
    "hint_add",
    "submit_flag",
    "target_info",
)
# 只有收尾动作类工具可以结束当前任务；其他工具须在收尾前调用。
FINAL_TOOLS = {
    "bootstrap": ("conclude_fact", "release_intent"),
    "explore": ("conclude_fact", "release_intent"),
    "reason": ("complete_project", "declare_intent", "declare_intents", "noop"),
}
# bootstrap/explore 可在任务中途调用，用于把独立子问题丢给其他 solver（不会结束任务）。
MID_TASK_TOOLS = ("declare_intent", "declare_intents")


class ToolError(Exception):
    """Raised when a tool call cannot be executed."""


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


def tool_schemas(task_kind: str) -> list[dict[str, Any]]:
    if task_kind not in FINAL_TOOLS:
        raise ValueError(f"unknown task kind: {task_kind!r}")
    common = [
        _fn(
            "bash",
            "Run a shell command in the working directory. Long-running commands move to the background as jobN.",
            {
                "command": {"type": "string", "description": "shell command"},
                "timeout_s": {"type": "number", "description": "max seconds to wait before backgrounding"},
                "background": {"type": "boolean", "description": "start directly in background"},
            },
            ["command"],
        ),
        _fn("bash_output", "Read output from a background job.", {"job_id": {"type": "string"}}, ["job_id"]),
        _fn("kill_job", "Kill a background job.", {"job_id": {"type": "string"}}, ["job_id"]),
        _fn(
            "read_file",
            "Read a file inside the working directory.",
            {"path": {"type": "string"}, "max_chars": {"type": "integer"}},
            ["path"],
        ),
        _fn(
            "write_file",
            "Write a file inside the working directory.",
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
        _fn("read_graph", "Return the full Challenge Graph snapshot of this challenge."),
        _fn(
            "hint_add",
            "Add a short strategy or situation hint to the graph.",
            {"content": {"type": "string"}},
            ["content"],
        ),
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
    declare_tools = [
        _fn(
            "declare_intent",
            "Declare a new exploration Intent from existing Fact ids so another solver can pick it up.",
            {
                "from_facts": {"type": "array", "items": {"type": "string"}},
                "description": {"type": "string"},
            },
            ["from_facts", "description"],
        ),
        _fn(
            "declare_intents",
            "Declare multiple independent exploration Intents in one call so several solvers can work in parallel.",
            {
                "intents": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "from_facts": {"type": "array", "items": {"type": "string"}},
                            "description": {"type": "string"},
                        },
                        "required": ["from_facts", "description"],
                    },
                }
            },
            ["intents"],
        ),
    ]
    if task_kind == "reason":
        finals = [
            _fn(
                "complete_project",
                "Mark the challenge goal as satisfied by the given Fact ids.",
                {
                    "from_facts": {"type": "array", "items": {"type": "string"}},
                    "description": {"type": "string"},
                },
                ["from_facts", "description"],
            ),
            *declare_tools,
            _fn("noop", "End the reason task without changing the graph."),
        ]
        read_graph_schema = _fn("read_graph", "Return the full Challenge Graph snapshot of this challenge.")
        return [read_graph_schema, *finals]
    if task_kind in ("bootstrap", "explore"):
        finals = [
            _fn(
                "conclude_fact",
                "Finish this task: record an objective conclusion Fact for the held Intent. "
                "If the conclusion proves the goal is met, also pass complete_from (existing Fact ids, "
                "or ['self'] to use the Fact created by this call) and complete_description.",
                {
                    "description": {"type": "string", "description": "objective conclusion"},
                    "complete_from": {"type": "array", "items": {"type": "string"}},
                    "complete_description": {"type": "string"},
                },
                ["description"],
            ),
            _fn(
                "release_intent",
                "Release the held Intent without writing a Fact (only for hard failures).",
                {"reason": {"type": "string"}},
            ),
        ]
        return common + declare_tools + finals
    return common + declare_tools + finals


class SolverTools:
    """单个任务的工具执行器：管理 bash 后台任务、工作目录边界与 final action。"""

    def __init__(
        self,
        *,
        workdir: str | Path,
        challenge: str,
        worker_id: str,
        graph: GraphClient,
        platform: PlatformClient | None,
        intent_id: str | None,
        task_kind: str,
        config: SolverConfig,
        output_limit: int = 6000,
        job_poll_s: float = 0.1,
    ) -> None:
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.challenge = challenge
        self.worker_id = worker_id
        self.graph = graph
        self.platform = platform
        self.intent_id = intent_id
        self.task_kind = task_kind
        if task_kind not in FINAL_TOOLS:
            raise ValueError(f"unknown task kind: {task_kind!r}")
        self.config = config
        self.output_limit = output_limit
        self.job_poll_s = job_poll_s
        self.jobs_dir = self.workdir / ".arena_jobs"
        self.jobs_dir.mkdir(exist_ok=True)
        self.jobs: dict[str, _Job] = {}
        self._job_seq = 0
        self.final_action: str | None = None
        self.final_result: dict[str, Any] | None = None

    def allowed_tools(self) -> tuple[str, ...]:
        """返回当前任务类型可用工具；reason 只保留读图与最终动作，迫使模型尽快做调度决策。"""
        if self.task_kind == "reason":
            return ("read_graph",) + FINAL_TOOLS["reason"]
        extra = MID_TASK_TOOLS
        return COMMON_TOOLS + extra + FINAL_TOOLS[self.task_kind]

    def dispatch(self, name: str, arguments: Any) -> str:
        """校验工具属于当前任务类型后分派到 _tool_*，并把异常统一转换为 ToolError。"""
        if name not in self.allowed_tools():
            raise ToolError(f"tool not allowed in {self.task_kind}: {name}")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ToolError("tool arguments must be a JSON object")
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:  # pragma: no cover - allowed_tools and handlers stay in sync
            raise ToolError(f"unknown tool: {name}")
        try:
            result = handler(**arguments)
        except TypeError as exc:
            raise ToolError(f"invalid arguments for {name}: {exc}") from exc
        except ToolError:
            raise
        except GraphError as exc:
            raise ToolError(f"graph error: {exc}") from exc
        except PlatformError as exc:
            raise ToolError(f"platform error: {exc}") from exc
        return result

    def close(self) -> None:
        """清理仍在运行的后台 bash 子进程（任务结束/超时/退出时调用）。"""
        for job in list(self.jobs.values()):
            self._kill(job.proc)
        self.jobs.clear()

    # -- bash -------------------------------------------------------------
    def _tail(self, text: str) -> str:
        if len(text) <= self.output_limit:
            return text
        return "...(truncated)...\n" + text[-self.output_limit :]

    def _read_job_log(self, job: _Job) -> str:
        try:
            return job.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _start_proc(self, command: str, log_path: Path) -> subprocess.Popen[bytes]:
        with open(log_path, "wb") as handle:
            return subprocess.Popen(
                command,
                shell=True,
                cwd=self.workdir,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def _register(self, proc: subprocess.Popen[bytes], log_path: Path, command: str) -> _Job:
        self._job_seq += 1
        job_id = f"job{self._job_seq}"
        job = _Job(job_id=job_id, proc=proc, log_path=log_path, offset=0, command=command)
        self.jobs[job_id] = job
        return job

    def _kill(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            proc.terminate()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)

    def _tool_bash(self, command: str, timeout_s: float | None = None, background: bool = False) -> str:
        """运行 bash；超过自动转后台时限则返回 job_id；后台数量达上限时杀掉并返回输出。"""
        if not isinstance(command, str) or not command.strip():
            raise ToolError("command must be a non-empty string")
        if timeout_s is not None and (not isinstance(timeout_s, (int, float)) or timeout_s <= 0):
            raise ToolError("timeout_s must be a positive number")
        log_path = self.jobs_dir / f"pending-{time.time_ns()}.log"
        proc = self._start_proc(command, log_path)
        if background:
            job = self._register(proc, log_path, command)
            return json.dumps({"job_id": job.job_id, "status": "running"})
        wait = timeout_s if timeout_s is not None else self.config.bash_auto_bg_s
        wait = max(0.05, min(float(wait), self.config.bash_max_timeout_s))
        try:
            exit_code = proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            if len(self.jobs) < self.config.jobs_limit:
                job = self._register(proc, log_path, command)
                return json.dumps(
                    {
                        "job_id": job.job_id,
                        "status": "running",
                        "message": "still running in background; use bash_output or kill_job",
                    }
                )
            self._kill(proc)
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

    def _require_job(self, job_id: str) -> _Job:
        job = self.jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None:
            raise ToolError(f"unknown job: {job_id}")
        return job

    def _job_status(self, job: _Job) -> tuple[str, int | None]:
        code = job.proc.poll()
        return ("exited" if code is not None else "running"), code

    def _tool_bash_output(self, job_id: str) -> str:
        """读取后台 job 自上次读取后的增量输出与当前状态。"""
        job = self._require_job(job_id)
        text = self._read_job_log(job)
        chunk = text[job.offset :]
        job.offset = len(text)
        status, code = self._job_status(job)
        return json.dumps({"job_id": job.job_id, "status": status, "exit_code": code, "output": self._tail(chunk)})

    def _tool_kill_job(self, job_id: str) -> str:
        """杀掉后台 job 进程组并返回未读输出。"""
        job = self._require_job(job_id)
        self._kill(job.proc)
        text = self._read_job_log(job)
        chunk = text[job.offset :]
        job.offset = len(text)
        return json.dumps(
            {"job_id": job.job_id, "status": "killed", "exit_code": job.proc.poll(), "output": self._tail(chunk)}
        )

    # -- files ------------------------------------------------------------
    def _resolve(self, path: str, *, must_exist: bool = False) -> Path:
        """解析路径并限制在 workdir 内；越界抛 ToolError，must_exist 时要求存在。"""
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path must be a non-empty string")
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.workdir / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.workdir):
            raise ToolError("path escapes the working directory")
        if must_exist and not resolved.exists():
            raise ToolError(f"path not found: {path}")
        return resolved

    def _tool_read_file(self, path: str, max_chars: int = 8000) -> str:
        """读取 workdir 内文本文件，按 max_chars（最大 50000）截断。"""
        resolved = self._resolve(path, must_exist=True)
        if resolved.is_dir():
            raise ToolError("path is a directory")
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ToolError(f"cannot read file: {exc}") from exc
        limit = max(1, min(int(max_chars), 50000))
        if len(text) > limit:
            return text[:limit] + f"\n...(truncated, total {len(text)} chars)"
        return text

    def _tool_write_file(self, path: str, content: str) -> str:
        """在 workdir 内写文件（自动创建父目录），返回相对路径与字节数。"""
        if not isinstance(content, str):
            raise ToolError("content must be a string")
        resolved = self._resolve(path)
        if resolved.is_dir():
            raise ToolError("path is a directory")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        try:
            resolved.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise ToolError(f"cannot write file: {exc}") from exc
        rel = str(resolved.relative_to(self.workdir))
        return json.dumps({"path": rel, "bytes_written": len(content.encode("utf-8"))})

    def _tool_edit_file(self, path: str, old: str, new: str) -> str:
        """在 workdir 内替换首次出现的 old 为 new，返回结果 JSON。"""
        if not isinstance(old, str) or not old:
            raise ToolError("old must be a non-empty string")
        if not isinstance(new, str):
            raise ToolError("new must be a string")
        resolved = self._resolve(path, must_exist=True)
        try:
            text = resolved.read_text(encoding="utf-8")
        except OSError as exc:
            raise ToolError(f"cannot read file: {exc}") from exc
        if old not in text:
            raise ToolError("old text not found")
        resolved.write_text(text.replace(old, new, 1), encoding="utf-8")
        return json.dumps({"path": str(resolved.relative_to(self.workdir)), "replaced": 1})

    def _tool_list_dir(self, path: str = ".") -> str:
        """列出 workdir 内目录项（最多 200 条）。"""
        resolved = self._resolve(path, must_exist=True)
        if resolved.is_file():
            return json.dumps([{"name": resolved.name, "type": "file", "size": resolved.stat().st_size}])
        entries = []
        for item in sorted(resolved.iterdir(), key=lambda p: p.name)[:200]:
            try:
                size = 0 if item.is_dir() else item.stat().st_size
            except OSError:
                size = 0
            entries.append({"name": item.name, "type": "dir" if item.is_dir() else "file", "size": size})
        return json.dumps(entries)

    # -- graph / platform -------------------------------------------------
    def _tool_read_graph(self) -> str:
        """以 YAML 返回当前题图快照。"""
        return str(self.graph.export(self.challenge, "yaml"))

    def _tool_hint_add(self, content: str) -> str:
        """向当前题图追加一条 Hint。"""
        if not isinstance(content, str) or not content.strip():
            raise ToolError("content must be a non-empty string")
        hint = self.graph.add_hint(self.challenge, content, self.worker_id)
        return json.dumps(hint, ensure_ascii=False)

    def _tool_submit_flag(self, flag: str) -> str:
        """经本地平台代理提交 flag 并返回校验结果 JSON；不自动启动环境（环境由 Dispatcher 控制）。"""
        if not isinstance(flag, str) or not flag.strip():
            raise ToolError("flag must be a non-empty string")
        if self.platform is None:
            raise ToolError("platform submit is not configured")
        result = self.platform.submit_flag(self.challenge, flag.strip())
        return json.dumps(result.to_dict(), ensure_ascii=False)

    def _tool_target_info(self) -> str:
        """向平台查询本题当前目标地址/容器状态；环境重建后地址可能变化，需重新查询。"""
        getter = getattr(self.platform, "target_info", None)
        if not callable(getter):
            raise ToolError("target_info is not available")
        info = getter(self.challenge)
        if not isinstance(info, dict):
            raise ToolError("invalid target_info response")
        return json.dumps(info, ensure_ascii=False)

    def _require_platform_completed(self) -> None:
        """完成项目前必须得到平台确认（is_completed），防止未拿到 flag 就误标完成。"""
        checker = getattr(self.platform, "challenge_completed", None)
        if not callable(checker):
            raise ToolError("platform completion check is not configured")
        try:
            completed = bool(checker(self.challenge))
        except PlatformError as exc:
            raise ToolError(f"platform completion check failed: {exc}") from exc
        if not completed:
            raise ToolError("platform has not confirmed this challenge is completed; submit the correct flag first")

    def _require_final(self, expected: str) -> None:
        if self.final_action is not None:
            raise ToolError("task already finished")
        if self.task_kind not in expected:
            raise ToolError(f"tool not allowed in {self.task_kind}")

    def _tool_conclude_fact(
        self,
        description: str,
        complete_from: list[str] | None = None,
        complete_description: str | None = None,
    ) -> str:
        """结束 bootstrap/explore：追加 Fact 并结论 Intent；complete_from 中 self/new/this 指新 Fact。"""
        self._require_final("bootstrap,explore")
        if not isinstance(description, str) or not description.strip():
            raise ToolError("description must be a non-empty string")
        if complete_from is not None:
            if not isinstance(complete_from, list) or not complete_from:
                raise ToolError("complete_from must be a non-empty list of Fact ids")
            if not isinstance(complete_description, str) or not complete_description.strip():
                raise ToolError("complete_description is required when complete_from is set")
        if self.intent_id is None:  # pragma: no cover - holders always pass an intent id
            raise ToolError("no intent is held")
        if complete_from is not None:
            self._require_platform_completed()
        concluded = self.graph.conclude_intent(self.challenge, self.intent_id, self.worker_id, description.strip())
        completion = None
        if complete_from is not None:
            new_fact_id = concluded["fact"]["id"]
            resolved = [new_fact_id if fid in ("self", "new", "this") else fid for fid in complete_from]
            completion = self.graph.complete_project(
                self.challenge, resolved, str(complete_description).strip(), self.worker_id
            )
        self.final_action = "conclude"
        self.final_result = {
            "fact": concluded["fact"],
            "intent": concluded["intent"],
            "completion": completion,
        }
        return json.dumps(self.final_result, ensure_ascii=False)

    def _tool_release_intent(self, reason: str = "") -> str:
        """放弃当前 Intent：释放认领并记录原因。"""
        self._require_final("bootstrap,explore")
        if self.intent_id is None:  # pragma: no cover
            raise ToolError("no intent is held")
        result = self.graph.release_intent(self.challenge, self.intent_id, self.worker_id)
        self.final_action = "release"
        self.final_result = {"intent": result, "reason": str(reason)}
        return json.dumps(self.final_result, ensure_ascii=False)

    def _tool_complete_project(self, from_facts: list[str], description: str) -> str:
        """reason 收尾：基于已有 Fact 写入指向 goal 的完成边并完成项目；须平台确认完成。"""
        self._require_final("reason")
        if not isinstance(from_facts, list) or not from_facts:
            raise ToolError("from_facts must be a non-empty list")
        if not isinstance(description, str) or not description.strip():
            raise ToolError("description must be a non-empty string")
        self._require_platform_completed()
        result = self.graph.complete_project(self.challenge, from_facts, description.strip(), self.worker_id)
        self.final_action = "complete"
        self.final_result = result
        return json.dumps(result, ensure_ascii=False)

    def _declare_gate(self) -> bool:
        """判断声明 Intent 是否结束当前任务（reason 中为收尾动作，bootstrap/explore 中为中途工具）。"""
        if self.task_kind == "reason":
            self._require_final("reason")
            return True
        if self.task_kind in ("bootstrap", "explore"):
            if self.final_action is not None:
                raise ToolError("task already finished")
            return False
        raise ToolError(f"tool not allowed in {self.task_kind}")

    def _tool_declare_intent(self, from_facts: list[str], description: str) -> str:
        """基于已有 Fact 声明一条新的待认领 Intent；在 reason 中作为收尾动作，在 bootstrap/explore 中为中途工具。"""
        is_final = self._declare_gate()
        if not isinstance(from_facts, list) or not from_facts:
            raise ToolError("from_facts must be a non-empty list")
        if not isinstance(description, str) or not description.strip():
            raise ToolError("description must be a non-empty string")
        result = self.graph.create_intent(
            self.challenge, from_facts, description.strip(), creator=self.worker_id, worker=None
        )
        if is_final:
            self.final_action = "declare"
            self.final_result = result
        return json.dumps(result, ensure_ascii=False)

    def _tool_declare_intents(self, intents: list[dict[str, Any]]) -> str:
        """一次声明多条彼此独立的 Intent；在 reason 中作为收尾动作，在 bootstrap/explore 中为中途工具。"""
        is_final = self._declare_gate()
        if not isinstance(intents, list) or not intents or len(intents) > 4:
            raise ToolError("intents must be a list of 1-4 objects")
        parsed: list[tuple[list[str], str]] = []
        for item in intents:
            if not isinstance(item, dict):
                raise ToolError("each intent must be an object")
            from_facts = item.get("from_facts")
            description = item.get("description")
            if not isinstance(from_facts, list) or not from_facts:
                raise ToolError("each intent needs a non-empty from_facts list")
            if not isinstance(description, str) or not description.strip():
                raise ToolError("each intent needs a non-empty description")
            parsed.append(([str(fid) for fid in from_facts], description.strip()))
        created = [
            self.graph.create_intent(self.challenge, from_facts, description, creator=self.worker_id, worker=None)
            for from_facts, description in parsed
        ]
        result = {"intents": created}
        if is_final:
            self.final_action = "declare"
            self.final_result = result
        return json.dumps(result, ensure_ascii=False)

    def _tool_noop(self) -> str:
        """reason 收尾但不改动图（例如当前无需新 Intent）。"""
        self._require_final("reason")
        self.final_action = "noop"
        self.final_result = {"ok": True}
        return json.dumps(self.final_result)
