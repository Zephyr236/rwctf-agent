"""Online environment controller owned by the Dispatcher."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from arena.platform.base import PlatformClient


@dataclass
class EnvRecord:
    status: str = "idle"
    started_at: float | None = None
    retry_after: float = 0.0
    epoch: int = 0
    last_error: str = ""
    desired: bool = False


class OnlineEnvController:
    def __init__(
        self,
        platform: PlatformClient,
        *,
        max_online: int,
        env_duration_s: float,
        retry_s: float = 10.0,
        clock: Callable[[], float] = time.time,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        spawn_threads: bool = True,
    ) -> None:
        self.platform = platform
        self.max_online = max(0, int(max_online))
        self.env_duration_s = float(env_duration_s)
        self.retry_s = float(retry_s)
        self.clock = clock
        self._on_event = on_event
        self.spawn_threads = spawn_threads
        self._lock = threading.RLock()
        self._states: dict[str, EnvRecord] = {}
        self._threads: list[threading.Thread] = []

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(name, payload)

    def _ensure(self, code: str) -> EnvRecord:
        if code not in self._states:
            self._states[code] = EnvRecord()
        return self._states[code]

    def _launch(self, target: Callable[..., None], *args: Any) -> None:
        thread = threading.Thread(target=target, args=args, daemon=True)
        self._threads.append(thread)
        thread.start()

    def reconcile(self, desired: Iterable[str]) -> None:
        wanted: list[str] = []
        for code in desired:
            if code not in wanted:
                wanted.append(code)
        wanted = wanted[: self.max_online]
        wanted_set = set(wanted)
        with self._lock:
            for code, rec in self._states.items():
                rec.desired = code in wanted_set
            for code in wanted:
                self._ensure(code).desired = True
            now = self.clock()
            for code, rec in list(self._states.items()):
                if rec.status == "ready":
                    if code not in wanted_set:
                        self._schedule_close_locked(code, "not desired")
                    elif rec.started_at is not None and now - rec.started_at >= self.env_duration_s:
                        rec.status = "expired"
                        self._schedule_close_locked(code, "expired")
                elif rec.status == "close_failed" and now >= rec.retry_after:
                    self._schedule_close_locked(code, "retry close")
            active = sum(
                1 for rec in self._states.values() if rec.status in ("ready", "starting", "closing", "close_failed")
            )
            free_slots = max(0, self.max_online - active)
            for code in wanted:
                if free_slots <= 0:
                    break
                rec = self._ensure(code)
                if rec.status in ("ready", "starting", "closing", "expired"):
                    continue
                if rec.status in ("idle", "failed") and now >= rec.retry_after:
                    self._start_locked(code)
                    free_slots -= 1

    def _start_locked(self, code: str) -> None:
        rec = self._ensure(code)
        rec.status = "starting"
        rec.last_error = ""
        if self.spawn_threads:
            self._launch(self._do_start, code)
        else:
            self._do_start(code)

    def _do_start(self, code: str) -> None:
        try:
            self.platform.start_env(code)
        except Exception as exc:
            with self._lock:
                rec = self._ensure(code)
                rec.status = "failed"
                rec.last_error = str(exc)[:200]
                rec.retry_after = self.clock() + self.retry_s
                self._emit("env_start_failed", {"code": code, "error": rec.last_error})
            return
        close_now = False
        with self._lock:
            rec = self._ensure(code)
            if rec.status != "starting":
                return
            if rec.desired:
                rec.status = "ready"
                rec.started_at = self.clock()
                rec.epoch += 1
                rec.retry_after = 0.0
                rec.last_error = ""
                self._emit("env_start", {"code": code, "epoch": rec.epoch})
            else:
                rec.status = "closing"
                close_now = True
        if close_now:
            self._do_close(code, "not desired")

    def _schedule_close_locked(self, code: str, reason: str) -> None:
        rec = self._ensure(code)
        rec.status = "closing"
        if self.spawn_threads:
            self._launch(self._do_close, code, reason)
        else:
            self._do_close(code, reason)

    def _do_close(self, code: str, reason: str) -> None:
        error = ""
        try:
            self.platform.close_env(code)
        except Exception as exc:
            error = str(exc)[:200]
        with self._lock:
            rec = self._ensure(code)
            if error:
                rec.status = "close_failed"
                rec.last_error = error
                rec.retry_after = self.clock() + self.retry_s
            else:
                rec.status = "idle"
                rec.started_at = None
                rec.retry_after = self.clock() + self.retry_s
                rec.last_error = ""
            self._emit("env_stop", {"code": code, "reason": reason, "error": error})

    def state_view(self) -> dict[str, dict[str, Any]]:
        now = self.clock()
        with self._lock:
            result: dict[str, dict[str, Any]] = {}
            for code, rec in self._states.items():
                elapsed = None
                remaining = None
                if rec.status == "ready" and rec.started_at is not None:
                    elapsed = max(0.0, now - rec.started_at)
                    remaining = max(0.0, self.env_duration_s - elapsed)
                result[code] = {
                    "status": rec.status,
                    "started_at": rec.started_at,
                    "elapsed_s": elapsed,
                    "remaining_s": remaining,
                    "epoch": rec.epoch,
                    "last_error": rec.last_error,
                }
            return result

    def close_all(self) -> None:
        with self._lock:
            for rec in self._states.values():
                rec.desired = False
            for code, rec in list(self._states.items()):
                if rec.status in ("ready", "failed", "expired", "close_failed"):
                    self._schedule_close_locked(code, "shutdown")
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout=5)
        with self._lock:
            leftover = [
                code
                for code, rec in self._states.items()
                if rec.status in ("ready", "failed", "expired", "close_failed", "closing")
            ]
        for code in leftover:
            self._do_close(code, "shutdown")
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
