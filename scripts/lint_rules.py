#!/usr/bin/env python3
"""Custom lint rules: environment literals, secret logging, size limits, test hygiene."""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "__pycache__", "runs", "dist", "node_modules", ".pytest_cache"}
FILE_LINE_LIMIT = 800
FUNCTION_LINE_LIMIT = 150
PARAMETER_LIMIT = 14
NESTING_LIMIT = 7

ENV_LITERAL_PATTERNS = [
    ("url_literal", re.compile(r"https?://[A-Za-z0-9]")),
    ("provider_literal", re.compile(r"\b(deepseek|anthropic|zhipu|baizhi|qwen)\b|claude-|gpt-", re.IGNORECASE)),
    ("platform_literal", re.compile(r"cyber-arena|browser-use|amr-link|open-design", re.IGNORECASE)),
    ("root_path_literal", re.compile(r"['\"]/root/")),
]
SECRET_LOG_PATTERN = re.compile(
    r"(?:print|log|logger\.[a-z]+|logging\.[a-z]+)\s*\([^)]*\b(api_key|password|solver_token|private_key)\b"
)
FLAG_LITERAL_PATTERN = re.compile(r"flag\{")
TEST_FORBIDDEN_PATTERNS = [
    ("test_skip", re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)|pytest\.skip\(")),
    ("test_network", re.compile(r"https?://(?!127\.0\.0\.1|localhost)")),
]


def _violation(path: str, line: int, rule: str, message: str) -> dict[str, Any]:
    return {"path": path, "line": line, "rule": rule, "message": message}


def _iter_functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _param_count(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    args = node.args
    names = [arg.arg for arg in ([*args.posonlyargs, *args.args, *args.kwonlyargs])]
    names = [name for name in names if name not in ("self", "cls")]
    if args.vararg:
        names.append(args.vararg.arg)
    if args.kwarg:
        names.append(args.kwarg.arg)
    return len(names)


def _nesting_depth(node: ast.AST, depth: int = 0) -> int:
    control = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith, ast.Match)
    max_depth = depth
    for child in ast.iter_child_nodes(node):
        next_depth = depth + 1 if isinstance(child, control) else depth
        max_depth = max(max_depth, _nesting_depth(child, next_depth))
    return max_depth


def _lint_regression_rules(relpath: str, text: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath in ("arena/platform/proxy.py", "arena/solver/tools.py"):
        start_pattern = re.compile(r"['\"]/start['\"]|def start_env\(|client\.start_env\(")
        for index, line in enumerate(lines, start=1):
            if "# lint-allow" in line:
                continue
            if start_pattern.search(line):
                violations.append(
                    _violation(
                        relpath,
                        index,
                        "L010-solver-env-start",
                        "solver-facing proxy/tools must not expose or call env start",
                    )
                )
    if relpath == "arena/dispatcher/allocator.py":
        double_count = re.search(r"per_solver[^\n]*\*\s*\(?\s*len\(\s*self\.active", text)
        if double_count:
            line = text[: double_count.start()].count("\n") + 1
            violations.append(
                _violation(
                    relpath,
                    line,
                    "L011-memory-gate-double-count",
                    "memory gate must not multiply per-solver estimate by active solver count",
                )
            )
    if relpath.startswith("arena/") and "self.wfile.write" in text and "BrokenPipeError" not in text:
        line = next((i for i, item in enumerate(lines, start=1) if "self.wfile.write" in item), 1)
        violations.append(
            _violation(
                relpath,
                line,
                "L012-broken-pipe",
                "HTTP writer must catch BrokenPipeError/ConnectionResetError",
            )
        )
    if relpath == "arena/dispatcher/loop.py" and "dispatcher unexpected error" in text and "traceback" not in text:
        line = next((i for i, item in enumerate(lines, start=1) if "dispatcher unexpected error" in item), 1)
        violations.append(
            _violation(relpath, line, "L013-dispatcher-traceback", "dispatcher unexpected errors must record traceback")
        )
    if relpath == "arena/dispatcher/loop.py" and ("solved_provider" not in text or "platform_solved" not in text):
        violations.append(
            _violation(
                relpath,
                1,
                "L015-complete-platform-check",
                "dispatcher must determine solved state from platform-confirmed solved_provider",
            )
        )
    if relpath == "arena/solver/tools.py" and text.count("self._require_platform_completed()") < 2:
        line = next((i for i, item in enumerate(lines, start=1) if "_tool_complete_project" in item), 1)
        violations.append(
            _violation(
                relpath,
                line,
                "L015-complete-platform-check",
                "completion tools must call _require_platform_completed()",
            )
        )
    if relpath == "arena/config.py" and "ARENA_MODEL_MAX_CONCURRENCY" not in text:
        violations.append(
            _violation(relpath, 1, "L016-model-concurrency-env", "model concurrency must be injectable via env")
        )
    if relpath == "arena/config.py" and "ARENA_MODEL_INITIAL_CONCURRENCY" not in text:
        violations.append(
            _violation(
                relpath,
                1,
                "L019-model-initial-concurrency-env",
                "adaptive concurrency initial value must be injectable via env",
            )
        )
    if relpath in ("arena/dispatcher/allocator.py", "arena/dispatcher/envcontrol.py"):
        direct_iter = re.search(r"for\s+[^:\n]+\s+in\s+self\.(?:active|_states)\.(?:values|items)\(\)", text)
        if direct_iter:
            line = text[: direct_iter.start()].count("\n") + 1
            violations.append(
                _violation(
                    relpath,
                    line,
                    "L017-dict-iteration-snapshot",
                    "iterate over a list() snapshot of shared solver/env state",
                )
            )
    if relpath == "arena/runner.py":
        if "ARENA_SOLVER_TOKEN" in text and "_scrub_runtime_secrets" not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L018-runner-secret-scrub",
                    "runner must scrub solver/model tokens from its environment before starting solvers",
                )
            )
        env_keys = re.search(r"BASE_ENV_KEYS\s*=\s*\(([^)]*)\)", text, re.S)
        if env_keys and re.search(r"\b(HOME|TMPDIR)\b", env_keys.group(1)):
            line = text[: env_keys.start()].count("\n") + 1
            violations.append(
                _violation(relpath, line, "L014-solver-home-isolation", "runner must not pass shared HOME/TMPDIR")
            )
    if relpath == "arena/dispatcher/allocator.py":
        if 'env["HOME"]' not in text or 'env["TMPDIR"]' not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L014-solver-home-isolation",
                    "allocator must set isolated HOME and TMPDIR per solver",
                )
            )
        if "self.config.solver_uid + offset" not in text or "_isolate_workdir" not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L018-runner-secret-scrub",
                    "allocator must assign per-solver uid offsets and isolate workdir ownership",
                )
            )
    if relpath == "arena/config.py" and '_required_int(env, "ARENA_SOLVER_UID")' not in text:
        violations.append(
            _violation(
                relpath,
                1,
                "L018-runner-secret-scrub",
                "ARENA_SOLVER_UID must be a required injected configuration value",
            )
        )

    return violations


