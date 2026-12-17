"""Dispatcher 独占的在线环境控制器。

维护每题环境状态机（idle→starting→ready→closing→idle；到期置 expired 并关闭；失败进入 failed/close_failed 并冷却重试）
与平台并发名额核算：closing/close_failed 也占名额，且先调度关闭再启动新环境（INV-7）。
到期/主动关闭时可选地写 Hint 告知新地址或环境已重建，避免 solver 继续使用旧地址。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from arena.platform.base import PlatformClient

# Hint 文案前缀（runner 用它们判断是否需要回查并附加目标地址；集中定义避免分散字面量）。
HINT_ENV_RECREATED = "环境已重新创建"
HINT_ENV_CLOSED = "本环境已由调度器关闭"
HINT_ENV_EXPIRING = "环境达到运行时长上限"


@dataclass
class EnvRecord:
    """单题环境状态；started_at 用于到期回收，epoch 记录成功启动次数，retry_after 为冷却截止。"""

    status: str = "idle"
    started_at: float | None = None
    retry_after: float = 0.0
    epoch: int = 0
    last_error: str = ""
    desired: bool = False


class OnlineEnvController:
    """按期望集合启动/关闭在线环境并执行并发上限、到期与失败重试。"""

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
        on_hint: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.platform = platform
        self.max_online = max(0, int(max_online))
        self.env_duration_s = float(env_duration_s)
        self.retry_s = float(retry_s)
        self.clock = clock
        self._on_event = on_event
        self._on_hint = on_hint
        self.spawn_threads = spawn_threads
        self._lock = threading.RLock()
        self._states: dict[str, EnvRecord] = {}
        self._threads: list[threading.Thread] = []

    def _safe_hint(self, code: str, content: str) -> None:
        """写环境切换 Hint；失败不影响环境状态机。"""
        if self._on_hint is None:
            return
        try:
            self._on_hint(code, content, "dispatcher.envcontrol")
        except Exception:
            return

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
        """对齐期望环境集合：去重并截断到 max_online；先关旧/到期/重试项，再按空位启动。"""
        wanted: list[str] = []
        for code in desired:
            if code not in wanted:
                wanted.append(code)
        wanted = wanted[: self.max_online]
        wanted_set = set(wanted)
        with self._lock:
            for code, rec in list(self._states.items()):
                rec.desired = code in wanted_set
            for code in wanted:
                self._ensure(code).desired = True
            now = self.clock()
            for code, rec in list(self._states.items()):
                if rec.status == "ready":
                    if code not in wanted_set:
                        if self._on_hint is not None:
                            self._safe_hint(code, f"{HINT_ENV_CLOSED}（环境槽位轮换）。")
                        self._schedule_close_locked(code, "not desired")
                    elif (
                        self.env_duration_s > 0
                        and rec.started_at is not None
                        and now - rec.started_at >= self.env_duration_s
                    ):
                        rec.status = "expired"
                        if self._on_hint is not None:
                            self._safe_hint(
                                code, f"{HINT_ENV_EXPIRING}即将关闭并重建，请重新查询平台获取新的目标地址。"
                            )
                        self._schedule_close_locked(code, "expired")
                elif rec.status == "close_failed" and now >= rec.retry_after:
                    self._schedule_close_locked(code, "retry close")
            active = sum(
                1
                for rec in list(self._states.values())
                if rec.status in ("ready", "starting", "closing", "close_failed")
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
        """置为 starting 并同步/异步启动；调用方需持有锁。"""
        rec = self._ensure(code)
        rec.status = "starting"
        rec.last_error = ""
        if self.spawn_threads:
            self._launch(self._do_start, code)
        else:
            self._do_start(code)

    def _do_start(self, code: str) -> None:
        """调用平台启动；失败转 failed 并按 retry_s 冷却；若状态已变或不再 desired 则立即关闭。"""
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
            # 等待平台响应期间状态可能已被关闭流程/reconcile 改成 closing/idle 等；平台环境此时已真实启动，
            # 必须补一次关闭，否则会泄漏仍在占并发名额的环境。
            if rec.status != "starting":
                close_now = True
            elif rec.desired:
                rec.status = "ready"
                rec.started_at = self.clock()
                rec.epoch += 1
                rec.retry_after = 0.0
                rec.last_error = ""
                self._emit("env_start", {"code": code, "epoch": rec.epoch})
                if rec.epoch > 1 and self._on_hint is not None:
                    self._safe_hint(
                        code,
                        f"{HINT_ENV_RECREATED}（旧地址可能已失效），请重新查询平台获取新的目标地址。",
                    )
            else:
                rec.status = "closing"
                close_now = True
        if close_now:
            self._do_close(code, "not desired")

    def _schedule_close_locked(self, code: str, reason: str) -> None:
        """置为 closing 并同步/异步关闭；调用方需持有锁。"""
        rec = self._ensure(code)
        rec.status = "closing"
        if self.spawn_threads:
            self._launch(self._do_close, code, reason)
        else:
            self._do_close(code, reason)

    def _do_close(self, code: str, reason: str) -> None:
        """调用平台关闭；失败转 close_failed 等重试，成功回 idle 并重置 started_at。"""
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
                # 关闭成功后也保留冷却，避免同一轮立即重开同一环境。
                rec.retry_after = self.clock() + self.retry_s
                rec.last_error = ""
            self._emit("env_stop", {"code": code, "reason": reason, "error": error})

    def state_view(self) -> dict[str, dict[str, Any]]:
        """返回可 JSON 化的状态快照（已运行/剩余秒数、错误、epoch）供 Dispatcher 使用。"""
        now = self.clock()
        with self._lock:
            result: dict[str, dict[str, Any]] = {}
            for code, rec in list(self._states.items()):
                elapsed = None
                remaining = None
                if rec.status == "ready" and rec.started_at is not None:
                    elapsed = max(0.0, now - rec.started_at)
                    remaining = max(0.0, self.env_duration_s - elapsed) if self.env_duration_s > 0 else None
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
        """退出时关闭所有非 idle 环境（含 starting/closing/close_failed），等待线程后对遗留项同步补关。"""
        with self._lock:
            for rec in list(self._states.values()):
                rec.desired = False
            for code, rec in list(self._states.items()):
                if rec.status in ("ready", "failed", "expired", "close_failed"):
                    self._schedule_close_locked(code, "shutdown")
            threads = list(self._threads)
        # 必须在锁外 join：后台 _do_start/_do_close 线程会获取同一把 _lock，持锁等待会死锁。
        for thread in threads:
            thread.join(timeout=5)
        with self._lock:
            leftover = [
                code
                for code, rec in list(self._states.items())
                if rec.status in ("starting", "ready", "failed", "expired", "close_failed", "closing")
            ]
        for code in leftover:
            self._do_close(code, "shutdown")
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
