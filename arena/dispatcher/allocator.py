"""Solver process allocation: spawn, stop and resource-aware reconciliation."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arena.config import DispatcherConfig
from arena.resources import ResourceProbe

SECRET_ENV_PREFIXES = ("ARENA_MODEL_API_KEY",)
SECRET_ENV_NAMES = {"ARENA_MODEL_API_KEY", "ARENA_MODEL_API_KEY_FILE"}


def _strip_secrets(env: Mapping[str, str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in env.items():
        if key in SECRET_ENV_NAMES or key.startswith(SECRET_ENV_PREFIXES):
            continue
        result[key] = value
    return result


def _rss_mb(pid: int, proc_root: Path = Path("/proc")) -> float:
    try:
        text = (proc_root / str(pid) / "status").read_text(encoding="utf-8")
    except OSError:
        return 0.0
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return float(parts[1]) / 1024.0
                except ValueError:
                    return 0.0
    return 0.0


@dataclass
class SolverHandle:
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
        proc_root: Path = Path("/proc"),
    ) -> None:
        self._env = _strip_secrets(solver_env)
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
        self._proc_root = proc_root
        self.active: dict[str, SolverHandle] = {}
        self._stopping: list[tuple[SolverHandle, float]] = []
        self._lanes: dict[str, int] = {}

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(name, payload)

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
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(self.repo_root) + (os.pathsep + existing if existing else "")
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
        self.active[worker_id] = handle
        self._emit("solver_start", {"worker_id": worker_id, "challenge": code, "lane": lane, "pid": handle.pid})
        return handle

    def _signal(self, handle: SolverHandle, sig: int) -> None:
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
        self._signal(handle, signal.SIGTERM)
        self._stopping.append((handle, self.clock() + self.config.close_grace_s))
        self._emit("solver_stop", {"worker_id": handle.worker_id, "challenge": handle.challenge})

    def reap(self) -> None:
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
        self.reap()
        counts: dict[str, int] = {}
        for handle in self.active.values():
            counts[handle.challenge] = counts.get(handle.challenge, 0) + 1
        return counts

    def stats(self) -> list[dict[str, Any]]:
        self.reap()
        return [
            {
                "worker_id": handle.worker_id,
                "challenge": handle.challenge,
                "lane": handle.lane,
                "pid": handle.pid,
                "rss_mb": round(_rss_mb(handle.pid, self._proc_root), 1),
            }
            for handle in self.active.values()
        ]

    def _memory_allows(self) -> bool:
        snapshot = self.probe.snapshot()
        required = self.config.memory_reserve_mb + self.config.per_solver_mb * (len(self.active) + 1)
        return snapshot.available_mb >= required

    def reconcile(self, solvers: Mapping[str, int], solved: set[str]) -> dict[str, int]:
        self.reap()
        stopped = 0
        spawned = 0
        for code in list(self.challenge_order) + sorted(set(self.active_challenge_codes()) - set(self.challenge_order)):
            want = 0 if code in solved else max(0, int(solvers.get(code, 0)))
            handles = [h for h in self.active.values() if h.challenge == code]
            while len(handles) > want:
                handle = handles.pop()
                del self.active[handle.worker_id]
                self._begin_stop(handle)
                stopped += 1
        blocked = False
        for code in self.challenge_order:
            want = 0 if code in solved else max(0, int(solvers.get(code, 0)))
            have = sum(1 for h in self.active.values() if h.challenge == code)
            while have < want:
                if blocked or not self._memory_allows():
                    if not blocked:
                        self._emit(
                            "spawn_blocked", {"challenge": code, "available_mb": self.probe.snapshot().available_mb}
                        )
                    blocked = True
                    break
                self._spawn(code)
                spawned += 1
                have += 1
        return {"spawned": spawned, "stopped": stopped, "active": len(self.active)}

    def active_challenge_codes(self) -> set[str]:
        return {handle.challenge for handle in self.active.values()}

    def stop_all(self) -> None:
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
