"""Runner 端到端测试：Cairn 风格 Dispatcher + 本地 Worker workspace + 平台环境/提交代理。"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from arena.config import EnvConfig, Limits, ModelConfig, WorkerCliConfig
from arena.dispatcher.envcontrol import HINT_ENV_RECREATED
from arena.dispatcher.models import RuntimeConfig, TasksConfig, WorkerConfig
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import GraphStore
from arena.platform.base import ChallengeMeta, FileEntry, PlatformError
from arena.runner import (
    _make_env_hint,
    _stage_challenges,
    _worker_env,
    build_challenge_brief,
    build_goal,
    run_attempt,
)


class FakePlatform:
    def __init__(self, completed: set[str] | None = None) -> None:
        self.completed = set(completed or set())
        self.started: list[str] = []
        self.closed: list[str] = []
        self.fail_files_for: str | None = None
        self.fail_download_for: str | None = None
        self.checker_error = False

    def list_challenges(self) -> list[ChallengeMeta]:
        online = ChallengeMeta.from_payload(
            {
                "unique_code": "c-online",
                "title": "Online Challenge",
                "description": "solve the web target",
                "category": "web",
                "tags": ["online"],
                "points": 1000,
                "flag_count": 1,
                "container_addr": ["10.0.0.1:80"],
                "data_plane": True,
                "container_status": "running",
                # 在线题在环境启动前不会报告已完成（真实平台语义）；completed 集合用于确认门控。
                "is_completed": "c-online" in self.completed and "c-online" in self.started,
            }
        )
        offline = ChallengeMeta.from_payload(
            {
                "unique_code": "c-offline",
                "title": "Offline Challenge",
                "description": "solve the crypto file",
                "category": "crypto",
                "points": 1000,
                "flag_count": 1,
                "container_addr": [],
                "is_completed": "c-offline" in self.completed,
            }
        )
        return [online, offline]

    def list_files(self, code: str) -> list[FileEntry]:
        if code == self.fail_files_for:
            raise PlatformError("files endpoint down")
        return [FileEntry(name="a.txt", path="a.txt", size=5, type="file")]

    def download_file(self, code: str, entry: FileEntry) -> bytes:
        if code == self.fail_download_for:
            raise PlatformError("download failed")
        return b"hello"

    def start_env(self, code: str) -> dict:
        self.started.append(code)
        return {"unique_code": code, "container_status": "running"}

    def close_env(self, code: str) -> dict:
        self.closed.append(code)
        return {"unique_code": code, "closed": True}

    def challenge_completed(self, code: str) -> bool:
        if self.checker_error:
            raise PlatformError("status down")
        return code in self.completed


def make_config(
    tmp_path: Path,
    *,
    worker_type: str = "mock",
    worker_env: dict[str, str] | None = None,
    run_mode: str = "local-interactive",
    attempt_duration_s: float = 5.0,
    solver_uid: int | None = None,
) -> EnvConfig:
    return EnvConfig(
        run_mode=run_mode,
        solver_api_base="http://127.0.0.1:9/openapi/v1",
        solver_token="test-solver-token",
        model=ModelConfig(
            name="test-model",
            base_url="http://127.0.0.1:9/v1",
            api_key="test-model-key",
            allowed_models=("test-model",),
        ),
        limits=Limits(max_online_envs=1, env_duration_s=0.0, attempt_duration_s=attempt_duration_s),
        tasks=TasksConfig(
            bootstrap_timeout_s=3.0,
            bootstrap_conclude_timeout_s=2.0,
            reason_timeout_s=1.0,
            reason_max_intents=2,
            explore_timeout_s=2.0,
            explore_conclude_timeout_s=2.0,
        ),
        runtime=RuntimeConfig(
            interval_s=0.05,
            max_workers=2,
            max_project_workers=2,
            worker_healthcheck="disabled",
        ),
        worker=WorkerConfig(name="mock", type=worker_type, max_running=2, env=worker_env or {}),
        worker_cli=WorkerCliConfig(),
        env_retry_s=0.1,
        close_grace_s=0.2,
        solver_uid=solver_uid,
        runs_dir=str(tmp_path / "runs"),
    )


def read_events(run_dir: Path) -> list[dict]:
    return [json.loads(line) for line in (run_dir / "runlog.jsonl").read_text().splitlines()]


def test_runner_end_to_end_completes_and_reports(tmp_path: Path) -> None:
    # 本测试用 mock worker 专注 runner 编排/报告/事件；真实 Worker CLI + ModelGateway 路径由
    # tests/test_worker_cli_e2e.py::test_runner_with_real_worker_cli_and_gateway 覆盖。
    platform = FakePlatform(completed={"c-online", "c-offline"})
    config = make_config(tmp_path)
    report = run_attempt(
        config,
        run_id="e2e",
        platform=platform,
        log=lambda _m: None,
        stop_event=threading.Event(),
        poll_interval_s=0.02,
    )
    assert report["status"] == "completed"
    assert report["total"] == 2 and report["solved"] == 2
    assert report["platform_confirmed"] is True
    assert report["gateway"]["requests"] == 0
    assert "resources" in report
    assert all(item["status"] == "completed" for item in report["challenges"])
    run_dir = tmp_path / "runs" / "e2e"
    kinds = [item["kind"] for item in read_events(run_dir)]
    assert "run_started" in kinds and "run_finished" in kinds
    assert "task_dispatched" in kinds and "task_finished" in kinds
    workspace = run_dir / "workspaces" / "c-offline"
    assert (workspace / "files" / "a.txt").read_bytes() == b"hello"
    assert "Offline Challenge" in (workspace / "challenge.md").read_text()
    assert "c-online" in platform.started
    assert "c-offline" not in platform.started


def test_runner_logs_file_and_download_errors(tmp_path: Path) -> None:
    platform = FakePlatform(completed={"c-online", "c-offline"})
    platform.fail_files_for = "c-online"
    platform.fail_download_for = "c-offline"
    config = make_config(tmp_path)
    report = run_attempt(
        config,
        run_id="errors",
        platform=platform,
        log=lambda _m: None,
        stop_event=threading.Event(),
        poll_interval_s=0.02,
    )
    assert report["status"] == "completed"
    kinds = [item["kind"] for item in read_events(tmp_path / "runs" / "errors")]
    assert "files_error" in kinds and "download_error" in kinds


def test_runner_unconfirmed_platform_hits_deadline_with_hint(tmp_path: Path) -> None:
    platform = FakePlatform(completed=set())
    config = make_config(
        tmp_path,
        worker_env={"MOCK_REASON_OUTPUT": '{"accepted": false, "reason": "no"}'},
        attempt_duration_s=0.5,
    )
    report = run_attempt(
        config,
        run_id="unconfirmed",
        platform=platform,
        log=lambda _m: None,
        stop_event=threading.Event(),
        poll_interval_s=0.02,
    )
    assert report["status"] == "deadline"
    assert report["solved"] == 0
    assert report["platform_confirmed"] is True
    detail_status = {item["code"]: item for item in report["challenges"]}
    assert detail_status["c-offline"]["status"] == "active"
    run_dir = tmp_path / "runs" / "unconfirmed"
    store = GraphStore(run_dir / "graph.db")
    try:
        offline = store.get_project("c-offline")
        assert len(offline.facts) == 3
        assert any("平台尚未确认" in hint.content for hint in offline.hints)
    finally:
        store.close()


def test_runner_stopped_and_stop_event(tmp_path: Path) -> None:
    platform = FakePlatform(completed=set())
    config = make_config(tmp_path, worker_env={"MOCK_BOOTSTRAP_DELAY": "5"})
    stop = threading.Event()
    stop.set()
    report = run_attempt(
        config,
        run_id="stopped",
        platform=platform,
        log=lambda _m: None,
        stop_event=stop,
        poll_interval_s=0.02,
    )
    assert report["status"] == "stopped"
    assert report["solved"] == 0


def test_runner_hosted_profile_artifacts_permissions_and_platform_error(tmp_path: Path) -> None:
    platform = FakePlatform(completed={"c-online", "c-offline"})
    config = make_config(tmp_path, run_mode="hosted")
    report = run_attempt(
        config,
        run_id="hosted",
        platform=platform,
        log=lambda _m: None,
        stop_event=threading.Event(),
        poll_interval_s=0.02,
    )
    assert report["status"] == "completed" and report["solved"] == 2
    run_dir = tmp_path / "runs" / "hosted"
    assert (run_dir.stat().st_mode & 0o777) == 0o711
    for name in ("runlog.jsonl", "graph.db", "report.json"):
        path = run_dir / name
        assert (path.stat().st_mode & 0o077) == 0
    for name in ("graph.db-wal", "graph.db-shm"):
        wal = run_dir / name
        if wal.exists():
            assert (wal.stat().st_mode & 0o077) == 0
    snapshots = list((run_dir / "workspaces").glob("*/.arena/graphs/*/graph.yaml"))
    assert all((path.stat().st_mode & 0o077) == 0 for path in snapshots)

    error_platform = FakePlatform(completed=set())
    error_platform.checker_error = True
    config2 = make_config(tmp_path, attempt_duration_s=0.4)
    report2 = run_attempt(
        config2,
        run_id="platform_error",
        platform=error_platform,
        log=lambda _m: None,
        stop_event=threading.Event(),
        poll_interval_s=0.02,
    )
    assert report2["platform_confirmed"] is False
    assert report2["solved"] == 0
    assert all(item["status"] != "completed" for item in report2["challenges"])


def test_runner_no_challenges_raises(tmp_path: Path) -> None:
    class EmptyPlatform(FakePlatform):
        def list_challenges(self) -> list[ChallengeMeta]:
            return []

    config = make_config(tmp_path)
    with pytest.raises(RuntimeError):
        run_attempt(
            config,
            run_id="empty",
            platform=EmptyPlatform(),
            log=lambda _m: None,
            stop_event=threading.Event(),
            poll_interval_s=0.02,
        )


def test_brief_goal_worker_env_and_env_hint(tmp_path: Path) -> None:
    platform = FakePlatform(completed=set())
    challenge = platform.list_challenges()[0]
    brief = build_challenge_brief(challenge, [("a.txt", 5)])
    assert "Online Challenge" in brief and "target_addr" in brief and "files/a.txt" in brief
    assert "category: web" in brief
    assert "tags: online" in brief
    assert "solve the web target" in brief
    assert "需要正确 flag 数: 1" in build_goal(challenge)
    offline = platform.list_challenges()[1]
    assert "需要正确 flag 数: 1" in build_goal(offline)
    zero_flag = replace(challenge, flag_count=0)
    assert "需要正确 flag 数" not in build_goal(zero_flag)

    config = make_config(tmp_path)
    env = _worker_env(
        config,
        gateway_url="http://127.0.0.1:2/v1",
        platform_proxy_url="http://127.0.0.1:3",
        deadline=99.0,
        source_env={
            "PATH": "/usr/bin",
            "ARENA_TARGET_PROXY": "socks5h://127.0.0.1:4",
            "ARENA_SOLVER_TOKEN": "hidden",
            "ARENA_MODEL_API_KEY": "hidden",
        },
    )
    assert env["NO_PROXY"].startswith("127.0.0.1,localhost")
    assert "ARENA_SOLVER_TOKEN" not in env and "ARENA_MODEL_API_KEY" not in env

    store = GraphStore(":memory:")
    server = GraphServer(store)
    client = GraphClient(server.start())
    try:
        client.create_project("c-online", "Online", "origin", "goal")
        hint = _make_env_hint(platform, client)
        hint("c-online", f"{HINT_ENV_RECREATED}（旧地址可能已失效）", "tester")
        hints = client.get_project("c-online")["hints"]
        assert any("10.0.0.1:80" in item["content"] for item in hints)
    finally:
        server.stop()
        store.close()


def test_stage_challenges_downloads_nested_multiple_files(tmp_path: Path) -> None:
    class MultiFilePlatform(FakePlatform):
        def list_files(self, code: str) -> list[FileEntry]:
            return [
                FileEntry(name="a.txt", path="nested/a.txt", size=5, type="file"),
                FileEntry(name="b.txt", path="nested/b.txt", size=5, type="file"),
            ]

    class GraphSink:
        def create_project(self, *args: object, **kwargs: object) -> dict:
            return {}

    platform = MultiFilePlatform()
    backend = ProjectWorkspace(tmp_path / "ws")
    _stage_challenges(platform, GraphSink(), backend, platform.list_challenges()[:1], lambda *_args: None)
    base = tmp_path / "ws" / "c-online" / "files" / "nested"
    assert (base / "a.txt").read_bytes() == b"hello"
    assert (base / "b.txt").read_bytes() == b"hello"
