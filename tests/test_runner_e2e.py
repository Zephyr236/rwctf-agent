import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from arena.config import DispatcherConfig, EnvConfig, Limits, ModelConfig, SolverConfig
from arena.platform.base import ChallengeMeta, FileEntry, PlatformError, SubmitResult
from arena.runner import _platform_completed, run_attempt


class ModelServer:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.dispatcher_payload = {
            "solvers": {"c-online": 1, "c-offline": 1},
            "envs": ["c-online"],
            "reason": "e2e allocation",
        }
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.url = ""

    def start(self) -> "ModelServer":
        server_self = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode() or "{}")
                with server_self.lock:
                    server_self.requests.append(payload)
                if payload.get("tools"):
                    solved = False
                    for item in payload.get("messages", []):
                        if isinstance(item, dict) and item.get("role") == "tool":
                            try:
                                content = json.loads(str(item.get("content") or ""))
                            except (ValueError, TypeError):
                                continue
                            if isinstance(content, dict) and content.get("correct") is True:
                                solved = True
                    if solved:
                        call = {
                            "name": "conclude_fact",
                            "arguments": json.dumps(
                                {
                                    "description": "solved via flag",
                                    "complete_from": ["self"],
                                    "complete_description": "flag verified by platform",
                                }
                            ),
                        }
                    else:
                        call = {"name": "submit_flag", "arguments": json.dumps({"flag": "flag{ok}"})}
                    message = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"id": "call_1", "type": "function", "function": call},
                        ],
                    }
                else:
                    message = {
                        "role": "assistant",
                        "content": json.dumps(server_self.dispatcher_payload),
                    }
                body = json.dumps(
                    {
                        "choices": [{"message": message}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)


class FakePlatform:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.closed: list[str] = []
        self.submitted: list[tuple[str, str]] = []
        self.completed: set[str] = set()

    def list_challenges(self) -> list[ChallengeMeta]:
        return [
            ChallengeMeta.from_payload(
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
                }
            ),
            ChallengeMeta.from_payload(
                {
                    "unique_code": "c-offline",
                    "title": "Offline Challenge",
                    "description": "solve the crypto file",
                    "category": "crypto",
                    "points": 1000,
                    "flag_count": 1,
                    "container_addr": [],
                }
            ),
        ]

    def list_files(self, code: str) -> list[FileEntry]:
        if code == "c-online":
            raise PlatformError("no files endpoint for online challenge")
        return [
            FileEntry(name="a.txt", path="a.txt", size=5, type="file"),
            FileEntry(name="bad.bin", path="bad.bin", size=3, type="file"),
        ]

    def download_file(self, code: str, entry: FileEntry) -> bytes:
        if entry.path == "bad.bin":
            raise PlatformError("download failed")
        return b"hello"

    def start_env(self, code: str) -> dict:
        self.started.append(code)
        return {"unique_code": code, "container_status": "running"}

    def close_env(self, code: str) -> dict:
        self.closed.append(code)
        return {"unique_code": code, "closed": True}

    def submit_flag(self, code: str, flag: str) -> SubmitResult:
        self.submitted.append((code, flag))
        self.completed.add(code)
        return SubmitResult(correct=True, message="ok", is_completed=True, correct_flag_count=1, total_flag_count=1)

    def completed_codes(self, codes: list[str]) -> set[str]:
        return {code for code in codes if code in self.completed}

    def challenge_completed(self, code: str) -> bool:
        return code in self.completed


def make_config(tmp_path: Path, model_url: str, **overrides) -> EnvConfig:
    model = ModelConfig(
        name="test-model",
        base_url=model_url + "/v1",
        api_key="test-key",
        allowed_models=("test-model",),
        timeout_s=10.0,
        max_concurrency=4,
        max_retries=1,
        retry_backoff_s=0.01,
    )
    solver = SolverConfig(
        bootstrap_timeout_s=10.0,
        explore_timeout_s=10.0,
        reason_timeout_s=5.0,
        wrap_timeout_s=2.0,
        heartbeat_interval_s=1.0,
        max_turns=5,
        bash_auto_bg_s=1.0,
        bash_max_timeout_s=2.0,
        idle_backoff_s=0.05,
        jobs_limit=2,
    )
    dispatcher = DispatcherConfig(
        interval_s=0.2,
        model_timeout_s=5.0,
        memory_reserve_mb=0.0,
        per_solver_mb=1.0,
        env_retry_s=0.2,
        close_grace_s=2.0,
    )
    return EnvConfig(
        run_mode="local-interactive",
        solver_api_base="http://127.0.0.1:9/openapi/v1",
        solver_token="test-token",
        model=model,
        limits=Limits(max_online_envs=1, env_duration_s=60.0, attempt_duration_s=30.0),
        resource_probe="host",
        runs_dir=str(tmp_path / "runs"),
        solver=solver,
        dispatcher=dispatcher,
    )


@pytest.fixture()
def model_server():
    server = ModelServer().start()
    yield server
    server.stop()


def test_runner_end_to_end(tmp_path: Path, model_server: ModelServer) -> None:
    config = make_config(tmp_path, model_server.url)
    platform = FakePlatform()
    logs: list[str] = []
    report = run_attempt(
        config,
        run_id="e2e",
        platform=platform,
        log=logs.append,
        stop_event=threading.Event(),
        poll_interval_s=0.05,
    )
    assert report["status"] == "completed"
    assert report["solved"] == 2
    assert report["total"] == 2
    assert {item["code"] for item in report["challenges"]} == {"c-online", "c-offline"}
    assert report["last_allocation"]["solvers"] == {"c-online": 1, "c-offline": 1}
    assert sorted(platform.started) == ["c-offline", "c-online"]
    assert platform.closed == ["c-online"]
    run_dir = tmp_path / "runs" / "e2e"
    for name in ("report.json", "dispatcher.json", "runlog.jsonl", "graph.db"):
        assert (run_dir / name).exists(), name
    assert (run_dir / "staging" / "c-offline" / "challenge.md").exists()
    assert (run_dir / "staging" / "c-offline" / "files" / "a.txt").read_text(encoding="utf-8") == "hello"
    assert not (run_dir / "staging" / "c-offline" / "files" / "bad.bin").exists()
    lane_dir = run_dir / "work" / "c-offline" / "lane-0"
    assert (lane_dir / "challenge.md").exists()
    assert (lane_dir / "files" / "a.txt").read_text(encoding="utf-8") == "hello"
    assert (run_dir / "work" / "c-offline" / "lane-0.log").exists()
    saved = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert saved["status"] == "completed"
    assert saved["gateway"]["requests"] >= 2
    assert "resources" in saved and saved["resources"]["total_mb"] > 0
    kinds = [json.loads(line)["kind"] for line in (run_dir / "runlog.jsonl").read_text(encoding="utf-8").splitlines()]
    assert "run_started" in kinds and "run_finished" in kinds
    assert "files_error" in kinds and "download_error" in kinds
    assert any("run finished" in line for line in logs)


def test_hosted_profile_runs_without_browser_use(tmp_path: Path, model_server: ModelServer) -> None:
    from dataclasses import replace

    config = replace(make_config(tmp_path, model_server.url), run_mode="hosted")
    report = run_attempt(
        config,
        run_id="hosted",
        platform=FakePlatform(),
        log=lambda _m: None,
        stop_event=threading.Event(),
        poll_interval_s=0.05,
    )
    assert report["status"] == "completed"
    assert report["total"] == 2 and report["solved"] == 2
    assert report["platform_confirmed"] is True


def test_runner_stopped_and_deadline(tmp_path: Path, model_server: ModelServer) -> None:
    model_server.dispatcher_payload = {"solvers": {"c-online": 0, "c-offline": 0}, "envs": [], "reason": "none"}
    config = make_config(tmp_path, model_server.url)
    stop = threading.Event()
    stop.set()
    report = run_attempt(
        config,
        run_id="stopped",
        platform=FakePlatform(),
        log=lambda _m: None,
        stop_event=stop,
        poll_interval_s=0.05,
    )
    assert report["status"] == "stopped"
    assert report["solved"] == 0
    report2 = run_attempt(
        config,
        run_id="deadline",
        platform=FakePlatform(),
        log=lambda _m: None,
        stop_event=threading.Event(),
        poll_interval_s=0.05,
        minutes=0.001,
    )
    assert report2["status"] == "deadline"


def test_runner_no_challenges(tmp_path: Path, model_server: ModelServer) -> None:
    class EmptyPlatform(FakePlatform):
        def list_challenges(self) -> list[ChallengeMeta]:
            return []

    config = make_config(tmp_path, model_server.url)
    with pytest.raises(RuntimeError):
        run_attempt(config, run_id="empty", platform=EmptyPlatform(), log=lambda _m: None, stop_event=threading.Event())


def test_runner_minutes_override(tmp_path: Path, model_server: ModelServer) -> None:
    config = make_config(tmp_path, model_server.url)
    start = time.time()
    report = run_attempt(
        config,
        run_id="short",
        platform=FakePlatform(),
        log=lambda _m: None,
        stop_event=threading.Event(),
        poll_interval_s=0.02,
        minutes=0.01,
    )
    assert report["status"] in ("deadline", "completed")
    assert report["elapsed_s"] < 10
    assert time.time() - start < 10


def test_solver_env_injects_target_proxy_and_excludes_secrets(tmp_path: Path) -> None:
    from arena.runner import _solver_env

    config = make_config(tmp_path, "http://127.0.0.1:9")
    env = _solver_env(
        config,
        graph_url="http://127.0.0.1:1",
        gateway_url="http://127.0.0.1:2/v1",
        platform_proxy_url="http://127.0.0.1:3",
        deadline=123.0,
        source_env={
            "PATH": "/usr/bin",
            "HOME": "/root",
            "ARENA_MODEL_API_KEY": "secret-model-key",
            "ARENA_SOLVER_TOKEN": "secret-solver-token",
            "ARENA_TARGET_PROXY": "socks5h://user:pass@10.0.0.1:1080",
        },
    )
    assert env["PATH"] == "/usr/bin"
    assert "HOME" not in env and "TMPDIR" not in env
    assert env["ALL_PROXY"] == "socks5h://user:pass@10.0.0.1:1080"
    assert env["HTTP_PROXY"] == "socks5h://user:pass@10.0.0.1:1080"
    assert "127.0.0.1" in env["NO_PROXY"]
    assert "ARENA_MODEL_API_KEY" not in env and "ARENA_SOLVER_TOKEN" not in env
    assert env["ARENA_PLATFORM_PROXY_URL"] == "http://127.0.0.1:3"


def test_platform_completed_helper_fallbacks() -> None:
    challenges = [ChallengeMeta.from_payload({"unique_code": "c1", "title": "C1"})]

    class ListOnly:
        def list_challenges(self) -> list[ChallengeMeta]:
            return [ChallengeMeta.from_payload({"unique_code": "c1", "title": "C1", "is_completed": True})]

    class Broken:
        def list_challenges(self) -> list[ChallengeMeta]:
            raise PlatformError("down")

    class Batched:
        def completed_codes(self, codes: list[str]) -> set[str]:
            return {code for code in codes if code == "c1"}

    assert _platform_completed(Batched(), challenges) == {"c1"}
    assert _platform_completed(ListOnly(), challenges) == {"c1"}
    assert _platform_completed(Broken(), challenges) is None
    assert _platform_completed(object(), challenges) is None


def test_scrub_runtime_secrets_removes_credentials(monkeypatch) -> None:
    from arena.runner import _scrub_runtime_secrets

    for key in ("ARENA_SOLVER_TOKEN", "ARENA_MODEL_API_KEY", "BENCHMARK_TOKEN"):
        monkeypatch.setenv(key, "secret")
    monkeypatch.setenv("ARENA_MODEL_NAME", "kept")
    _scrub_runtime_secrets()
    import os

    for key in ("ARENA_SOLVER_TOKEN", "ARENA_MODEL_API_KEY", "BENCHMARK_TOKEN"):
        assert key not in os.environ
    assert os.environ["ARENA_MODEL_NAME"] == "kept"


def test_stage_challenges_starts_offline_and_logs_errors(tmp_path: Path, model_server: ModelServer) -> None:
    from arena.graph.client import GraphClient
    from arena.graph.server import GraphServer
    from arena.graph.store import GraphStore
    from arena.runner import _stage_challenges

    store = GraphStore(":memory:")
    server = GraphServer(store)
    client = GraphClient(server.start())
    events: list[tuple[str, dict]] = []
    try:
        platform = FakePlatform()
        original = platform.start_env

        def flaky_start(code: str) -> dict:
            if code == "c-offline":
                raise PlatformError("offline start failed")
            return original(code)

        platform.start_env = flaky_start  # type: ignore[method-assign]
        challenges = platform.list_challenges()
        _stage_challenges(
            platform,
            client,
            tmp_path / "staging",
            challenges,
            lambda name, payload: events.append((name, payload)),
        )
        assert any(name == "offline_start_error" and payload["code"] == "c-offline" for name, payload in events)
        assert platform.started == []
    finally:
        server.stop()
        store.close()
