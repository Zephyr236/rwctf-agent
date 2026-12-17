"""Worker agent 循环：在 workspace 内与模型多轮工具交互，持久化 session 并输出最终 JSON 文本。"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any

from arena.worker.prompts import SYSTEM_PROMPT
from arena.worker.tools import WorkerTools


class WorkerAgent:
    """单任务 agent：messages 持久化到 session 文件，支持同一 session 的 conclude 续跑。"""

    def __init__(
        self,
        workdir: Path,
        session_id: str,
        model_client: Any,
        tools: WorkerTools,
        *,
        system_prompt: str = SYSTEM_PROMPT,
        max_turns: int = 200,
        model_timeout_s: float | None = None,
    ) -> None:
        self.workdir = Path(workdir).resolve()
        self.session_id = session_id
        self.model = model_client
        self.tools = tools
        self.system_prompt = system_prompt
        self.max_turns = max(1, int(max_turns))
        self.model_timeout_s = model_timeout_s
        self._lock = threading.Lock()
        self.session_path = self.workdir / ".arena" / "sessions" / f"{session_id}.json"

    def _load_messages(self, resume: bool) -> list[dict[str, Any]]:
        if resume and self.session_path.exists():
            try:
                data = json.loads(self.session_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return []
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
        return []

    def _save_messages(self, messages: list[dict[str, Any]]) -> None:
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.session_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(messages, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.session_path)

    def _complete_turn(self, response: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("model response has no choices")
        first = choices[0]
        if not isinstance(first, dict) or not isinstance(first.get("message"), dict):
            raise ValueError("model response has no message")
        message = first["message"]
        content = message.get("content")
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list):
            tool_calls = []
        return content, tool_calls

    def _run_tool_call(self, call: dict[str, Any]) -> str:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            return json.dumps({"error": "malformed tool call"})
        name = str(function.get("name") or "")
        raw_args = function.get("arguments")
        if isinstance(raw_args, dict):
            args: Any = raw_args
        else:
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else {}
            except json.JSONDecodeError:
                return json.dumps({"error": "invalid JSON arguments for tool call"})
        return self.tools.execute(name, args)

    def run(self, prompt: str, *, resume: bool = False) -> str:
        """执行一轮对话直到模型返回无工具调用的最终文本；返回最后 assistant 文本。"""
        with self._lock:
            messages = self._load_messages(resume)
            if not messages:
                messages = [{"role": "system", "content": self.system_prompt}]
            messages.append({"role": "user", "content": prompt})
            self._save_messages(messages)
            last_content = ""
            for _ in range(self.max_turns):
                response = self.model.chat(
                    messages,
                    tools=self.tools.schemas(),
                    tool_choice="auto",
                    timeout_s=self.model_timeout_s,
                )
                content, tool_calls = self._complete_turn(response)
                assistant: dict[str, Any] = {"role": "assistant", "content": content}
                if tool_calls:
                    assistant["tool_calls"] = tool_calls
                messages.append(assistant)
                self._save_messages(messages)
                last_content = content
                if not tool_calls:
                    return content
                for call in tool_calls:
                    result = self._run_tool_call(call)
                    call_id = str(call.get("id") or "") if isinstance(call, dict) else ""
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
                    self._save_messages(messages)
            print(f"worker agent reached max_turns={self.max_turns}", file=sys.stderr)
            return last_content
