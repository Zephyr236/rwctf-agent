"""任务执行器（bootstrap/explore/reason）异常与收尾分支测试（fake driver/process/client/lease）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from arena.dispatcher.models import DispatchSettings, RuntimeConfig, TasksConfig, WorkerConfig
from arena.dispatcher.runtime.cancellation import TaskCancellation
from arena.dispatcher.runtime.heartbeat import HeartbeatFailure
from arena.dispatcher.runtime.process import ProcessResult
from arena.dispatcher.tasks import bootstrap as bmod
from arena.dispatcher.tasks import explore as emod
from arena.dispatcher.tasks import reason as rmod
from arena.graph.client import ApiResult

TASKS = TasksConfig(
    bootstrap_timeout_s=5.0,
    bootstrap_conclude_timeout_s=5.0,
    reason_timeout_s=5.0,
    reason_max_intents=2,
    explore_timeout_s=5.0,
    explore_conclude_timeout_s=5.0,
)
WORKER = WorkerConfig(name="w", type="fake", max_running=1, env={})


def make_settings(healthcheck: str = "startup_and_task") -> DispatchSettings:
    runtime = RuntimeConfig(
        interval_s=0.05,
        max_workers=1,
        max_project_workers=1,
        healthcheck_timeout_s=1.0,
        worker_healthcheck=healthcheck,
    )
    return DispatchSettings(runtime=runtime, tasks=TASKS, workers=(WORKER,))


class FakeBackend:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.written: list[tuple] = []

    def ensure_running(self, project_id: str, *, chown_tree: bool = False) -> str:
        if self.fail:
            raise RuntimeError("backend down")
        return "/ws"

    def write_text_file(self, workspace: str, path: str, content: str) -> None:
        self.written.append((workspace, path, content))


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.project_status = "active"
        self.conclude_result = ApiResult(200, data={"fact": {"id": "f001"}})
        self.complete_result = ApiResult(200)
        self.create_results: list[ApiResult] = []
        self.hint_result = ApiResult(200)
        self.heartbeat_results: list[ApiResult] = []
        self.release_result = ApiResult(200)
        self.release_reason_result = ApiResult(200)

    def get_project(self, project_id: str):
        self.calls.append(("get_project", project_id))
        return {"project": {"status": self.project_status}}

    def heartbeat_api(self, *args):
        self.calls.append(("heartbeat", args))
        return self.heartbeat_results.pop(0) if self.heartbeat_results else ApiResult(200)

    def release_intent_api(self, *args):
        self.calls.append(("release_intent", args))
        return self.release_result

    def release_reason_api(self, *args):
        self.calls.append(("release_reason", args))
        return self.release_reason_result

    def conclude_intent_api(self, *args):
        self.calls.append(("conclude", args))
        return self.conclude_result

    def complete_project_api(self, *args):
        self.calls.append(("complete", args))
        return self.complete_result

    def create_intent_api(self, *args):
        self.calls.append(("create_intent", args))
        return self.create_results.pop(0) if self.create_results else ApiResult(200, data={"id": "i001"})

    def reason_heartbeat_api(self, *args):
        self.calls.append(("reason_heartbeat", args))
        return ApiResult(200)

    def add_hint_api(self, *args):
        self.calls.append(("hint", args))
        return self.hint_result


class FakeLease:
    next_failure: HeartbeatFailure | None = None
    for_intent_failure: HeartbeatFailure | None = None

    def __init__(self) -> None:
        self.failure: HeartbeatFailure | None = None

    @classmethod
    def for_intent(cls, *_args) -> FakeLease:
        lease = cls()
        lease.failure = cls.for_intent_failure
        cls.for_intent_failure = None
        return lease

    @classmethod
    def for_reason(cls, *_args) -> FakeLease:
        lease = cls()
        lease.failure = None
        return lease

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def attach_process(self, _proc) -> None:
        return None


class FakeDriver:
    def __init__(self, healthy: bool = True, supports_conclude: bool = True) -> None:
        self.healthy = healthy
        self.conclude = supports_conclude
        self.sessions: list[str | None] = ["sess-1"]
        self.calls: list[tuple] = []

    def check_health(self, worker, timeout):
        self.calls.append(("health", timeout))
        from arena.dispatcher.workers.health import HealthResult

        return HealthResult(ok=self.healthy, status=200 if self.healthy else 503, detail="bad")

    def supports_conclude(self) -> bool:
        return self.conclude

    def prepare_session(self) -> str:
        return "sess-1"

    def build_execute(self, worker, prompt, session):
        from arena.dispatcher.workers.base import DriverResult

        return DriverResult(argv=["exec"], session=session)

    def build_conclude(self, worker, prompt, session):
        return ["conclude"]

    def extract_session(self, session, stdout, stderr):
        return session

    def extract_response_text(self, stdout, stderr):
        return stdout


@pytest.fixture()
def patch_env(monkeypatch):
    def apply(module, driver: FakeDriver, results: list[ProcessResult], *, side_effect=None):
        monkeypatch.setattr(module, "get_driver", lambda _name: driver)
        monkeypatch.setattr(module, "HeartbeatLease", FakeLease)
        queue = list(results)

        def fake_run(*_args, **_kwargs):
            result = queue.pop(0)
            if side_effect is not None:
                side_effect()
            return result

        monkeypatch.setattr(module, "run_worker_process", fake_run)
        FakeLease.for_intent_failure = None
        return queue

    return apply


def ok(stdout: str) -> ProcessResult:
    return ProcessResult(returncode=0, stdout=stdout, stderr="")


def project_doc(status: str = "active") -> dict:
    return {
        "project": {"id": "p1", "status": status, "bootstrap_enabled": True, "reason": None},
        "facts": [{"id": "origin", "description": "origin"}, {"id": "goal", "description": "goal"}],
        "intents": [
            {
                "id": "i001",
                "to": None,
                "worker": None,
                "description": "bootstrap",
                "creator": "dispatcher.bootstrap",
                "from": ["origin"],
            }
        ],
        "hints": [],
    }


BOOTSTRAP_OK = json.dumps(
    {"accepted": True, "data": {"fact": {"description": "fact"}, "complete": {"description": "done"}}}
)
EXPLORE_OK = json.dumps({"accepted": True, "data": {"description": "found"}})
REASON_INTENT = json.dumps({"accepted": True, "data": {"intents": [{"from": ["origin"], "description": "n"}]}})


# ------------------------------------------------------------------ bootstrap


def test_bootstrap_healthcheck_branches(tmp_path: Path, patch_env) -> None:
    driver = FakeDriver()
    client = FakeClient()
    # cancelled during healthcheck
    patch_env(bmod, driver, [])
    cs = TaskCancellation()
    cs.cancel("stop")
    assert (
        bmod.run_bootstrap_task(
            make_settings(),
            client,
            FakeBackend(),
            project_doc(),
            project_doc()["intents"][0],
            WORKER,
            cs,
            confirm_complete=lambda _c: True,
        )
        == "cancelled"
    )
    # lease failure during healthcheck
    FakeLease.for_intent_failure = HeartbeatFailure(409, "gone")
    assert (
        bmod.run_bootstrap_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project_doc(),
            project_doc()["intents"][0],
            WORKER,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "failed"
    )
    # unhealthy worker
    patch_env(bmod, FakeDriver(healthy=False), [])
    assert (
        bmod.run_bootstrap_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project_doc(),
            project_doc()["intents"][0],
            WORKER,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "unhealthy"
    )


def test_bootstrap_run_phase_lease_cancel_fail_and_crash(patch_env) -> None:
    # cancellation becomes set while process runs
    cs = TaskCancellation()
    patch_env(bmod, FakeDriver(), [ok(BOOTSTRAP_OK)], side_effect=lambda: cs.cancel("stop"))
    assert (
        bmod.run_bootstrap_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project_doc(),
            project_doc()["intents"][0],
            WORKER,
            cs,
            confirm_complete=lambda _c: True,
        )
        == "cancelled"
    )
    # heartbeat failure during run
    lease_box: dict[str, FakeLease] = {}

    def set_lease_failure() -> None:
        lease = FakeLease.for_intent(FakeClient(), "p1", "i001", "w", 1)
        lease.failure = HeartbeatFailure(403, "lost")
        lease_box["lease"] = lease

    # side_effect can't reach task's lease; patch FakeLease to expose created instance
    created: list[FakeLease] = []

    class CapturingLease(FakeLease):
        @classmethod
        def for_intent(cls, *_args) -> CapturingLease:
            lease = cls()
            created.append(lease)
            return lease

    import arena.dispatcher.tasks.bootstrap as bm

    original_lease = bm.HeartbeatLease
    bm.HeartbeatLease = CapturingLease  # type: ignore[assignment]
    try:
        patch_env(
            bm,
            FakeDriver(),
            [ok(BOOTSTRAP_OK)],
            side_effect=lambda: setattr(created[-1], "failure", HeartbeatFailure(403, "lost")),
        )
        assert (
            bmod.run_bootstrap_task(
                make_settings(),
                FakeClient(),
                FakeBackend(),
                project_doc(),
                project_doc()["intents"][0],
                WORKER,
                TaskCancellation(),
                confirm_complete=lambda _c: True,
            )
            == "failed"
        )
    finally:
        bm.HeartbeatLease = original_lease  # type: ignore[assignment]

    # command failure
    patch_env(bmod, FakeDriver(), [ProcessResult(returncode=2, stdout="", stderr="err")])
    assert (
        bmod.run_bootstrap_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project_doc(),
            project_doc()["intents"][0],
            WORKER,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "failed"
    )
    # crash path
    patch_env(bmod, FakeDriver(), [])
    assert (
        bmod.run_bootstrap_task(
            make_settings(),
            FakeClient(),
            FakeBackend(fail=True),
            project_doc(),
            project_doc()["intents"][0],
            WORKER,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "failed"
    )


def test_bootstrap_conclude_fallback_branches(monkeypatch) -> None:
    settings = make_settings()
    project = project_doc()
    intent = project["intents"][0]
    backend = FakeBackend()

    def call(driver, client, *, lease_failure=None, cancel=False, results=None, side_effect=None, session="sess"):
        monkeypatch.setattr(
            bmod,
            "run_worker_process",
            _fake_run(results or [ok('{"accepted": true, "data": {"fact": {"description": "f"}}}')], side_effect),
        )
        lease = FakeLease()
        lease.failure = lease_failure
        cs = TaskCancellation()
        if cancel:
            cs.cancel("stop")
        return bmod._try_conclude_fallback(
            settings, client, backend, "/ws", WORKER, driver, project, intent, session, lease, cs
        )

    client = FakeClient()
    assert call(FakeDriver(supports_conclude=False), client) == "failed"
    assert call(FakeDriver(), client, session=None) == "failed"
    assert call(FakeDriver(), client, lease_failure=HeartbeatFailure(403, "x")) == "failed"
    assert call(FakeDriver(), client, cancel=True) == "cancelled"
    completed = FakeClient()
    completed.project_status = "completed"
    assert call(FakeDriver(), completed) == "failed"
    cancelled_result = ProcessResult(returncode=0, stdout="", stderr="", cancelled=True, cancel_reason="stop")
    assert call(FakeDriver(), FakeClient(), results=[cancelled_result]) == "cancelled"
    assert (
        call(FakeDriver(), FakeClient(), results=[ProcessResult(returncode=0, stdout="", stderr="", timed_out=True)])
        == "failed"
    )
    assert call(FakeDriver(), FakeClient(), results=[ProcessResult(returncode=3, stdout="", stderr="x")]) == "failed"
    assert call(FakeDriver(), FakeClient(), results=[ok("bad json")]) == "failed"
    rejected = ok(json.dumps({"accepted": False}))
    assert call(FakeDriver(), FakeClient(), results=[rejected]) == "rejected"
    success_client = FakeClient()
    assert call(FakeDriver(), success_client) == "success"


def _fake_run(results, side_effect=None):
    queue = list(results)

    def fake_run(*_args, **_kwargs):
        result = queue.pop(0)
        if side_effect is not None:
            side_effect()
        return result

    return fake_run


def test_write_bootstrap_complete_result_branches() -> None:
    client = FakeClient()
    # conclude failure
    client.conclude_result = ApiResult(500)
    assert (
        bmod._write_bootstrap_complete_result(
            client, "p1", "i001", "w", "f", "c", source="s", phase_ms=1, total_ms=2, confirm_complete=lambda _c: True
        )
        == "failed"
    )
    # missing fact id
    client = FakeClient()
    client.conclude_result = ApiResult(200, data={})
    assert (
        bmod._write_bootstrap_complete_result(
            client, "p1", "i001", "w", "f", "c", source="s", phase_ms=1, total_ms=2, confirm_complete=lambda _c: True
        )
        == "success"
    )
    # complete responses
    for status in (403, 409, 500, 200):
        client = FakeClient()
        client.complete_result = ApiResult(status)
        assert (
            bmod._write_bootstrap_complete_result(
                client,
                "p1",
                "i001",
                "w",
                "f",
                "c",
                source="s",
                phase_ms=1,
                total_ms=2,
                confirm_complete=lambda _c: True,
            )
            == "success"
        )
        assert any(call[0] == "complete" for call in client.calls)
    # platform unconfirmed writes hint
    client = FakeClient()
    assert (
        bmod._write_bootstrap_complete_result(
            client, "p1", "i001", "w", "f", "c", source="s", phase_ms=1, total_ms=2, confirm_complete=lambda _c: False
        )
        == "success"
    )
    assert any(call[0] == "hint" for call in client.calls)


# -------------------------------------------------------------------- explore


def test_explore_branches(tmp_path: Path, patch_env) -> None:
    project = {
        "project": {"id": "p1", "status": "active"},
        "facts": [{"id": "origin", "description": "o"}, {"id": "goal", "description": "g"}],
        "intents": [
            {"id": "i001", "to": None, "worker": None, "description": "probe", "creator": "t", "from": ["origin"]}
        ],
        "hints": [],
    }
    intent = project["intents"][0]
    graph_yaml = "project: p1"

    # healthcheck cancel / lease failure / unhealthy
    patch_env(emod, FakeDriver(), [])
    cs = TaskCancellation()
    cs.cancel("stop")
    assert (
        emod.run_explore_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project,
            graph_yaml,
            intent,
            WORKER,
            cs,
            confirm_complete=lambda _c: True,
        )
        == "cancelled"
    )
    FakeLease.for_intent_failure = HeartbeatFailure(409, "gone")
    assert (
        emod.run_explore_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project,
            graph_yaml,
            intent,
            WORKER,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "failed"
    )
    patch_env(emod, FakeDriver(healthy=False), [])
    assert (
        emod.run_explore_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project,
            graph_yaml,
            intent,
            WORKER,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "unhealthy"
    )

    # run cancel / lease failure / command fail / crash
    cs2 = TaskCancellation()
    patch_env(emod, FakeDriver(), [ok(EXPLORE_OK)], side_effect=lambda: cs2.cancel("stop"))
    assert (
        emod.run_explore_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project,
            graph_yaml,
            intent,
            WORKER,
            cs2,
            confirm_complete=lambda _c: True,
        )
        == "cancelled"
    )

    created: list[FakeLease] = []

    class CapturingLease(FakeLease):
        @classmethod
        def for_intent(cls, *_args) -> CapturingLease:
            lease = cls()
            created.append(lease)
            return lease

    original = emod.HeartbeatLease
    emod.HeartbeatLease = CapturingLease  # type: ignore[assignment]
    try:
        patch_env(
            emod,
            FakeDriver(),
            [ok(EXPLORE_OK)],
            side_effect=lambda: setattr(created[-1], "failure", HeartbeatFailure(403, "x")),
        )
        assert (
            emod.run_explore_task(
                make_settings(),
                FakeClient(),
                FakeBackend(),
                project,
                graph_yaml,
                intent,
                WORKER,
                TaskCancellation(),
                confirm_complete=lambda _c: True,
            )
            == "failed"
        )
    finally:
        emod.HeartbeatLease = original  # type: ignore[assignment]

    patch_env(emod, FakeDriver(), [ProcessResult(returncode=2, stdout="", stderr="e")])
    assert (
        emod.run_explore_task(
            make_settings(),
            FakeClient(),
            FakeBackend(),
            project,
            graph_yaml,
            intent,
            WORKER,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "failed"
    )
    patch_env(emod, FakeDriver(), [])
    assert (
        emod.run_explore_task(
            make_settings(),
            FakeClient(),
            FakeBackend(fail=True),
            project,
            graph_yaml,
            intent,
            WORKER,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "failed"
    )


def test_explore_conclude_branches(monkeypatch) -> None:
    settings = make_settings()
    project = {
        "project": {"id": "p1", "status": "active"},
        "facts": [],
        "intents": [
            {"id": "i001", "to": None, "worker": None, "description": "probe", "creator": "t", "from": ["origin"]}
        ],
        "hints": [],
    }
    intent = project["intents"][0]

    def call(driver, client, *, lease_failure=None, cancel=False, results=None, session="sess"):
        monkeypatch.setattr(emod, "run_worker_process", _fake_run(results or [ok(EXPLORE_OK)]))
        lease = FakeLease()
        lease.failure = lease_failure
        cs = TaskCancellation()
        if cancel:
            cs.cancel("stop")
        return emod._try_conclude_fallback(
            settings, client, FakeBackend(), "/ws", "g", WORKER, driver, project, intent, session, lease, cs
        )

    assert call(FakeDriver(supports_conclude=False), FakeClient()) == "failed"
    assert call(FakeDriver(), FakeClient(), session=None) == "failed"
    assert call(FakeDriver(), FakeClient(), lease_failure=HeartbeatFailure(403, "x")) == "failed"
    assert call(FakeDriver(), FakeClient(), cancel=True) == "cancelled"
    completed = FakeClient()
    completed.project_status = "completed"
    assert call(FakeDriver(), completed) == "failed"
    cancelled_result = ProcessResult(returncode=0, stdout="", stderr="", cancelled=True, cancel_reason="stop")
    assert call(FakeDriver(), FakeClient(), results=[cancelled_result]) == "cancelled"
    assert (
        call(FakeDriver(), FakeClient(), results=[ProcessResult(returncode=0, stdout="", stderr="", timed_out=True)])
        == "failed"
    )
    assert call(FakeDriver(), FakeClient(), results=[ProcessResult(returncode=2, stdout="", stderr="x")]) == "failed"
    assert call(FakeDriver(), FakeClient(), results=[ok("bad")]) == "failed"
    assert call(FakeDriver(), FakeClient(), results=[ok(json.dumps({"accepted": False}))]) == "rejected"
    assert call(FakeDriver(), FakeClient()) == "success"


# --------------------------------------------------------------------- reason


def test_reason_branches(monkeypatch) -> None:
    project = {
        "project": {"id": "p1", "status": "active"},
        "facts": [{"id": "origin", "description": "o"}, {"id": "goal", "description": "g"}],
        "intents": [{"id": "i001", "to": None, "worker": None, "description": "probe", "from": ["origin"]}],
        "hints": [],
    }
    settings = make_settings()
    worker = WORKER
    monkeypatch.setattr(rmod, "get_driver", lambda _name: FakeDriver())

    def call(driver, client, *, lease_failure=None, cancel=False, results=None, backend=None):
        monkeypatch.setattr(rmod, "get_driver", lambda _name: driver)
        monkeypatch.setattr(rmod, "HeartbeatLease", FakeLease)
        monkeypatch.setattr(rmod, "run_worker_process", _fake_run(results or [ok(REASON_INTENT)]))
        cs = TaskCancellation()
        if cancel:
            cs.cancel("stop")
        return rmod.run_reason_task(
            settings, client, backend or FakeBackend(), project, "g", worker, cs, confirm_complete=lambda _c: True
        )

    # healthcheck branches
    FakeLease.for_intent_failure = None
    cs = TaskCancellation()
    cs.cancel("stop")
    assert (
        rmod.run_reason_task(
            settings, FakeClient(), FakeBackend(), project, "g", worker, cs, confirm_complete=lambda _c: True
        )
        == "cancelled"
    )

    # lease failure during healthcheck: patch FakeLease.for_reason to return failing lease
    class FailingLease(FakeLease):
        @classmethod
        def for_reason(cls, *_args):
            lease = cls()
            lease.failure = HeartbeatFailure(409, "x")
            return lease

    monkeypatch.setattr(rmod, "HeartbeatLease", FailingLease)
    assert (
        rmod.run_reason_task(
            settings,
            FakeClient(),
            FakeBackend(),
            project,
            "g",
            worker,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "failed"
    )
    monkeypatch.setattr(rmod, "HeartbeatLease", FakeLease)
    assert call(FakeDriver(healthy=False), FakeClient()) == "unhealthy"
    # lease fails during run: capture lease
    created: list[FakeLease] = []

    class CapturingLease(FakeLease):
        @classmethod
        def for_reason(cls, *_args) -> CapturingLease:
            lease = cls()
            created.append(lease)
            return lease

    monkeypatch.setattr(rmod, "HeartbeatLease", CapturingLease)
    monkeypatch.setattr(rmod, "get_driver", lambda _name: FakeDriver())
    monkeypatch.setattr(
        rmod,
        "run_worker_process",
        _fake_run([ok(REASON_INTENT)], lambda: setattr(created[-1], "failure", HeartbeatFailure(403, "x"))),
    )
    assert (
        rmod.run_reason_task(
            settings,
            FakeClient(),
            FakeBackend(),
            project,
            "g",
            worker,
            TaskCancellation(),
            confirm_complete=lambda _c: True,
        )
        == "failed"
    )
    # noop success
    monkeypatch.setattr(rmod, "HeartbeatLease", FakeLease)
    assert call(FakeDriver(), FakeClient(), results=[ok(json.dumps({"accepted": True, "data": {}}))]) == "success"
    # crash
    assert call(FakeDriver(), FakeClient(), backend=FakeBackend(fail=True)) == "failed"