def _lint_ctr5_rules(relpath: str, text: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath == "arena/solver/tools.py":
        if 'return ("read_graph",) + FINAL_TOOLS["reason"]' not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L020-reason-tool-restriction",
                    "reason task must only expose read_graph plus final action tools",
                )
            )
        if 'MID_TASK_TOOLS = ("declare_intent", "declare_intents")' not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L021-mid-task-declare",
                    "declare_intent(s) must be available mid-task in bootstrap/explore",
                )
            )
        if "target_info" not in text or "_tool_target_info" not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L022-target-info-tool",
                    "solver tools must expose target_info for querying current target addresses",
                )
            )
    if relpath == "arena/platform/proxy.py" and ('path == "/target"' not in text or "def target_info" not in text):
        violations.append(
            _violation(
                relpath,
                1,
                "L022-target-info-tool",
                "platform proxy must expose /target and target_info",
            )
        )
    if relpath == "arena/gateway.py" and ("_decrease_window_s" not in text or "now - self._last_decrease" not in text):
        violations.append(
            _violation(
                relpath,
                1,
                "L023-adaptive-limiter-debounce",
                "adaptive concurrency must debounce 429 decreases within a time window",
            )
        )
    if relpath == "arena/runner.py":
        dispatcher_priority = re.search(r"model_client\s*=\s*ModelClient\([\s\S]{0,200}?priority=True", text)
        if "ModelClient(" in text and not dispatcher_priority:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L024-priority-model-client",
                    "dispatcher ModelClient must request a priority gateway slot (priority=True)",
                )
            )
    if relpath == "arena/solver/worker.py":
        reason_priority = re.search(r"reason_model_client\s*=\s*ModelClient\([\s\S]{0,200}?priority=True", text)
        if "ModelClient(" in text and not reason_priority:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L024-priority-model-client",
                    "reason ModelClient must request a priority gateway slot (priority=True)",
                )
            )
    if relpath == "arena/solver/worker.py" and ("_reason_graph_summary" not in text or "len(text) > 400" not in text):
        violations.append(
            _violation(
                relpath,
                1,
                "L025-reason-summary-truncation",
                "reason prompt must use a truncated compact graph summary",
            )
        )
    return violations


def _lint_ctr6_rules(relpath: str, text: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath == "Dockerfile":
        for tool in ("z3", "sympy", "pycryptodome", "scapy", "jq", "sqlite3", "hashcat", "john", "useradd"):
            if tool not in text:
                violations.append(
                    _violation(
                        relpath,
                        1,
                        "L027-image-ctf-toolchain",
                        f"Dockerfile must preinstall {tool} for CTF analysis",
                    )
                )
        if "ARENA_SOLVER_UID=1000" not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L027-image-ctf-toolchain",
                    "Dockerfile must default ARENA_SOLVER_UID=1000",
                )
            )
    if relpath == "arena/platform/arena.py" and (
        "same_origin" not in text or "include_auth=same_origin" not in text or "same_host" not in text
    ):
        violations.append(
            _violation(
                relpath,
                1,
                "L028-platform-token-same-origin",
                "platform token headers must only be sent to same-origin URLs; same-host scheme fallback required",
            )
        )
    if relpath == "arena/runner.py" and ("unverified_completed" not in text or "platform_confirmed" not in text):
        violations.append(
            _violation(
                relpath,
                1,
                "L029-unverified-completion",
                "report must mark graph-completed without platform confirmation as unverified",
            )
        )
    if relpath == "arena/runner.py" and "not challenge.online" in text:
        violations.append(
            _violation(
                relpath,
                1,
                "L030-offline-challenge-start",
                "runner must not start challenges during staging; only proxy may activate offline on submit",
            )
        )
    if relpath == "arena/platform/proxy.py" and (
        "not_started" not in text or 'getattr(meta, "online", True)' not in text
    ):
        violations.append(
            _violation(
                relpath,
                1,
                "L030-offline-challenge-start",
                "proxy must only auto-start offline challenges on not_started; online env stays Dispatcher-only",
            )
        )
    if relpath == "arena/runner.py" and ("_secure_file" not in text or "0o711" not in text):
        violations.append(
            _violation(
                relpath,
                1,
                "L031-run-artifact-permissions",
                "runner must restrict run artifacts to owner-only (0600/0711)",
            )
        )
    if relpath == "arena/dispatcher/loop.py" and "0o600" not in text:
        violations.append(
            _violation(
                relpath,
                1,
                "L031-run-artifact-permissions",
                "dispatcher.json must be written with owner-only permissions",
            )
        )
    if relpath == "arena/dispatcher/loop.py" and (
        "_sticky_envs" not in text or "_safe_hint" in text or "has_worker" not in text
    ):
        violations.append(
            _violation(
                relpath,
                1,
                "L026-sticky-env-protection",
                "dispatcher must protect active environment assignments only when a solver is assigned",
            )
        )

    return violations


def lint_source(relpath: str, text: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    lines = text.splitlines()
    is_core = relpath.startswith("arena/") or relpath.startswith("scripts/")
    is_tests = relpath.startswith("tests/")
    if relpath.startswith("arena/"):
        for index, line in enumerate(lines, start=1):
            if "# lint-allow" in line:
                continue
            for name, pattern in ENV_LITERAL_PATTERNS:
                if pattern.search(line):
                    violations.append(
                        _violation(relpath, index, f"L001-{name}", "environment-specific literal in core")
                    )
            if FLAG_LITERAL_PATTERN.search(line):
                violations.append(_violation(relpath, index, "L002-flag-literal", "flag-like literal in core code"))
    if is_core:
        for index, line in enumerate(lines, start=1):
            if "# lint-allow" in line:
                continue
            if SECRET_LOG_PATTERN.search(line):
                violations.append(_violation(relpath, index, "L003-secret-log", "possible secret printed or logged"))
    if is_tests:
        for index, line in enumerate(lines, start=1):
            if "# lint-allow" in line:
                continue
            for name, pattern in TEST_FORBIDDEN_PATTERNS:
                if pattern.search(line):
                    violations.append(_violation(relpath, index, f"L004-{name}", "forbidden pattern in tests"))
    violations.extend(_lint_regression_rules(relpath, text, lines))
    violations.extend(_lint_ctr5_rules(relpath, text))
    violations.extend(_lint_ctr6_rules(relpath, text))
    if len(lines) > FILE_LINE_LIMIT:
        violations.append(
            _violation(relpath, 1, "L005-file-length", f"file has {len(lines)} lines > {FILE_LINE_LIMIT}")
        )
    if relpath.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            violations.append(_violation(relpath, exc.lineno or 1, "L006-syntax", f"syntax error: {exc.msg}"))
            return violations
        for function in _iter_functions(tree):
            end = function.end_lineno or function.lineno
            length = end - function.lineno + 1
            if length > FUNCTION_LINE_LIMIT:
                violations.append(
                    _violation(
                        relpath,
                        function.lineno,
                        "L007-function-length",
                        f"function {function.name} has {length} lines > {FUNCTION_LINE_LIMIT}",
                    )
                )
            params = _param_count(function)
            if params > PARAMETER_LIMIT:
                violations.append(
                    _violation(
                        relpath,
                        function.lineno,
                        "L008-parameter-count",
                        f"function {function.name} has {params} parameters > {PARAMETER_LIMIT}",
                    )
                )
            depth = _nesting_depth(function)
            if depth > NESTING_LIMIT:
                violations.append(
                    _violation(
                        relpath,
                        function.lineno,
                        "L009-nesting",
                        f"function {function.name} nesting depth {depth} > {NESTING_LIMIT}",
                    )
                )
    return violations


def iter_source_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relpath = str(path.relative_to(root))
        if relpath == "Dockerfile":
            files.append(path)
            continue
        if path.suffix not in (".py", ".md", ".toml", ".yaml", ".yml"):
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if relpath.startswith(("arena/", "scripts/", "tests/")):
            files.append(path)
    return files


def lint_repo(root: Path) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for path in iter_source_files(root):
        relpath = str(path.relative_to(root))
        violations.extend(lint_source(relpath, path.read_text(encoding="utf-8", errors="replace")))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run custom lint rules")
    parser.add_argument("root", nargs="?", default=str(ROOT))
    args = parser.parse_args(argv)
    violations = lint_repo(Path(args.root))
    for item in violations:
        print(f"{item['path']}:{item['line']}: {item['rule']}: {item['message']}")
    if violations:
        print(f"custom lint failed: {len(violations)} violation(s)", file=sys.stderr)
        return 1
    print("custom lint passed")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
