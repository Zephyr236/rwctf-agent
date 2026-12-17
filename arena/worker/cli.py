"""Worker CLI 入口：`python -m arena.worker.cli --session-id <id> --prompt <text> [--resume]`。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from arena.gateway import ModelClient, ModelError
from arena.platform.proxy import SubmitProxyClient
from arena.worker.agent import WorkerAgent
from arena.worker.tools import WorkerTools


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def build_agent(workdir: Path, session_id: str) -> WorkerAgent:
    """从 Worker 进程环境装配 ModelClient、平台代理工具与 WorkerAgent。"""
    gateway_url = os.environ.get("ARENA_GATEWAY_URL", "").strip()
    model_name = os.environ.get("ARENA_MODEL_NAME", "").strip()
    if not gateway_url or not model_name:
        raise ValueError("ARENA_GATEWAY_URL and ARENA_MODEL_NAME are required")
    model_timeout = _float_env("ARENA_MODEL_TIMEOUT_S", 600.0)
    model = ModelClient(gateway_url, model_name, timeout_s=model_timeout)
    challenge = os.environ.get("ARENA_CHALLENGE", "").strip()
    proxy_url = os.environ.get("ARENA_PLATFORM_PROXY_URL", "").strip()
    platform = SubmitProxyClient(proxy_url) if proxy_url and challenge else None
    tools = WorkerTools(
        workdir,
        challenge=challenge,
        platform=platform,
        bash_auto_bg_s=_float_env("ARENA_BASH_AUTO_BG_S", 45.0),
        bash_max_timeout_s=_float_env("ARENA_BASH_MAX_TIMEOUT_S", 120.0),
        jobs_limit=_int_env("ARENA_JOBS_LIMIT", 4),
    )
    return WorkerAgent(
        workdir,
        session_id,
        model,
        tools,
        max_turns=_int_env("ARENA_MAX_TURNS", 200),
        model_timeout_s=model_timeout,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Worker CLI agent")
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--workdir", default=None)
    args = parser.parse_args(argv)
    os.umask(0o077)
    workdir = Path(args.workdir) if args.workdir else Path.cwd()
    try:
        agent = build_agent(workdir, args.session_id)
    except ValueError as exc:
        print(f"worker config error: {exc}", file=sys.stderr)
        return 2
    try:
        output = agent.run(args.prompt, resume=args.resume)
    except (ModelError, ValueError) as exc:
        print(f"worker error: {exc}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
