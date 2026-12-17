"""本地子进程执行封装：独立进程组、超时终止、取消与 stdout/stderr 采集。"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

LOG = logging.getLogger(__name__)

READ_CHUNK_SIZE = 65536
STREAM_JOIN_TIMEOUT_SECONDS = 5.0
FORCE_KILL_REAP_TIMEOUT_SECONDS = 2.0


@dataclass(slots=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False
    cancel_reason: str | None = None


@runtime_checkable
class ExecProcess(Protocol):
    """Worker 进程统一接口（便于测试替身与取消/心跳挂接）。"""

    def start(self) -> None: ...

    def communicate(self, timeout: float | None) -> ProcessResult: ...

    def kill(self) -> None: ...

    def cancel(self, reason: str) -> None: ...


class LocalProcess:
    """以独立进程组运行 Worker 命令，超时先 SIGTERM 再 SIGKILL。"""

    def __init__(
        self,
        command: list[str],
        cwd: str,
        env: dict[str, str],
        timeout_seconds: float | None = None,
        term_grace_seconds: float = 5.0,
        *,
        user: int | None = None,
        group: int | None = None,
    ) -> None:
        self.command = command
        self.env = env
        self._cwd = cwd
        self._timeout_seconds = timeout_seconds
        self._term_grace = max(1.0, float(term_grace_seconds))
        self._user = user
        self._group = group
        self._process: subprocess.Popen[str] | None = None
        self._stdout_chunks: list[str] = []
        self._stderr_chunks: list[str] = []
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._timed_out = False
        self._cancel_reason: str | None = None
        self._kill_lock = threading.Lock()

    def start(self) -> None:
        kwargs: dict[str, object] = {
            "cwd": self._cwd,
            "env": self.env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "start_new_session": True,
        }
        if self._user is not None:
            kwargs["user"] = self._user
        if self._group is not None:
            kwargs["group"] = self._group
        self._process = subprocess.Popen(self.command, **kwargs)  # type: ignore[arg-type]
        self._stdout_thread = threading.Thread(
            target=_drain, args=(self._process.stdout, self._stdout_chunks), daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=_drain, args=(self._process.stderr, self._stderr_chunks), daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def communicate(self, timeout: float | None) -> ProcessResult:
        """等待进程结束；构造时配置的 timeout_seconds 优先于调用参数 timeout。

        超时后终止进程组再回收，若仍无法取得退出码则返回 137（SIGKILL/强制终止约定）。
        """
        assert self._process is not None
        wait_for = float(self._timeout_seconds) if self._timeout_seconds is not None else timeout
        try:
            self._process.wait(timeout=wait_for)
        except subprocess.TimeoutExpired:
            self._timed_out = True
            self._terminate()
        with suppress(subprocess.TimeoutExpired):
            self._process.wait(timeout=FORCE_KILL_REAP_TIMEOUT_SECONDS)
        if self._stdout_thread is not None:
            self._stdout_thread.join(timeout=STREAM_JOIN_TIMEOUT_SECONDS)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=STREAM_JOIN_TIMEOUT_SECONDS)
        returncode = self._process.returncode
        if returncode is None:
            returncode = 137 if self._timed_out else 1
        return ProcessResult(
            returncode=returncode,
            stdout="".join(self._stdout_chunks),
            stderr="".join(self._stderr_chunks),
            timed_out=self._timed_out,
            cancelled=self._cancel_reason is not None,
            cancel_reason=self._cancel_reason,
        )

    def kill(self) -> None:
        self._terminate()

    def cancel(self, reason: str) -> None:
        if self._cancel_reason is None:
            self._cancel_reason = reason
        self._terminate()

    def _terminate(self) -> None:
        with self._kill_lock:
            process = self._process
            if process is None or process.poll() is not None:
                return
            _signal_group(process, signal.SIGTERM)
            try:
                process.wait(timeout=self._term_grace)
                return
            except subprocess.TimeoutExpired:
                pass
            _signal_group(process, signal.SIGKILL)


def _signal_group(process: subprocess.Popen[str], sig: int) -> None:
    try:
        os.killpg(os.getpgid(process.pid), sig)
    except (ProcessLookupError, PermissionError):
        with suppress(ProcessLookupError, PermissionError, ValueError):
            process.send_signal(sig)


def _drain(pipe: object, sink: list[str]) -> None:
    try:
        for chunk in iter(lambda: pipe.read(READ_CHUNK_SIZE), ""):  # type: ignore[attr-defined]
            sink.append(chunk)
    except (ValueError, OSError):
        pass
    finally:
        with suppress(Exception):
            pipe.close()  # type: ignore[attr-defined]
