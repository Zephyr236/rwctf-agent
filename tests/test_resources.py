from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from arena.resources import CgroupProbe, HostProbe, ResourceSnapshot, make_probe


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_host_probe_reads_proc(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    write(
        proc / "meminfo",
        "MemTotal:       8388608 kB\nMemFree: 100 kB\n\nMemAvailable:   4194304 kB\n"
        "SwapTotal:      2097152 kB\nSwapFree:       1048576 kB\n",
    )
    write(proc / "loadavg", "0.50 0.30 0.10 1/100 1234\n")
    snap = HostProbe(proc_root=proc).snapshot()
    assert snap.total_mb == pytest.approx(8192.0)
    assert snap.available_mb == pytest.approx(4096.0)
    assert snap.cpu_count >= 1
    assert snap.load1 == pytest.approx(0.5)
    assert snap.swap_total_mb == pytest.approx(2048.0)
    assert snap.swap_used_mb == pytest.approx(1024.0)
    assert snap.source == "host"
    assert snap.to_dict()["source"] == "host"
    with pytest.raises(FrozenInstanceError):
        snap.total_mb = 0.0


def test_host_probe_cpu_count_from_os(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proc = tmp_path / "proc"
    write(proc / "meminfo", "MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n")
    monkeypatch.setattr("arena.resources.os.cpu_count", lambda: 7)
    assert HostProbe(proc_root=proc).snapshot().cpu_count == 7


def test_host_probe_fallbacks(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    write(proc / "meminfo", "MemTotal: 1048576 kB\nMemFree: 262144 kB\n")
    write(proc / "loadavg", "garbage\n")
    snap = HostProbe(proc_root=proc).snapshot()
    assert snap.total_mb == pytest.approx(1024.0)
    assert snap.available_mb == pytest.approx(256.0)
    assert snap.load1 == 0.0


def test_host_probe_missing_meminfo(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        HostProbe(proc_root=tmp_path / "missing").snapshot()


def test_cgroup_probe(tmp_path: Path) -> None:
    root = tmp_path / "cgroup"
    proc = tmp_path / "proc"
    write(proc / "meminfo", "MemTotal: 16777216 kB\nMemAvailable: 12000000 kB\n")
    write(proc / "loadavg", "1.25 0.50 0.10 1/200 99\n")
    write(root / "memory.max", str(1024 * 1024 * 1024) + "\n")
    write(root / "memory.current", str(300 * 1024 * 1024) + "\n")
    write(root / "memory.stat", "anon 100\ninactive_file " + str(50 * 1024 * 1024) + "\n")
    write(root / "cpu.max", "200000 100000\n")
    snap = CgroupProbe(cgroup_root=root, proc_root=proc).snapshot()
    assert snap.total_mb == pytest.approx(1024.0)
    assert snap.available_mb == pytest.approx(774.0)
    assert snap.cpu_count == 2
    assert snap.load1 == pytest.approx(1.25)
    assert snap.source == "cgroup"


def test_cgroup_probe_reclaimable_swap_and_oom(tmp_path: Path) -> None:
    root = tmp_path / "cgroup"
    proc = tmp_path / "proc"
    write(proc / "meminfo", "MemTotal: 16777216 kB\nMemAvailable: 12000000 kB\n")
    write(proc / "loadavg", "0.50 0.0 0.0 1/1 1\n")
    write(root / "memory.max", str(1024 * 1024 * 1024) + "\n")
    write(root / "memory.current", str(500 * 1024 * 1024) + "\n")
    write(
        root / "memory.stat",
        "anon 300\nfile "
        + str(100 * 1024 * 1024)
        + "\ninactive_file "
        + str(50 * 1024 * 1024)
        + "\nslab_reclaimable "
        + str(20 * 1024 * 1024)
        + "\n",
    )
    write(root / "memory.swap.max", str(512 * 1024 * 1024) + "\n")
    write(root / "memory.swap.current", str(100 * 1024 * 1024) + "\n")
    write(root / "memory.events", "low 0\nhigh 5\nmax 2\noom 1\noom_kill 1\noom_group_kill 0\n")
    snap = CgroupProbe(cgroup_root=root, proc_root=proc).snapshot()
    assert snap.total_mb == pytest.approx(1024.0)
    assert snap.available_mb == pytest.approx(644.0)
    assert snap.swap_total_mb == pytest.approx(512.0)
    assert snap.swap_used_mb == pytest.approx(100.0)
    assert snap.oom_kills == 1


def test_set_oom_score_adj(tmp_path: Path) -> None:
    from arena.resources import set_oom_score_adj

    proc = tmp_path / "proc"
    write(proc / "123" / "oom_score_adj", "0")
    assert set_oom_score_adj(123, 500, proc_root=proc) is True
    assert (proc / "123" / "oom_score_adj").read_text(encoding="utf-8") == "500"
    assert set_oom_score_adj(999, 500, proc_root=proc) is False


def test_cgroup_probe_unbounded_and_fallbacks(tmp_path: Path) -> None:
    root = tmp_path / "cgroup"
    proc = tmp_path / "proc"
    write(proc / "meminfo", "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
    write(proc / "loadavg", "0.10 0.0 0.0 1/1 1\n")
    write(root / "memory.max", "max\n")
    write(root / "memory.current", "bad\n")
    write(root / "memory.stat", "inactive_file bad\n")
    write(root / "cpu.max", "max 100000\n")
    snap = CgroupProbe(cgroup_root=root, proc_root=proc).snapshot()
    assert snap.total_mb == pytest.approx(8192.0)
    assert snap.available_mb == pytest.approx(4096.0)
    assert snap.cpu_count >= 1


def test_cgroup_probe_invalid_cpu_and_missing_files(tmp_path: Path) -> None:
    root = tmp_path / "cgroup"
    proc = tmp_path / "proc"
    write(proc / "meminfo", "MemTotal: 2097152 kB\nMemAvailable: 1048576 kB\n")
    write(root / "cpu.max", "not-a-number\n")
    snap = CgroupProbe(cgroup_root=root, proc_root=proc).snapshot()
    assert snap.cpu_count >= 1
    write(root / "cpu.max", "0 100000\n")
    snap = CgroupProbe(cgroup_root=root, proc_root=proc).snapshot()
    assert snap.cpu_count >= 1


def test_process_rss_mb(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    write(proc / "meminfo", "MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n")
    write(proc / "2525" / "status", "Name:\tpython\nVmRSS:\t  20480 kB\n")
    assert HostProbe(proc_root=proc).process_rss_mb(2525) == pytest.approx(20.0)
    assert HostProbe(proc_root=proc).process_rss_mb(9999) == 0.0
    assert CgroupProbe(cgroup_root=tmp_path / "cg", proc_root=proc).process_rss_mb(2525) == pytest.approx(20.0)


def test_make_probe() -> None:
    assert isinstance(make_probe("host"), HostProbe)
    assert isinstance(make_probe("cgroup"), CgroupProbe)
    with pytest.raises(ValueError):
        make_probe("nope")
    snap = ResourceSnapshot(total_mb=10.0, available_mb=5.0, cpu_count=1, load1=0.0, source="host")
    assert snap.to_dict()["available_mb"] == 5.0
