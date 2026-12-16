"""Resource probes for host and container (cgroup) environments."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class ResourceSnapshot:
    total_mb: float
    available_mb: float
    cpu_count: int
    load1: float
    source: str

    def to_dict(self) -> dict[str, object]:
        return {
            "total_mb": round(self.total_mb, 1),
            "available_mb": round(self.available_mb, 1),
            "cpu_count": self.cpu_count,
            "load1": round(self.load1, 2),
            "source": self.source,
        }


class ResourceProbe(Protocol):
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
    def __init__(self, proc_root: Path = Path("/proc")) -> None:
        self.proc_root = proc_root

    def process_rss_mb(self, pid: int) -> float:
        return _read_rss_mb(self.proc_root, pid)

    def snapshot(self) -> ResourceSnapshot:
        total, available = _read_meminfo(self.proc_root)
        return ResourceSnapshot(
            total_mb=total,
            available_mb=available,
            cpu_count=os.cpu_count() or 1,
            load1=_read_load1(self.proc_root),
            source="host",
        )


class CgroupProbe:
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

    def _inactive_file_mb(self) -> float:
        try:
            lines = (self.cgroup_root / "memory.stat").read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0.0
        for line in lines:
            key, _, value = line.partition(" ")
            if key == "inactive_file":
                try:
                    return float(value) / (1024.0 * 1024.0)
                except ValueError:
                    return 0.0
        return 0.0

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
        limit = self._limit_mb()
        if limit is None or limit <= 0:
            limit, available = host_total, host_available
        else:
            current = self._current_mb()
            inactive = self._inactive_file_mb()
            used = max(0.0, current - inactive)
            available = max(0.0, limit - used)
        return ResourceSnapshot(
            total_mb=limit,
            available_mb=min(available, limit),
            cpu_count=self._cpu_count(os.cpu_count() or 1),
            load1=_read_load1(self.proc_root),
            source="cgroup",
        )


def make_probe(mode: str, **kwargs: object) -> ResourceProbe:
    if mode == "host":
        return HostProbe(**kwargs)
    if mode == "cgroup":
        return CgroupProbe(**kwargs)
    raise ValueError(f"unknown resource probe mode: {mode!r}")
