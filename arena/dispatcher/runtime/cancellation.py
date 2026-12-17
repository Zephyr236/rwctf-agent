"""任务取消令牌：项目退出 active 或 deadline 时终止对应 Worker 进程。"""

from __future__ import annotations

import threading

from arena.dispatcher.runtime.process import ExecProcess


class TaskCancellation:
    """线程安全取消状态，可挂接/解挂一个正在运行的 ExecProcess。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: ExecProcess | None = None
        self._reason: str | None = None

    def attach_process(self, process: ExecProcess | None) -> None:
        """挂接进程；若取消已先发生则立即补发 cancel，避免新挂接进程漏掉取消信号。"""
        with self._lock:
            self._process = process
            reason = self._reason
        if process is not None and reason is not None:
            process.cancel(reason)

    def cancel(self, reason: str) -> bool:
        """标记取消并终止当前进程；首次取消返回 True，重复取消返回 False。"""
        with self._lock:
            already_cancelled = self._reason is not None
            if not already_cancelled:
                self._reason = reason
            process = self._process
        if process is not None:
            process.cancel(reason)
        return not already_cancelled

    @property
    def is_cancelled(self) -> bool:
        return self.reason is not None

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason
