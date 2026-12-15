#!/usr/bin/env python3
"""Development-side preflight checks before starting an attempt."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arena.config import ConfigError, EnvConfig, load_env_config  # noqa: E402
from arena.resources import make_probe  # noqa: E402


def check_config(config: EnvConfig) -> list[str]:
    try:
        config.validate()
    except ConfigError as exc:
        return [str(exc)]
    return []


def run_preflight(
    environ: Mapping[str, str] | None = None, *, check_resources: bool = True
) -> tuple[bool, list[str], EnvConfig | None]:
    messages: list[str] = []
    try:
        config = load_env_config(environ)
    except ConfigError as exc:
        return False, [f"config error: {exc}"], None
    problems = check_config(config)
    if problems:
        return False, problems, config
    messages.append(
        f"config ok: run_mode={config.run_mode}, model={config.model.name}, "
        f"allowed_models={list(config.model.allowed_models)}, limits={config.limits}"
    )
    if check_resources:
        try:
            snapshot = make_probe(config.resource_probe).snapshot()
            messages.append(
                f"resources: available_mb={snapshot.available_mb:.0f} total_mb={snapshot.total_mb:.0f} "
                f"cpu={snapshot.cpu_count} source={snapshot.source}"
            )
        except Exception as exc:
            messages.append(f"resource probe failed: {exc}")
    return True, messages, config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Preflight checks for the competition agent")
    parser.add_argument("--no-resources", action="store_true", help="skip resource probe")
    args = parser.parse_args(argv)
    ok, messages, _config = run_preflight(check_resources=not args.no_resources)
    for message in messages:
        print(message)
    return 0 if ok else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
