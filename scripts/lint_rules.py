#!/usr/bin/env python3
"""Custom lint rules: environment literals, secret logging, size limits, architecture regressions."""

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

START_CALL_PATTERN = re.compile(r"['\"]/start['\"]|def start_env\(|client\.start_env\(")
ENVCONTROL_DIRECT_ITER = re.compile(r"for\s+[^:\n]+?\s+in\s+self\._states\.(?:values|items)\(\)")
LOOP_SHARED_ITER_PATTERN = re.compile(
    r"for\s+[^:\n]+?\s+in\s+self\.(?:futures|reason_checkpoints)\.(?:values|items)\(\)"
)
LEGACY_MEMORY_GATE_PATTERN = re.compile(
    r"_memory_allows|memory_view|ARENA_MEMORY_RESERVE_MB|ARENA_PER_SOLVER_MB|ARENA_DISPATCH_MODEL_TIMEOUT_S"
    r"|ARENA_HEARTBEAT_INTERVAL_S|ARENA_IDLE_BACKOFF_S|memory_reserve_mb|per_solver_mb"
)
BASE_ENV_KEYS = re.compile(r"BASE_ENV_KEYS(?:\s*:[^=\n]+)?\s*=\s*\(([^)]*)\)", re.S)

LLM_FORBIDDEN_FILES = frozenset(
    {
        "arena/dispatcher/scheduler/loop.py",
        "arena/dispatcher/tasks/common.py",
        "arena/dispatcher/tasks/bootstrap.py",
        "arena/dispatcher/tasks/explore.py",
        "arena/dispatcher/tasks/reason.py",
    }
)
PROMPT_PLACEHOLDERS = {
    "bootstrap.md": ("{origin}", "{goal}", "{hints}"),
    "bootstrap_conclude.md": ("{origin}", "{goal}", "{hints}"),
    "explore.md": ("{graph_yaml}", "{intent_id}", "{intent_description}"),
    "explore_conclude.md": ("{graph_yaml}", "{intent_id}", "{intent_description}"),
    "reason.md": ("{graph_yaml}", "{fact_ids}", "{open_intents}", "{max_intents}"),
    "solve.md": ("{origin}", "{goal}", "{hints}", "{graph_yaml}"),
}
PROMPT_CONTRACT_TOKENS = {
    "bootstrap.md": ('"accepted"', '"data"', '"fact"', '"complete"', "conclude-phase", "overrides"),
    "bootstrap_conclude.md": ('"accepted"', '"data"', '"fact"', "conclude phase", "overrides"),
    "explore.md": ('"accepted"', '"data"', '"description"', "conclude-phase", "overrides"),
    "explore_conclude.md": ('"accepted"', '"data"', '"description"', "conclude phase", "overrides"),
    "reason.md": ('"accepted"', '"data"', '"complete"', '"intents"'),
    "solve.md": ('"accepted"', '"data"', '"fact"', '"complete"'),
}
DOCKERFILE_TOOLS = (
    "z3",
    "sympy",
    "pycryptodome",
    "scapy",
    "numpy",
    "scipy",
    "bs4",
    "lxml",
    "cython",
    "jq",
    "sqlite3",
    "hashcat",
    "john",
    "fcrackzip",
    "php-cli",
    "mysql",
    "clang",
    "useradd",
)


def _violation(path: str, line: int, rule: str, message: str) -> dict[str, Any]:
    return {"path": path, "line": line, "rule": rule, "message": message}


def _append_missing(
    violations: list[dict[str, Any]],
    relpath: str,
    line: int,
    rule: str,
    text: str,
    tokens: tuple[str, ...] | list[str],
    message: str,
) -> None:
    missing = [token for token in tokens if token not in text]
    if missing:
        violations.append(_violation(relpath, line, rule, f"{message}: missing {', '.join(missing)}"))


def _first_line(lines: list[str], needles: tuple[str, ...]) -> int:
    for index, line in enumerate(lines, start=1):
        if any(needle in line for needle in needles):
            return index
    return 1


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


def _lint_global_rules(relpath: str, text: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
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
    return violations


def _lint_solver_env_start(relpath: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath not in ("arena/platform/proxy.py", "arena/worker/tools.py"):
        return violations
    for index, line in enumerate(lines, start=1):
        if "# lint-allow" in line:
            continue
        if START_CALL_PATTERN.search(line):
            violations.append(
                _violation(
                    relpath,
                    index,
                    "L010-solver-env-start",
                    "solver-facing proxy/tools must not expose or call env start",
                )
            )
    return violations


def _lint_no_llm_dispatcher(relpath: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath not in LLM_FORBIDDEN_FILES:
        return violations
    needles = ("ModelClient", "model_client")
    for index, line in enumerate(lines, start=1):
        if "# lint-allow" in line:
            continue
        if any(needle in line for needle in needles):
            violations.append(
                _violation(
                    relpath,
                    index,
                    "L011-no-llm-dispatcher",
                    "deterministic dispatcher/task orchestration must not reference model clients",
                )
            )
            break
    return violations


def _lint_broken_pipe(relpath: str, text: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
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
    return violations


def _lint_dispatcher_traceback(relpath: str, text: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if (
        relpath == "arena/dispatcher/scheduler/loop.py"
        and "dispatcher unexpected error" in text
        and "LOG.exception" not in text
    ):
        line = _first_line(lines, ("dispatcher unexpected error",))
        violations.append(
            _violation(
                relpath,
                line,
                "L013-dispatcher-traceback",
                "dispatcher unexpected errors must be logged with LOG.exception",
            )
        )
    return violations


def _lint_worker_home_isolation(relpath: str, text: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath == "arena/runner.py":
        env_keys = BASE_ENV_KEYS.search(text)
        if env_keys and re.search(r"\b(HOME|TMPDIR)\b", env_keys.group(1)):
            line = text[: env_keys.start()].count("\n") + 1
            violations.append(
                _violation(
                    relpath,
                    line,
                    "L014-worker-home-isolation",
                    "runner BASE_ENV_KEYS must not pass shared HOME/TMPDIR",
                )
            )
    if relpath == "arena/dispatcher/runtime/workspace.py":
        has_home = 'merged["HOME"]' in text or 'env["HOME"]' in text
        has_tmpdir = 'merged["TMPDIR"]' in text or 'env["TMPDIR"]' in text
        if not (has_home and has_tmpdir):
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L014-worker-home-isolation",
                    "workspace must set isolated HOME and TMPDIR for worker processes",
                )
            )
    return violations


def _lint_dispatch_and_env_rules(relpath: str, text: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath in ("arena/dispatcher/tasks/bootstrap.py", "arena/dispatcher/tasks/reason.py"):
        _append_missing(
            violations,
            relpath,
            1,
            "L015-complete-platform-check",
            text,
            ("platform_confirmed", "confirm_complete"),
            "completion flow must require platform confirmation",
        )
    if relpath == "arena/config.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L016-model-concurrency-env",
            text,
            (
                "ARENA_MODEL_MAX_CONCURRENCY",
                "ARENA_MAX_WORKERS",
                "ARENA_MAX_RUNNING_PROJECTS",
                "ARENA_MAX_PROJECT_WORKERS",
                "ARENA_WORKER_MAX_RUNNING",
            ),
            "model/task concurrency limits must be injectable via env",
        )
    if relpath == "arena/config.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L019-model-initial-concurrency-env",
            text,
            ("ARENA_MODEL_INITIAL_CONCURRENCY",),
            "adaptive concurrency initial value must be injectable via env",
        )
    if relpath == "arena/dispatcher/envcontrol.py":
        direct_iter = ENVCONTROL_DIRECT_ITER.search(text)
        if direct_iter:
            line = text[: direct_iter.start()].count("\n") + 1
            violations.append(
                _violation(
                    relpath,
                    line,
                    "L017-dict-iteration-snapshot",
                    "iterate over a list() snapshot of shared env state",
                )
            )
    if relpath == "arena/dispatcher/scheduler/loop.py":
        direct_iter = LOOP_SHARED_ITER_PATTERN.search(text)
        if direct_iter:
            line = text[: direct_iter.start()].count("\n") + 1
            violations.append(
                _violation(
                    relpath,
                    line,
                    "L017-dict-iteration-snapshot",
                    "iterate over a list() snapshot of scheduler shared state",
                )
            )
    if relpath.startswith("arena/"):
        legacy = LEGACY_MEMORY_GATE_PATTERN.search(text)
        if legacy:
            line = text[: legacy.start()].count("\n") + 1
            violations.append(
                _violation(
                    relpath,
                    line,
                    "L011-no-llm-dispatcher",
                    "legacy allocator/memory-gate symbols must not reappear after Cairn refactor",
                )
            )
    if relpath == "arena/runner.py" and "ARENA_SOLVER_TOKEN" in text:
        _append_missing(
            violations,
            relpath,
            1,
            "L018-runner-secret-scrub",
            text,
            ("_scrub_runtime_secrets",),
            "runner must scrub runtime secrets from its environment before starting workers",
        )
    if relpath == "arena/config.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L018-runner-secret-scrub",
            text,
            ('_required_int(env, "ARENA_SOLVER_UID")',),
            "ARENA_SOLVER_UID must be a required injected configuration value",
        )
    if relpath == "arena/dispatcher/runtime/workspace.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L018-runner-secret-scrub",
            text,
            ("self.solver_uid + offset",),
            "workspace must assign per-worker uid offsets",
        )
    if relpath == "arena/dispatcher/scheduler/loop.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L026-env-slot-stability",
            text,
            ("_env_holders", "_env_ready_codes", "reconcile("),
            "dispatcher must keep env slot holders/readiness stable across reconcile",
        )
    if relpath == "arena/dispatcher/envcontrol.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L026-env-slot-stability",
            text,
            ("_safe_hint", "env_duration_s > 0"),
            "env control must write generic hints and only expire when a positive duration is configured",
        )
    return violations


def _lint_worker_and_component_rules(relpath: str, text: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath.startswith("arena/worker/"):
        for needle in ("arena.graph", "GraphClient"):
            if needle in text:
                violations.append(
                    _violation(
                        relpath,
                        _first_line(lines, (needle,)),
                        "L020-worker-no-graph-api",
                        "workers must not access the graph protocol directly",
                    )
                )
    if relpath == "arena/dispatcher/contracts.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L021-contract-validation",
            text,
            ("validate_reason_payload", "max_intents"),
            "contracts must validate reason payload intent counts",
        )
    if relpath == "arena/platform/proxy.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L022-target-info-tool",
            text,
            ('path == "/target"', "def target_info"),
            "platform proxy must expose /target and target_info",
        )
    if relpath == "arena/worker/tools.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L022-target-info-tool",
            text,
            ("target_info", "_tool_target_info"),
            "worker tools must expose target_info",
        )
    if relpath == "arena/worker/prompts.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L022-target-info-tool",
            text,
            ("target_info", "Environment restarts"),
            "system prompt must require target_info and re-query after environment restarts",
        )
    if relpath == "arena/dispatcher/tasks/reason.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L021-contract-validation",
            text,
            ("finally:", "best_effort_release_reason"),
            "reason worker must release its lease in finally",
        )
        _append_missing(
            violations,
            relpath,
            1,
            "L025-prompt-contract-placeholders",
            text,
            ("write_graph_snapshot_reference",),
            "reason prompt must render the graph snapshot via the shared helper",
        )
    if relpath == "arena/dispatcher/tasks/explore.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L025-prompt-contract-placeholders",
            text,
            ("write_graph_snapshot_reference",),
            "explore prompt must render the graph snapshot via the shared helper",
        )
    if relpath == "arena/dispatcher/tasks/common.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L025-prompt-contract-placeholders",
            text,
            ("write_graph_snapshot_reference", "write_text_file", "return graph_yaml"),
            "graph snapshot helper must archive to workspace and return inline YAML for prompts",
        )
    if relpath == "arena/dispatcher/workers/adapters/agent_cli.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L021-contract-validation",
            text,
            ("--session-id", "--resume", "build_conclude"),
            "agent_cli conclude must reuse the same session id with --resume",
        )
    if relpath == "arena/gateway.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L023-adaptive-limiter-debounce",
            text,
            ("_decrease_window_s", "now - self._last_decrease"),
            "adaptive concurrency must debounce 429 decreases within a time window",
        )
        _append_missing(
            violations,
            relpath,
            1,
            "L024-priority-slot-reserved",
            text,
            ("priority", "self.effective - 1"),
            "gateway must reserve a priority slot within effective concurrency",
        )
    return violations


