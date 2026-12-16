#!/usr/bin/env python3
"""Competition Agent runtime entrypoint: run one attempt from injected env config."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arena.config import ConfigError, load_env_config  # noqa: E402
from arena.resources import set_oom_score_adj  # noqa: E402
from arena.runner import run_attempt  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one attempt with the Competition Agent")
    parser.add_argument("--minutes", type=float, default=None, help="shorter time window in minutes")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--runs-dir", default=None)
    args = parser.parse_args(argv)
    try:
        config = load_env_config()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    if args.runs_dir:
        config = replace(config, runs_dir=args.runs_dir)
    set_oom_score_adj(os.getpid(), -500)
    print("starting competition agent:")
    print(json.dumps(config.public_view(), ensure_ascii=False))
    stop_event = threading.Event()

    def handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        report = run_attempt(config, minutes=args.minutes, run_id=args.run_id, stop_event=stop_event)
    except Exception as exc:
        print(f"run failed: {exc}", file=sys.stderr)
        return 1
    return 0 if report.get("status") in ("completed", "deadline", "stopped") else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
