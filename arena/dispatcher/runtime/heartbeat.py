"""Intent / reason 租约心跳线程：按 Dispatcher interval 续租，失败时终止任务进程。"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from arena.dispatcher.runtime.process import ExecProcess

LOG = logging.getLogger(__name__)
# 瞬时心跳错误允许跨越 2 个心跳周期；超过宽限期仍未恢复则判定租约丢失并终止任务进程。
HEARTBEAT_FAILURE_GRACE_MULTIPLIER = 2


@dataclass(slots=True)
class HeartbeatFailure:
    status_code: int | None
    text: str


class HeartbeatLease:
    """周期性调用心跳回调；403/409 立即失败，瞬时错误超过宽限期也判定失败。"""

    def __init__(
        self,
        heartbeat: Callable[[], object],
        scope: str,
        worker_name: str,
        interval: float,
    ) -> None:
        self._heartbeat = heartbeat
        self._scope = scope
        self._worker_name = worker_name
        self._interval = max(0.05, float(interval))
        self._process: ExecProcess | None = None
        self._failure: HeartbeatFailure | None = None
        self._last_success_at = time.monotonic()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @classmethod
    def for_intent(
        cls, client: object, project_id: str, intent_id: str, worker_name: str, interval: float
    ) -> HeartbeatLease:
        def beat() -> object:
            api = getattr(client, "heartbeat_api", None)
            if callable(api):
                return api(project_id, intent_id, worker_name)
            return client.heartbeat(project_id, intent_id, worker_name)  # type: ignore[attr-defined]

        return cls(beat, f"project={project_id} intent={intent_id}", worker_name, interval)

    @classmethod
    def for_reason(cls, client: object, project_id: str, worker_name: str, interval: float) -> HeartbeatLease:
        def beat() -> object:
            api = getattr(client, "reason_heartbeat_api", None)
            if callable(api):
                return api(project_id, worker_name)
            return client.reason_heartbeat(project_id, worker_name)  # type: ignore[attr-defined]

        return cls(beat, f"project={project_id} reason", worker_name, interval)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1)

    def attach_process(self, process: ExecProcess | None) -> None:
        with self._lock:
            self._process = process

    @property
    def failure(self) -> HeartbeatFailure | None:
        return self._failure

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            result = self._heartbeat()
            status = int(getattr(result, "status_code", 0) or 0)
            text = str(getattr(result, "text", "") or "")
            if 200 <= status < 300:
                self._last_success_at = time.monotonic()
                continue
            if status in (403, 409):
                self._fail(status, text)
                return
            elapsed = time.monotonic() - self._last_success_at
            grace = self._interval * HEARTBEAT_FAILURE_GRACE_MULTIPLIER
            LOG.warning(
                "heartbeat transient failure scope=%s worker=%s status=%s elapsed=%.1fs grace=%.1fs",
                self._scope,
                self._worker_name,
                status,
                elapsed,
                grace,
            )
            if elapsed < grace:
                continue
            self._fail(status or None, text)
            return

    def _fail(self, status_code: int | None, text: str) -> None:
        self._failure = HeartbeatFailure(status_code, text)
        LOG.warning("heartbeat failed scope=%s worker=%s status=%s", self._scope, self._worker_name, status_code)
        with self._lock:
            process = self._process
        if process is not None:
            process.kill()
