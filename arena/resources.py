"""资源探测（host / cgroup）：内存可用量、CPU、swap/OOM 与进程 RSS。

cgroup 模式把可回收的 file/slab 缓存算回可用内存；swap 只展示与应急，不计入 solver 分配预算。
"""

from __future__ import annotations

import contextlib
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class ResourceSnapshot:
    """一次资源快照；swap_* 仅展示，oom_kills 来自 cgroup memory.events。"""

    total_mb: float
    available_mb: float
    cpu_count: int
    load1: float
    source: str
    swap_total_mb: float = 0.0
    swap_used_mb: float = 0.0
    oom_kills: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "total_mb": round(self.total_mb, 1),
            "available_mb": round(self.available_mb, 1),
            "swap_total_mb": round(self.swap_total_mb, 1),
            "swap_used_mb": round(self.swap_used_mb, 1),
            "oom_kills": self.oom_kills,
            "cpu_count": self.cpu_count,
            "load1": round(self.load1, 2),
            "source": self.source,
        }


class ResourceProbe(Protocol):
    """资源探测接口：snapshot() 供调度/安全阀使用，process_rss_mb() 按实测估算 solver 占用。"""

    def snapshot(self) -> ResourceSnapshot: ...

    def process_rss_mb(self, pid: int) -> float: ...


def _read_meminfo(proc_root: Path) -> tuple[float, float]:
    try:
        text = (proc_root / "meminfo").read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"cannot read meminfo: {exc}") from exc
    values: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            try:
                values[parts[0][:-1]] = float(parts[1]) / 1024.0
            except ValueError:
                continue
    total = values.get("MemTotal", 0.0)
    available = values.get("MemAvailable", values.get("MemFree", 0.0))
    return total, available


def _read_swap(proc_root: Path) -> tuple[float, float]:
    try:
        text = (proc_root / "meminfo").read_text(encoding="utf-8")
    except OSError:
        return 0.0, 0.0
    values: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("SwapTotal:", "SwapFree:"):
            try:
                values[parts[0][:-1]] = float(parts[1]) / 1024.0
            except ValueError:
                continue
    total = values.get("SwapTotal", 0.0)
    free = values.get("SwapFree", total)
    return total, max(0.0, total - free)


def _read_load1(proc_root: Path) -> float:
    try:
        return float((proc_root / "loadavg").read_text(encoding="utf-8").split()[0])
    except (OSError, IndexError, ValueError):
        return 0.0


def _read_rss_mb(proc_root: Path, pid: int) -> float:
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


class HostProbe:
    """主机模式：读取 /proc/meminfo、loadavg 与各进程 VmRSS。"""

    def __init__(self, proc_root: Path = Path("/proc")) -> None:
        self.proc_root = proc_root

    def process_rss_mb(self, pid: int) -> float:
        return _read_rss_mb(self.proc_root, pid)

    def snapshot(self) -> ResourceSnapshot:
        total, available = _read_meminfo(self.proc_root)
        swap_total, swap_used = _read_swap(self.proc_root)
        return ResourceSnapshot(
            total_mb=total,
            available_mb=available,
            cpu_count=os.cpu_count() or 1,
            load1=_read_load1(self.proc_root),
            source="host",
            swap_total_mb=swap_total,
            swap_used_mb=swap_used,
        )


