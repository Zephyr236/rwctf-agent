"""重构后核心模块的分支补全测试（models/config/drivers/health/mock/common/workspace/runner helpers）。"""

from __future__ import annotations

import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from arena.config import ConfigError, ModelConfig, load_env_config
from arena.dispatcher.models import (
    DispatchSettings,
    RuntimeConfig,
    TasksConfig,
    WorkerConfig,
)
from arena.dispatcher.output_parser import extract_json_object
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.tasks import common
from arena.dispatcher.workers import health as health_mod
from arena.dispatcher.workers import mock_worker
from arena.dispatcher.workers.adapters.agent_cli import AgentCliDriver
from arena.dispatcher.workers.adapters.mock import MockDriver
from arena.dispatcher.workers.base import DriverResult, WorkerDriver
from arena.dispatcher.workers.health import HealthResult
from arena.graph.client import ApiResult
from arena.graph.store import GraphError
from arena.platform.base import PlatformError
from arena.runner import (
    _challenge_target,
    _collect_results,
    _make_env_hint,
    _platform_completed,
    _prepare_run_dir,
    _safe_relpath,
    _snapshot_view,
)
from arena.worker.agent import WorkerAgent
from arena.worker.tools import WorkerTools


def test_models_validation_errors() -> None:
    for kwargs in (
        {"bootstrap_timeout_s": 0},
        {"bootstrap_conclude_timeout_s": 0},
        {"reason_timeout_s": 0},
        {"explore_timeout_s": 0},
        {"explore_conclude_timeout_s": 0},
        {"reason_max_intents": 0},
    ):
        with pytest.raises(ValueError):
            TasksConfig(**kwargs).validate()
    TasksConfig().validate()
    for kwargs in (
        {"interval_s": 0},
        {"healthcheck_timeout_s": 0},
        {"max_workers": 0},
        {"max_project_workers": 0},
        {"max_running_projects": -1},
        {"worker_healthcheck": "weird"},
        {"prompt_group": " "},
    ):
        with pytest.raises(ValueError):
            RuntimeConfig(**kwargs).validate()
    RuntimeConfig().validate()
    for overrides in (
        {"name": " "},
        {"task_types": ()},
        {"task_types": ("bad",)},
        {"max_running": 0},
        {"priority": -1},
    ):
        values = {"name": "w"}
        values.update(overrides)
        with pytest.raises(ValueError):
            WorkerConfig(**values).validate()
    WorkerConfig(name="w").validate()
    with pytest.raises(ValueError):
        DispatchSettings(workers=()).validate()
    with pytest.raises(ValueError):
        DispatchSettings(workers=(WorkerConfig(name="a"), WorkerConfig(name="a"))).validate()
    DispatchSettings(workers=(WorkerConfig(name="a"),)).validate()


def test_config_model_validation_branches(tmp_path: Path) -> None:
    base = ModelConfig(name="m", base_url="http://127.0.0.1:1/v1", api_key="k", allowed_models=("m",))
    base.validate()
    cases = [
        {"name": " "},
        {"base_url": " "},
        {"api_key": ""},
        {"allowed_models": ()},
        {"allowed_models": ("other",)},
        {"timeout_s": 0},
        {"max_concurrency": 0},
        {"max_retries": -1},
        {"initial_concurrency": 9},
    ]
    for overrides in cases:
        values = {
            "name": base.name,
            "base_url": base.base_url,
            "api_key": base.api_key,
            "allowed_models": base.allowed_models,
            "timeout_s": base.timeout_s,
            "max_concurrency": base.max_concurrency,
            "max_retries": base.max_retries,
            "initial_concurrency": base.initial_concurrency,
        }
        values.update(overrides)
        with pytest.raises(ConfigError):
            ModelConfig(**values).validate()

    env = {
        "ARENA_RUN_MODE": "local-interactive",
        "ARENA_SOLVER_API_BASE": "http://127.0.0.1:9/openapi/v1",
        "ARENA_SOLVER_TOKEN": "t",
        "ARENA_MODEL_NAME": "test-model",
        "ARENA_MODEL_BASE_URL": "http://127.0.0.1:9/v1",
        "ARENA_MODEL_API_KEY": "k",
        "ARENA_ALLOWED_MODELS": "test-model",
        "ARENA_MAX_ONLINE_ENVS": "3",
        "ARENA_ENV_DURATION_S": "1800",
        "ARENA_ATTEMPT_DURATION_S": "18000",
        "ARENA_RUNS_DIR": str(tmp_path),
        "ARENA_SOLVER_UID": "1000",
    }
    load_env_config(env)
    for key, value in (
        ("ARENA_ENV_RETRY_S", "0"),
        ("ARENA_CLOSE_GRACE_S", "0"),
        ("ARENA_SOLVER_UID", "0"),
        ("ARENA_SOLVER_GID", "0"),
        ("ARENA_ENV_DURATION_S", "-1"),
        ("ARENA_MAX_ONLINE_ENVS", "-1"),
    ):
        bad = dict(env)
        bad[key] = value
        with pytest.raises(ConfigError):
            load_env_config(bad)


