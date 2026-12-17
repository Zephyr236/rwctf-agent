"""真实 Worker CLI + 本地 ModelGateway + 假上游的集成测试（非 mock driver）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from arena.config import EnvConfig, Limits, ModelConfig, WorkerCliConfig
from arena.dispatcher.models import RuntimeConfig, TasksConfig, WorkerConfig
from arena.gateway import ModelGateway
from arena.platform.base import ChallengeMeta, FileEntry
from arena.runner import run_attempt

REPO_ROOT = str(Path(__file__).resolve().parents[1])


class FakeUpstream:
    """假 OpenAI 兼容上游：按队列返回 assistant 消息（支持 tool_calls 与最终 JSON）。"""

    def __init__(self, replies: list[dict] | None = None) -> None:
        self.replies = list(replies or [])
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode() or "{}")
                with upstream._lock:
                    upstream.requests.append(body)
                    if upstream.replies:
                        reply = upstream.replies.pop(0)
                    else:
                        reply = {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "accepted": True,
                                    "data": {
                                        "fact": {"description": "real worker fact"},
                                        "complete": {"description": "real worker complete"},
                                    },
                                }
                            ),
                        }
                payload = {
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": reply, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class RealPlatform:
    def __init__(self, completed: set[str]) -> None:
        self.completed = set(completed)
        self.started: list[str] = []
        self.closed: list[str] = []

    def list_challenges(self) -> list[ChallengeMeta]:
        return [
            ChallengeMeta.from_payload(
                {
                    "unique_code": "c-online",
                    "title": "Online",
                    "description": "solve online",
                    "points": 1000,
                    "flag_count": 1,
                    "data_plane": True,
                    "container_addr": ["10.0.0.1:80"],
                    "is_completed": "c-online" in self.completed,
                }
            ),
            ChallengeMeta.from_payload(
                {
                    "unique_code": "c-offline",
                    "title": "Offline",
                    "description": "solve offline",
                    "points": 1000,
                    "flag_count": 1,
                    "is_completed": "c-offline" in self.completed,
                }
            ),
        ]

    def list_files(self, code: str) -> list[FileEntry]:
        return []

    def download_file(self, code: str, entry: FileEntry) -> bytes:
        return b""

    def start_env(self, code: str) -> dict:
        self.started.append(code)
        return {"unique_code": code}

    def close_env(self, code: str) -> dict:
        self.closed.append(code)
        return {"closed": True}

    def challenge_completed(self, code: str) -> bool:
        return code in self.completed


def make_config(tmp_path: Path, upstream_url: str, *, worker_type: str = "agent_cli") -> EnvConfig:
    return EnvConfig(
        run_mode="local-interactive",
        solver_api_base="http://127.0.0.1:9/openapi/v1",
        solver_token="test-solver-token",
        model=ModelConfig(
            name="test-model",
            base_url=upstream_url,
            api_key="test-key",
            allowed_models=("test-model",),
            timeout_s=10.0,
            max_concurrency=2,
        ),
        limits=Limits(max_online_envs=1, env_duration_s=0.0, attempt_duration_s=30.0),
        tasks=TasksConfig(
            bootstrap_timeout_s=10.0,
            bootstrap_conclude_timeout_s=5.0,
            reason_timeout_s=5.0,
            reason_max_intents=2,
            explore_timeout_s=5.0,
            explore_conclude_timeout_s=5.0,
        ),
        runtime=RuntimeConfig(
            interval_s=0.05,
            max_workers=2,
            max_project_workers=2,
            worker_healthcheck="disabled",
        ),
        worker=WorkerConfig(name="agent", type=worker_type, max_running=2),
        worker_cli=WorkerCliConfig(),
        env_retry_s=0.1,
        close_grace_s=0.2,
        solver_uid=None,
        runs_dir=str(tmp_path / "runs"),
    )


def test_worker_cli_subprocess_with_gateway_and_session(tmp_path: Path) -> None:
    tool_call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "write_file", "arguments": json.dumps({"path": "note.txt", "content": "hi"})},
            }
        ],
    }
    final_bootstrap = {
        "role": "assistant",
        "content": json.dumps(
            {"accepted": True, "data": {"fact": {"description": "made note"}, "complete": {"description": "ok"}}}
        ),
    }
    final_conclude = {
        "role": "assistant",
        "content": json.dumps({"accepted": True, "data": {"fact": {"description": "concluded"}}}),
    }
    upstream = FakeUpstream([tool_call, final_bootstrap, final_conclude])
    gateway = ModelGateway(
        ModelConfig(
            name="test-model",
            base_url=upstream.base_url,
            api_key="test-key",
            allowed_models=("test-model",),
            timeout_s=10.0,
            max_concurrency=2,
        )
    )
    gateway_url = gateway.start()
    try:
        workdir = tmp_path / "work"
        workdir.mkdir()
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": REPO_ROOT,
            "ARENA_GATEWAY_URL": gateway_url,
            "ARENA_MODEL_NAME": "test-model",
            "ARENA_CHALLENGE": "c1",
            "ARENA_MODEL_TIMEOUT_S": "10",
        }
        cmd = [sys.executable, "-m", "arena.worker.cli", "--session-id", "s1", "--prompt", "start work"]
        first = subprocess.run(cmd, cwd=workdir, env=env, capture_output=True, text=True, timeout=30)
        assert first.returncode == 0, first.stderr
        assert "made note" in first.stdout
        assert (workdir / "note.txt").read_text() == "hi"
        assert (workdir / ".arena" / "sessions" / "s1.json").exists()
        resume = subprocess.run(
            [*cmd[:3], "--session-id", "s1", "--resume", "--prompt", "conclude now"],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert resume.returncode == 0, resume.stderr
        assert "concluded" in resume.stdout
        assert len(upstream.requests) == 3
        assert gateway.health()["stats"]["requests"] == 3
    finally:
        gateway.stop()
        upstream.close()


def test_runner_with_real_worker_cli_and_gateway(tmp_path: Path) -> None:
    upstream = FakeUpstream()
    platform = RealPlatform(completed={"c-online", "c-offline"})
    config = make_config(tmp_path, upstream.base_url)
    try:
        report = run_attempt(
            config,
            run_id="real",
            platform=platform,
            log=lambda _m: None,
            stop_event=threading.Event(),
            poll_interval_s=0.02,
        )
    finally:
        upstream.close()
    assert report["status"] == "completed"
    assert report["solved"] == 2
    assert report["gateway"]["requests"] >= 2
    assert "c-online" in platform.started
    run_dir = tmp_path / "runs" / "real"
    ws = run_dir / "workspaces" / "c-online"
    sessions = list((ws / ".arena" / "sessions").glob("*.json"))
    assert sessions