def _lint_prompt_contracts(relpath: str, text: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    prefix = "arena/dispatcher/prompts/default/"
    if not relpath.startswith(prefix):
        return violations
    name = relpath[len(prefix) :]
    required = PROMPT_PLACEHOLDERS.get(name)
    if required is None:
        return violations
    for placeholder in required:
        if placeholder not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L025-prompt-contract-placeholders",
                    f"prompt must include context placeholder {placeholder}",
                )
            )
    for token in PROMPT_CONTRACT_TOKENS.get(name, ()):
        if token not in text:
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L025-prompt-contract-placeholders",
                    f"prompt must include output contract token {token}",
                )
            )
    return violations


def _lint_dockerfile(relpath: str, text: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath != "Dockerfile":
        return violations
    for tool in DOCKERFILE_TOOLS:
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
    return violations


def _lint_platform_and_runner_rules(relpath: str, text: str) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if relpath == "arena/platform/arena.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L028-platform-token-same-origin",
            text,
            ("same_origin", "include_auth=same_origin", "same_host"),
            "platform token headers must only be sent to same-origin URLs",
        )
    if relpath == "arena/runner.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L029-unverified-completion",
            text,
            ("unverified_completed", "platform_confirmed"),
            "report must mark graph-completed without platform confirmation as unverified",
        )
        if "not challenge.online" in text or re.search(r"\bstart_env\b", text):
            violations.append(
                _violation(
                    relpath,
                    1,
                    "L030-offline-challenge-start",
                    "runner must not start challenges during staging; only proxy may activate offline on submit",
                )
            )
        _append_missing(
            violations,
            relpath,
            1,
            "L031-run-artifact-permissions",
            text,
            ("_secure_file", "0o711"),
            "runner must restrict run artifacts to owner-only permissions",
        )
    if relpath == "arena/platform/proxy.py":
        _append_missing(
            violations,
            relpath,
            1,
            "L030-offline-challenge-start",
            text,
            ("not_started", 'getattr(meta, "online", True)'),
            "proxy must auto-start offline challenges only on not_started",
        )
    return violations


def _lint_regression_rules(relpath: str, text: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    violations.extend(_lint_solver_env_start(relpath, lines))
    violations.extend(_lint_no_llm_dispatcher(relpath, lines))
    violations.extend(_lint_broken_pipe(relpath, text, lines))
    violations.extend(_lint_dispatcher_traceback(relpath, text, lines))
    violations.extend(_lint_worker_home_isolation(relpath, text))
    violations.extend(_lint_dispatch_and_env_rules(relpath, text))
    violations.extend(_lint_worker_and_component_rules(relpath, text, lines))
    violations.extend(_lint_prompt_contracts(relpath, text))
    violations.extend(_lint_dockerfile(relpath, text))
    violations.extend(_lint_platform_and_runner_rules(relpath, text))
    return violations


def _lint_file_and_function_limits(relpath: str, text: str, lines: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if len(lines) > FILE_LINE_LIMIT:
        violations.append(
            _violation(relpath, 1, "L005-file-length", f"file has {len(lines)} lines > {FILE_LINE_LIMIT}")
        )
    if not relpath.endswith(".py"):
        return violations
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


def lint_source(relpath: str, text: str) -> list[dict[str, Any]]:
    lines = text.splitlines()
    violations = _lint_global_rules(relpath, text, lines)
    violations.extend(_lint_regression_rules(relpath, text, lines))
    violations.extend(_lint_file_and_function_limits(relpath, text, lines))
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
