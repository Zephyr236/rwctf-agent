"""Solver 进程池：按 Dispatcher 目标数量增删，并用内存安全阀放行。

solver 只继承白名单环境变量，独立进程组运行，OOM 优先级高于 runner 主进程。
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arena.config import DispatcherConfig
from arena.resources import ResourceProbe, set_oom_score_adj

# 显式白名单：平台 token/模型 key 等敏感变量绝不透传给 solver（INV-8）。
SAFE_ENV_KEYS = {
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "USER",
    "SHELL",
    "TERM",
    "PYTHONPATH",
    "ALL_PROXY",
    "all_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "ARENA_GRAPH_URL",
    "ARENA_GATEWAY_URL",
    "ARENA_MODEL_NAME",
    "ARENA_PLATFORM_PROXY_URL",
    "ARENA_ATTEMPT_DEADLINE",
    "ARENA_BOOTSTRAP_TIMEOUT_S",
    "ARENA_EXPLORE_TIMEOUT_S",
    "ARENA_REASON_TIMEOUT_S",
    "ARENA_WRAP_TIMEOUT_S",
    "ARENA_HEARTBEAT_INTERVAL_S",
    "ARENA_MAX_TURNS",
    "ARENA_BASH_AUTO_BG_S",
    "ARENA_BASH_MAX_TIMEOUT_S",
    "ARENA_IDLE_BACKOFF_S",
    "ARENA_JOBS_LIMIT",
    "ARENA_MODEL_TIMEOUT_S",
}


def _filter_solver_env(env: Mapping[str, str]) -> dict[str, str]:
    """只保留 SAFE_ENV_KEYS 中的变量；solver 因此拿不到平台凭据与模型密钥。"""
    return {key: value for key, value in env.items() if key in SAFE_ENV_KEYS}


@dataclass
class SolverHandle:
    """一个运行中的 solver 进程句柄（pid 用于 RSS 查询与 OOM 优先级设置）。"""

    worker_id: str
    challenge: str
    lane: int
    proc: Any
    workdir: Path
    started_at: float

    @property
    def pid(self) -> int:
        return int(self.proc.pid)


class SolverAllocator:
    """管理 solver 子进程生命周期与内存安全阀。

    内存预留/单 solver 估算默认动态计算（见 _reserve_mb/_per_solver_mb），swap 不参与预算；
    停止走 SIGTERM 宽限后 SIGKILL，信号发给整个进程组以清理 bash 子任务。
    """

    def __init__(
        self,
        *,
        solver_env: Mapping[str, str],
        python_executable: str,
        repo_root: Path,
        work_root: Path,
        probe: ResourceProbe,
        config: DispatcherConfig,
        challenge_order: Sequence[str],
        prepare_workdir: Callable[[str, Path], None] | None = None,
        clock: Callable[[], float] = time.time,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        popen_factory: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._env = _filter_solver_env(solver_env)
        self.python_executable = python_executable
        self.repo_root = Path(repo_root)
        self.work_root = Path(work_root)
        self.probe = probe
        self.config = config
        self.challenge_order = list(challenge_order)
        self._prepare = prepare_workdir or (lambda _code, path: path.mkdir(parents=True, exist_ok=True))
        self.clock = clock
        self._on_event = on_event
        self._popen = popen_factory or subprocess.Popen
        self._sleep = sleep
        self.active: dict[str, SolverHandle] = {}
        self._stopping: list[tuple[SolverHandle, float]] = []
        self._lanes: dict[str, int] = {}
        self._uid_offset = 0

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(name, payload)

    def _isolate_workdir(self, workdir: Path, log_path: Path, uid: int, gid: int) -> None:
        """把 workdir 交给该 solver 的独立 uid，限制父目录只能穿越、日志仅 root 可读。"""
        for parent in (self.work_root, workdir.parent):
            try:
                os.chmod(parent, 0o711)
            except OSError:
                continue
        for path in [workdir, *workdir.rglob("*")]:
            try:
                os.lchown(path, uid, gid)
            except OSError:
                continue
        with contextlib.suppress(OSError):
            os.chmod(workdir, 0o700)
        try:
            log_path.touch(exist_ok=True)
            os.chmod(log_path, 0o600)
        except OSError:
            pass

    def _spawn(self, code: str) -> SolverHandle:
        lane = self._lanes.get(code, 0)
        self._lanes[code] = lane + 1
        worker_id = f"solver-{code}-{lane}"
        workdir = self.work_root / code / f"lane-{lane}"
        self._prepare(code, workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        log_path = self.work_root / code / f"lane-{lane}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        command = [
            self.python_executable,
            "-m",
            "arena.solver.worker",
            "--challenge",
            code,
            "--lane",
            str(lane),
            "--worker-id",
            worker_id,
            "--workdir",
            str(workdir),
        ]
        env = dict(self._env)
        # 每个 solver 拥有独立的 HOME/TMPDIR，避免通过共享目录交换或读取文件（INV-6）。
        tmp_dir = workdir / ".tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        solver_uid: int | None = None
        solver_gid: int | None = None
        if self.config.solver_uid is not None:
            # 每个 solver 分配独立数字 uid/gid（不必在 /etc/passwd 中），互相读不到对方 workdir/日志/proc。
            offset = self._uid_offset
            self._uid_offset += 1
            solver_uid = self.config.solver_uid + offset
            solver_gid = self.config.solver_gid if self.config.solver_gid is not None else self.config.solver_uid
            solver_gid += offset
            self._isolate_workdir(workdir, log_path, solver_uid, solver_gid)
        env["HOME"] = str(workdir)
        env["TMPDIR"] = str(tmp_dir)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(self.repo_root) + (os.pathsep + existing if existing else "")
        extra: dict[str, Any] = {}
        if solver_uid is not None:
            extra["user"] = solver_uid
            extra["group"] = solver_gid
        # start_new_session 让 solver 与 bash 子任务同属一个进程组，停止时整组清理。
        try:
            with open(log_path, "ab") as log_handle:
                proc = self._popen(
                    command,
                    cwd=str(workdir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    **extra,
                )
        except (PermissionError, OSError):
            # 非 root 开发环境无法 setuid：退回到同 uid 运行，但仍保留独立 workdir/HOME/TMPDIR。
            if "user" not in extra and "group" not in extra:
                raise
            self._emit("solver_privilege_fallback", {"worker_id": worker_id, "uid": solver_uid})
            with open(log_path, "ab") as log_handle:
                proc = self._popen(
                    command,
                    cwd=str(workdir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        handle = SolverHandle(
            worker_id=worker_id, challenge=code, lane=lane, proc=proc, workdir=workdir, started_at=self.clock()
        )
        # 极端内存压力下优先牺牲单个 solver，而不是 runner 主进程（主进程设 -500）。
        set_oom_score_adj(handle.pid, 500)
        self.active[worker_id] = handle
        self._emit("solver_start", {"worker_id": worker_id, "challenge": code, "lane": lane, "pid": handle.pid})
        return handle

    def _signal(self, handle: SolverHandle, sig: int) -> None:
        """向 solver 所在进程组发信号，避免 bash 启动的子进程残留。"""
        try:
            os.killpg(os.getpgid(handle.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                if sig == signal.SIGKILL:
                    handle.proc.kill()
                else:
                    handle.proc.terminate()
            except (ProcessLookupError, OSError):
                pass

    def _begin_stop(self, handle: SolverHandle) -> None:
        """发 SIGTERM 并把 (handle, 宽限截止) 放入停止列表。"""
        self._signal(handle, signal.SIGTERM)
        self._stopping.append((handle, self.clock() + self.config.close_grace_s))
        self._emit("solver_stop", {"worker_id": handle.worker_id, "challenge": handle.challenge})

    def reap(self) -> None:
        """回收退出进程并触发 solver_exit；对超过 close_grace_s 的停止中进程补发 SIGKILL。"""
        for worker_id, handle in list(self.active.items()):
            if handle.proc.poll() is not None:
                del self.active[worker_id]
                self._emit("solver_exit", {"worker_id": worker_id, "returncode": handle.proc.poll()})
        remaining: list[tuple[SolverHandle, float]] = []
        for handle, kill_deadline in self._stopping:
            if handle.proc.poll() is not None:
                self._emit("solver_exit", {"worker_id": handle.worker_id, "returncode": handle.proc.poll()})
                continue
            if self.clock() >= kill_deadline:
                self._signal(handle, signal.SIGKILL)
                continue
            remaining.append((handle, kill_deadline))
        self._stopping = remaining

    def running_counts(self) -> dict[str, int]:
        """返回各题当前活跃 solver 数量（先 reap）。"""
        self.reap()
        counts: dict[str, int] = {}
        for handle in list(self.active.values()):
            counts[handle.challenge] = counts.get(handle.challenge, 0) + 1
        return counts

    def stats(self) -> list[dict[str, Any]]:
        """返回活跃 solver 的 worker/challenge/lane/pid/实测 RSS 摘要（先 reap）。"""
        self.reap()
        return [
            {
                "worker_id": handle.worker_id,
                "challenge": handle.challenge,
                "lane": handle.lane,
                "pid": handle.pid,
                "rss_mb": round(float(self.probe.process_rss_mb(handle.pid)), 1),
            }
            for handle in list(self.active.values())
        ]

    def _reserve_mb(self, snapshot: Any) -> float:
        """动态预留：配置值>0 时覆盖；否则取上限的 8% 并限制在 256–1024MB。

        为 runner/工具突发与 OOM 留余量，并随容器规模伸缩。
        """
        if self.config.memory_reserve_mb > 0:
            return float(self.config.memory_reserve_mb)
        total = float(snapshot.total_mb)
        if total <= 0:
            return 256.0
        return max(256.0, min(1024.0, total * 0.08))

    def _per_solver_mb(self) -> float:
        """单 solver 估算：配置值>0 时覆盖；否则取实测平均 RSS×1.5 预留工具峰值增长。

        下限 64MB 覆盖空载 Python 与基础工具。
        """
        if self.config.per_solver_mb > 0:
            return float(self.config.per_solver_mb)
        readings = [float(self.probe.process_rss_mb(handle.pid)) for handle in list(self.active.values())]
        readings = [value for value in readings if value > 0]
        average = sum(readings) / len(readings) if readings else 0.0
        return max(64.0, average * 1.5)

    def memory_view(self) -> dict[str, float]:
        """给 Dispatcher 状态与 spawn_blocked 日志展示的内存安全阀参数视图。"""
        snapshot = self.probe.snapshot()
        reserve = self._reserve_mb(snapshot)
        per_solver = self._per_solver_mb()
        headroom = max(0.0, float(snapshot.available_mb) - reserve)
        return {
            "total_mb": round(float(snapshot.total_mb), 1),
            "available_mb": round(float(snapshot.available_mb), 1),
            "reserve_mb": round(reserve, 1),
            "per_solver_mb": round(per_solver, 1),
            "max_new_solvers": int(headroom // per_solver) if per_solver > 0 else 0,
        }

    def _memory_allows(self) -> bool:
        """检查本次追加一个 solver 是否满足内存安全阀条件（现有 solver 占用已在 available 中扣除）。"""
        snapshot = self.probe.snapshot()
        reserve = self._reserve_mb(snapshot)
        required = reserve + self._per_solver_mb()
        return float(snapshot.available_mb) >= required

    def reconcile(self, solvers: Mapping[str, int], solved: set[str]) -> dict[str, int]:
        """对齐目标分配：先停超额，再在内存阀放行下逐个补开；已解出题归零。"""
        self.reap()
        stopped = 0
        spawned = 0
        for code in list(self.challenge_order) + sorted(set(self.active_challenge_codes()) - set(self.challenge_order)):
            want = 0 if code in solved else max(0, int(solvers.get(code, 0)))
            handles = [h for h in list(self.active.values()) if h.challenge == code]
            while len(handles) > want:
                handle = handles.pop()
                del self.active[handle.worker_id]
                self._begin_stop(handle)
                stopped += 1
        blocked = False
        for code in self.challenge_order:
            want = 0 if code in solved else max(0, int(solvers.get(code, 0)))
            have = sum(1 for h in list(self.active.values()) if h.challenge == code)
            while have < want:
                if blocked or not self._memory_allows():
                    if not blocked:
                        self._emit("spawn_blocked", {"challenge": code, **self.memory_view()})
                    blocked = True
                    break
                self._spawn(code)
                spawned += 1
                have += 1
        return {"spawned": spawned, "stopped": stopped, "active": len(self.active)}

    def active_challenge_codes(self) -> set[str]:
        """返回当前有活跃 solver 的题目 code 集合。"""
        return {handle.challenge for handle in list(self.active.values())}

    def stop_all(self) -> None:
        """停止全部 solver：SIGTERM 后等待 close_grace_s，仍未退出则 SIGKILL。"""
        for handle in list(self.active.values()):
            del self.active[handle.worker_id]
            self._begin_stop(handle)
        limit = self.clock() + self.config.close_grace_s
        while self._stopping and self.clock() < limit:
            self.reap()
            if self._stopping:
                self._sleep(0.05)
        for handle, _deadline in self._stopping:
            self._signal(handle, signal.SIGKILL)
        self._stopping.clear()