class CgroupProbe:
    """容器模式：以 cgroup v2 memory.max 为准计算可用内存，并读取 cpu.max、swap 与 OOM 计数。

    可用内存 = 上限 - (已用 - 可回收缓存)；swap 与 OOM 信息只展示，不参与 solver 分配预算。
    """

    def __init__(self, cgroup_root: Path = Path("/sys/fs/cgroup"), proc_root: Path = Path("/proc")) -> None:
        self.cgroup_root = cgroup_root
        self.proc_root = proc_root

    def process_rss_mb(self, pid: int) -> float:
        return _read_rss_mb(self.proc_root, pid)

    def _limit_mb(self) -> float | None:
        try:
            raw = (self.cgroup_root / "memory.max").read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if raw == "max":
            return None
        try:
            return float(raw) / (1024.0 * 1024.0)
        except ValueError:
            return None

    def _current_mb(self) -> float:
        try:
            return float((self.cgroup_root / "memory.current").read_text(encoding="utf-8").strip()) / (1024.0 * 1024.0)
        except (OSError, ValueError):
            return 0.0

    def _reclaimable_mb(self) -> float:
        try:
            lines = (self.cgroup_root / "memory.stat").read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0.0
        values: dict[str, float] = {}
        for line in lines:
            key, _, value = line.partition(" ")
            if key in ("file", "slab_reclaimable", "inactive_file"):
                try:
                    values[key] = float(value) / (1024.0 * 1024.0)
                except ValueError:
                    continue
        if "file" in values:
            return values["file"] + values.get("slab_reclaimable", 0.0)
        # 旧 cgroup 数据可能只有 inactive_file，退回该口径。
        return values.get("inactive_file", 0.0)

    def _swap_mb(self, host_total: float, host_used: float) -> tuple[float, float]:
        total = host_total
        used = host_used
        with contextlib.suppress(OSError, ValueError):
            raw = (self.cgroup_root / "memory.swap.max").read_text(encoding="utf-8").strip()
            if raw != "max":
                total = float(raw) / (1024.0 * 1024.0)
        with contextlib.suppress(OSError, ValueError):
            used = float((self.cgroup_root / "memory.swap.current").read_text(encoding="utf-8").strip()) / (
                1024.0 * 1024.0
            )
        return max(0.0, total), max(0.0, used)

    def _oom_kills(self) -> int:
        try:
            lines = (self.cgroup_root / "memory.events").read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0
        for line in lines:
            key, _, value = line.partition(" ")
            if key in ("oom_kill", "oom_group_kill"):
                try:
                    return int(value)
                except ValueError:
                    continue
        return 0

    def _cpu_count(self, host_cpu: int) -> int:
        try:
            parts = (self.cgroup_root / "cpu.max").read_text(encoding="utf-8").split()
        except OSError:
            return host_cpu
        if len(parts) != 2 or parts[0] == "max":
            return host_cpu
        try:
            quota, period = float(parts[0]), float(parts[1])
        except ValueError:
            return host_cpu
        if quota <= 0 or period <= 0:
            return host_cpu
        return max(1, math.ceil(quota / period))

    def snapshot(self) -> ResourceSnapshot:
        host_total, host_available = _read_meminfo(self.proc_root)
        host_swap_total, host_swap_used = _read_swap(self.proc_root)
        limit = self._limit_mb()
        if limit is None or limit <= 0:
            limit, available = host_total, host_available
        else:
            current = self._current_mb()
            reclaimable = self._reclaimable_mb()
            used = max(0.0, current - reclaimable)
            available = max(0.0, limit - used)
        swap_total, swap_used = self._swap_mb(host_swap_total, host_swap_used)
        return ResourceSnapshot(
            total_mb=limit,
            available_mb=min(available, limit),
            cpu_count=self._cpu_count(os.cpu_count() or 1),
            load1=_read_load1(self.proc_root),
            source="cgroup",
            swap_total_mb=swap_total,
            swap_used_mb=swap_used,
            oom_kills=self._oom_kills(),
        )


def set_oom_score_adj(pid: int, value: int, proc_root: Path = Path("/proc")) -> bool:
    """尽力设置进程的 oom_score_adj；失败（无权限/进程已退出）返回 False。"""
    try:
        (proc_root / str(pid) / "oom_score_adj").write_text(str(int(value)), encoding="utf-8")
        return True
    except OSError:
        return False


def make_probe(mode: str, **kwargs: object) -> ResourceProbe:
    if mode == "host":
        return HostProbe(**kwargs)
    if mode == "cgroup":
        return CgroupProbe(**kwargs)
    raise ValueError(f"unknown resource probe mode: {mode!r}")
