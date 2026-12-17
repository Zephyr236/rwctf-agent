"""LocalProcess / TaskCancellation / HeartbeatLease / ProjectWorkspace 测试。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from arena.dispatcher.runtime.cancellation import TaskCancellation
from arena.dispatcher.runtime.heartbeat import HeartbeatLease
from arena.dispatcher.runtime.process import LocalProcess, ProcessResult
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.graph.client import ApiResult


class FakeProcess:
    def __init__(self) -> None:
        self.killed = 0
        self.cancelled: list[str] = []

    def start(self) -> None:
        return None

    def communicate(self, timeout: float | None) -> ProcessResult:
        return ProcessResult(returncode=0, stdout="", stderr="")

    def kill(self) -> None:
        self.killed += 1

    def cancel(self, reason: str) -> None:
        self.cancelled.append(reason)
        self.kill()


def test_local_process_success_timeout_cancel_and_kill() -> None:
    proc = LocalProcess(["/bin/sh", "-c", "echo out; echo err >&2"], cwd=".", env={"PATH": "/usr/bin:/bin"})
    proc.start()
    result = proc.communicate(timeout=5)
    assert result.returncode == 0 and "out" in result.stdout and "err" in result.stderr
    assert not result.timed_out and not result.cancelled
    proc.kill()  # already exited: no-op

    slow = LocalProcess(["/bin/sh", "-c", "sleep 5"], cwd=".", env={"PATH": "/usr/bin:/bin"}, timeout_seconds=0.2)
    slow.start()
    timed = slow.communicate(timeout=5)
    assert timed.timed_out and timed.returncode != 0

    cancellable = LocalProcess(["/bin/sh", "-c", "sleep 5"], cwd=".", env={"PATH": "/usr/bin:/bin"}, timeout_seconds=10)
    cancellable.start()
    cancellable.cancel("deadline")
    cancelled = cancellable.communicate(timeout=5)
    assert cancelled.cancelled and cancelled.cancel_reason == "deadline"
    assert cancelled.returncode is not None and cancelled.returncode != 0


def test_cancellation_token_attach_and_idempotency() -> None:
    token = TaskCancellation()
    assert token.is_cancelled is False and token.reason is None
    proc = FakeProcess()
    assert token.cancel("first") is True
    assert token.cancel("second") is False
    assert token.reason == "first"
    token.attach_process(proc)
    assert proc.cancelled == ["first"]
    token.attach_process(None)


def test_heartbeat_lease_success_factories_and_failure() -> None:
    class Keeper:
        def __init__(self, results: list[ApiResult]) -> None:
            self.results = list(results)
            self.calls = 0
            self.hearts = 0

        def heartbeat(self, project_id: str, intent_id: str, worker: str) -> ApiResult:
            self.calls += 1
            return self.results.pop(0) if self.results else ApiResult(200)

        def reason_heartbeat(self, project_id: str, worker: str) -> ApiResult:
            self.hearts += 1
            return ApiResult(200)

    keeper = Keeper([ApiResult(200), ApiResult(200)])
    lease = HeartbeatLease.for_intent(keeper, "p", "i", "w", 0.03)
    proc = FakeProcess()
    lease.attach_process(proc)
    lease.start()
    time.sleep(0.15)
    lease.stop()
    assert keeper.calls >= 2 and lease.failure is None and proc.killed == 0

    reason_lease = HeartbeatLease.for_reason(keeper, "p", "w", 0.03)
    reason_lease.start()
    time.sleep(0.1)
    reason_lease.stop()
    assert keeper.hearts >= 1

    forbidden = Keeper([ApiResult(403, text="gone")])
    failing = HeartbeatLease(lambda: forbidden.heartbeat("p", "i", "w"), "scope", "worker", 0.02)
    failing.attach_process(proc)
    failing.start()
    time.sleep(0.15)
    failing.stop()
    assert failing.failure is not None and failing.failure.status_code == 403
    assert proc.killed >= 1

    transient = Keeper([ApiResult(500), ApiResult(500), ApiResult(500), ApiResult(500), ApiResult(500)])
    flaky = HeartbeatLease(lambda: transient.heartbeat("p", "i", "w"), "scope2", "worker", 0.02)
    flaky.start()
    time.sleep(0.2)
    flaky.stop()
    assert flaky.failure is not None and flaky.failure.status_code == 500


def test_workspace_dirs_env_and_file_writes(tmp_path: Path) -> None:
    backend = ProjectWorkspace(tmp_path / "ws")
    name = backend.ensure_running("p1", chown_tree=True)
    assert Path(name) == tmp_path / "ws" / "p1"
    assert (Path(name) / ".arena").is_dir()
    assert backend.container_name("p1") == name
    assert backend.workspace_dir("p1") == Path(name)

    process = backend.build_exec_process(name, {"PATH": "/bin"}, ["/bin/true"], timeout_seconds=1)
    assert process.env["HOME"] == name
    assert process.env["TMPDIR"] == str(Path(name) / ".arena" / "tmp")
    assert (Path(name) / ".arena" / "tmp").is_dir()

    target = str(Path(name) / ".arena" / "graphs" / "g" / "graph.yaml")
    backend.write_text_file(name, target, "graph: yes")
    assert Path(target).read_text() == "graph: yes"
    with pytest.raises(ValueError):
        backend.write_text_file(name, "relative.yaml", "x")
    with pytest.raises(ValueError, match="inside workspace"):
        backend.write_text_file(name, str(tmp_path / "escape.yaml"), "x")


def test_workspace_uid_assignment_without_chown(tmp_path: Path) -> None:
    backend = ProjectWorkspace(tmp_path / "ws", solver_uid=1000, solver_gid=2000)
    assert backend._identity("a") == (1000, 2000)
    assert backend._identity("b") == (1001, 2001)
    assert backend._identity("a") == (1000, 2000)
    assert backend._identity("c") == (1002, 2002)
    backend._chmod(tmp_path, 0o700)
    backend._chown(tmp_path, "a")


def test_workspace_defaults_modes_idempotence_and_symlink_chown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chown_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        "arena.dispatcher.runtime.workspace.os.chown",
        lambda *args: chown_calls.append(args),
    )
    plain = ProjectWorkspace(tmp_path / "plain")
    plain_name = plain.ensure_running("p1")
    assert (Path(plain_name).stat().st_mode & 0o777) == 0o755
    assert plain.ensure_running("p1") == plain_name
    plain.chown_tree("p1")
    assert chown_calls == []

    edge = plain.workspace_dir("edge")
    edge.mkdir(parents=True, exist_ok=True)
    plain._uids["edge"] = (None, 1000)
    plain.chown_tree("edge")
    assert chown_calls == []
    plain._uids["edge"] = (1000, None)
    plain.chown_tree("edge")
    assert chown_calls == []

    chown_calls.clear()
    owned = ProjectWorkspace(tmp_path / "owned", solver_uid=1000, solver_gid=1000)
    owned_name = owned.ensure_running("p2")
    assert (Path(owned_name).stat().st_mode & 0o777) == 0o700
    assert len(chown_calls) == 1
    ws = Path(owned_name)
    (ws / "files").mkdir()
    (ws / "files" / "a.txt").write_text("x", encoding="utf-8")
    link = ws / "files" / "link"
    link.symlink_to(ws / "files" / "a.txt")
    chown_calls.clear()
    owned.chown_tree("p2")
    chowned = {str(call[0]) for call in chown_calls}
    assert str(ws / "files" / "a.txt") in chowned
    assert str(link) not in chowned