def test_output_parser_extra_paths() -> None:
    assert extract_json_object('{{broken {"a": 1}') == {"a": 1}
    assert extract_json_object('x ```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(ValueError):
        extract_json_object("   ")
    assert extract_json_object('{"a": } {"b": 2}') == {"b": 2}


def test_worker_agent_nonstring_content_and_dict_arguments(tmp_path: Path) -> None:
    class Model:
        def __init__(self, responses: list[dict]) -> None:
            self.responses = list(responses)

        def chat(self, messages, **kwargs):
            return self.responses.pop(0)

    responses = [
        {
            "choices": [
                {
                    "message": {
                        "content": 123,
                        "tool_calls": [
                            {
                                "id": "1",
                                "function": {"name": "write_file", "arguments": {"path": "a.txt", "content": "x"}},
                            }
                        ],
                    }
                }
            ]
        },
        {"choices": [{"message": {"content": "done"}}]},
    ]
    tools = WorkerTools(tmp_path, challenge="c1", platform=None)
    agent = WorkerAgent(tmp_path, "s", Model(responses), tools)
    assert agent.run("p") == "done"
    assert (tmp_path / "a.txt").read_text() == "x"


def test_drivers_and_health(monkeypatch) -> None:
    mock = MockDriver()
    worker = WorkerConfig(name="m", type="mock")
    assert mock.check_health(worker, timeout=1).ok is True
    res = mock.build_execute(worker, "p", "s")
    assert isinstance(res, DriverResult) and res.session == "s" and res.argv[1].endswith("mock_worker.py")
    conclude_argv = mock.build_conclude(worker, "p", "s")
    assert conclude_argv == mock._argv(worker, "p", "s", resume=True)
    assert "--resume" in conclude_argv and "--resume" not in res.argv
    assert conclude_argv[conclude_argv.index("--session-id") + 1] == "s"
    assert mock.prepare_session() and mock.extract_response_text("out", "") == "out"
    assert mock.extract_session("s", "", "") == "s"

    class Dummy(WorkerDriver):
        type_name = "dummy"

        def check_health(self, worker, *, timeout):
            return HealthResult(ok=True)

        def build_execute(self, worker, prompt, session):
            return DriverResult(argv=["x"])

        def build_conclude(self, worker, prompt, session):
            return ["y"]

    dummy = Dummy()
    assert dummy.supports_conclude() is True
    assert dummy.prepare_session() is None
    assert dummy.extract_session(None, "", "session id: abc") is None

    cli = AgentCliDriver()
    assert cli.check_health(WorkerConfig(name="a", type="agent_cli", env={}), timeout=1).ok is False
    with pytest.raises(ValueError):
        cli.build_execute(worker, "p", None)
    exe = cli.build_execute(worker, "p", "sess")
    assert exe.session == "sess" and "--session-id" in exe.argv and exe.argv[-2:] == ["--prompt", "p"]
    assert "--resume" in cli.build_conclude(worker, "p", "sess")

    class Handler(BaseHTTPRequestHandler):
        status = 200

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            self.send_response(self.status)
            self.end_headers()
            self.wfile.write(b'{"status": "ok"}')

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        ok = cli.check_health(WorkerConfig(name="a", type="agent_cli", env={"ARENA_GATEWAY_URL": url}), timeout=2)
        assert ok.ok is True
        Handler.status = 503
        bad = health_mod.http_ping_health(url, 2)
        assert bad.ok is False and bad.status == 503
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    down = health_mod.http_ping_health(f"http://127.0.0.1:{port}/v1", 0.2)
    assert down.ok is False and down.status == 0


def test_mock_worker_main(monkeypatch, capsys) -> None:
    monkeypatch.setenv("ARENA_TASK_PHASE", "bootstrap")
    assert mock_worker.main([]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["accepted"] is True
    monkeypatch.setenv("ARENA_TASK_PHASE", "explore_execute")
    monkeypatch.setenv("MOCK_EXPLORE_EXECUTE_OUTPUT", '{"custom": true}')
    assert mock_worker.main([]) == 0
    assert json.loads(capsys.readouterr().out) == {"custom": True}
    monkeypatch.setenv("MOCK_EXPLORE_EXECUTE_OUTPUT", "EXIT:7")
    assert mock_worker.main([]) == 7
    capsys.readouterr()
    monkeypatch.setenv("MOCK_EXPLORE_EXECUTE_OUTPUT", "EXIT:bad")
    assert mock_worker.main([]) == 1
    capsys.readouterr()
    monkeypatch.setenv("MOCK_EXPLORE_EXECUTE_DELAY", "bad")
    monkeypatch.setenv("MOCK_EXPLORE_EXECUTE_OUTPUT", "{}")
    assert mock_worker.main([]) == 0
    capsys.readouterr()
    monkeypatch.delenv("ARENA_TASK_PHASE", raising=False)
    assert mock_worker.main([]) == 0
    assert json.loads(capsys.readouterr().out)["accepted"] is True


def test_common_helpers_errors(monkeypatch) -> None:
    assert common.worker_env_with_phase({"A": "1"}, "bootstrap") == {"A": "1", "ARENA_TASK_PHASE": "bootstrap"}

    class Client:
        def __init__(self) -> None:
            self.mode = "ok"
            self.calls: list[tuple] = []

        def get_project(self, project_id: str):
            return self.mode

        def add_hint_api(self, *args):
            self.calls.append(("add_hint", args))
            if self.mode == "raise":
                raise RuntimeError("boom")
            if self.mode == "500":
                return ApiResult(500)
            return ApiResult(200)

        def release_reason_api(self, *args):
            self.calls.append(("release_reason", args))
            return ApiResult(500)

        def release_intent_api(self, *args):
            self.calls.append(("release_intent", args))
            return ApiResult(500)

        def conclude_intent_api(self, *args):
            self.calls.append(("conclude", args))
            return ApiResult(403)

        def heartbeat_api(self, *args):
            return ApiResult(200)

    cl = Client()
    cl.mode = {"project": {"status": "idle"}}
    assert common.project_status(cl, "p") == "idle"
    cl.mode = {"project": "bad"}
    assert common.project_status(cl, "p") == ""
    cl.mode = []
    assert common.project_status(cl, "p") == ""
    cl.mode = "raise"
    assert common.project_status(cl, "p") == ""

    cl.mode = "ok"
    common.add_feedback_hint(cl, "p", "hint")
    assert cl.calls[-1] == ("add_hint", ("p", "hint", "dispatcher.judge"))
    cl.mode = "500"
    common.add_feedback_hint(cl, "p", "hint")
    assert cl.calls[-1][0] == "add_hint"
    cl.mode = "raise"
    common.add_feedback_hint(cl, "p", "hint")  # 异常被吞掉，调用仍发生
    assert sum(1 for name, _args in cl.calls if name == "add_hint") == 3

    common.best_effort_release_reason(cl, "p", "w")
    assert cl.calls[-1] == ("release_reason", ("p", "w"))
    common.best_effort_release(cl, "p", "i", "w")
    assert cl.calls[-1] == ("release_intent", ("p", "i", "w"))
    assert common.write_conclude_result(cl, "p", "i", "w", "d", source="s", phase_ms=1) == "failed"
    assert ("conclude", ("p", "i", "w", "d")) in cl.calls
    assert cl.calls[-1] == ("release_intent", ("p", "i", "w"))


def test_workspace_chown_paths_without_privileges(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr("arena.dispatcher.runtime.workspace.os.chown", lambda *a, **k: calls.append(a))
    backend = ProjectWorkspace(tmp_path / "ws", solver_uid=1000, solver_gid=1000)
    backend.ensure_running("p1", chown_tree=True)
    ws = backend.workspace_dir("p1")
    (ws / "files").mkdir()
    (ws / "files" / "a.txt").write_text("x")
    link = ws / "link"
    link.symlink_to(ws / "files" / "a.txt")
    backend.chown_tree("p1")
    assert calls and any(item[1] == 1000 for item in calls)
    assert all("link" not in str(item[0]) for item in calls)
    target = str(ws / ".arena" / "graphs" / "phase" / "graph.yaml")
    backend.write_text_file(str(ws), target, "content")
    assert Path(target).read_text() == "content"
    assert (Path(target).stat().st_mode & 0o077) == 0
    # OSError paths are swallowed: helpers return None without raising and state stays usable.
    monkeypatch.setattr(
        "arena.dispatcher.runtime.workspace.os.chown",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("denied")),
    )
    assert backend._chown(ws, "p1") is None
    monkeypatch.setattr(
        "arena.dispatcher.runtime.workspace.os.chmod",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("denied")),
    )
    assert backend._chmod(ws, 0o700) is None
    assert backend._identity("new") == (1001, 1001)


def test_runner_helper_edges(tmp_path: Path, monkeypatch) -> None:
    assert _safe_relpath("../..") == Path("unnamed")
    assert _safe_relpath("a/b") == Path("a/b")

    class Probe:
        def snapshot(self):
            raise RuntimeError("probe failed")

    assert _snapshot_view(Probe()) == {}  # type: ignore[arg-type]

    hint_calls: list[tuple] = []

    class HintFailClient:
        def add_hint(self, *args):
            hint_calls.append(args)
            raise GraphError("down")

    _make_env_hint(object(), HintFailClient())("c1", "环境已重新创建（旧地址可能已失效）", "t")
    assert hint_calls == [("c1", "环境已重新创建（旧地址可能已失效）", "t")]

    class ListFailPlatform:
        def list_challenges(self):
            raise PlatformError("down")

    assert _challenge_target(ListFailPlatform(), "c1") == {}
    assert _challenge_target(object(), "c1") == {}

    class BatchPlatform:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        def completed_codes(self, codes):
            if self.mode == "raise":
                raise PlatformError("x")
            return list(codes)

    assert _platform_completed(BatchPlatform("ok"), []) == set()
    assert _platform_completed(BatchPlatform("raise"), []) is None

    class CheckerPlatform:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        def challenge_completed(self, code):
            if self.mode == "raise":
                raise PlatformError("x")
            return code == "a"

    from arena.platform.base import ChallengeMeta

    challenges = [
        ChallengeMeta.from_payload({"unique_code": "a", "title": "A"}),
        ChallengeMeta.from_payload({"unique_code": "b", "title": "B"}),
    ]
    assert _platform_completed(CheckerPlatform("ok"), challenges) == {"a"}
    assert _platform_completed(CheckerPlatform("raise"), challenges) is None

    class ListerPlatform:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        def list_challenges(self):
            if self.mode == "raise":
                raise PlatformError("x")
            return [ChallengeMeta.from_payload({"unique_code": "a", "title": "A", "is_completed": True})]

    assert _platform_completed(ListerPlatform("ok"), challenges) == {"a"}
    assert _platform_completed(ListerPlatform("raise"), challenges) is None
    assert _platform_completed(object(), challenges) is None

    class BrokenGraph:
        def get_project(self, _code):
            raise GraphError("down")

    results = _collect_results(BrokenGraph(), challenges, set())  # type: ignore[arg-type]
    assert all(item["status"] == "unknown" for item in results)
    results_none = _collect_results(BrokenGraph(), challenges, None)  # type: ignore[arg-type]
    assert all(item["status"] == "unknown" for item in results_none)

    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    (run_dir / "graph.db").write_text("x")
    out = _prepare_run_dir(str(tmp_path / "runs"), "r1")
    assert (out / "graph.db").stat().st_mode & 0o077 == 0
