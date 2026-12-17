"""Mock worker 子进程：按 ARENA_TASK_PHASE 与 MOCK_<PHASE>_* 环境变量模拟各类结果。"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time

DEFAULT_OUTPUTS: dict[str, str] = {
    "bootstrap": json.dumps(
        {
            "accepted": True,
            "data": {
                "fact": {"description": "mock bootstrap fact"},
                "complete": {"description": "mock bootstrap complete"},
            },
        }
    ),
    "bootstrap_conclude": json.dumps({"accepted": True, "data": {"fact": {"description": "mock bootstrap fact"}}}),
    "explore_execute": json.dumps({"accepted": True, "data": {"description": "mock explore fact"}}),
    "explore_conclude": json.dumps({"accepted": True, "data": {"description": "mock explore conclude fact"}}),
    "reason": json.dumps({"accepted": True, "data": {}}),
    "solve": json.dumps({"accepted": True, "data": {}}),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mock worker")
    parser.add_argument("--prompt", default="")
    parser.add_argument("--session-id", default="")
    parser.add_argument("--resume", action="store_true")
    parser.parse_args(argv)
    phase = os.environ.get("ARENA_TASK_PHASE", "").upper()
    delay_raw = os.environ.get(f"MOCK_{phase}_DELAY", "0") if phase else "0"
    with contextlib.suppress(ValueError):
        time.sleep(max(0.0, float(delay_raw or "0")))
    output = os.environ.get(f"MOCK_{phase}_OUTPUT") if phase else None
    if output is None:
        output = DEFAULT_OUTPUTS.get(phase.lower(), DEFAULT_OUTPUTS["reason"])
    if output.startswith("EXIT:"):
        print(f"mock worker exiting with {output}", file=sys.stderr)
        try:
            return int(output.split(":", 1)[1] or "1")
        except ValueError:
            return 1
    print(output)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
