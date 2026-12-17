"""Tests for custom lint rules and CI/support scripts."""

from __future__ import annotations

import ast
import json
import os
import signal
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from arena.config import ConfigError, load_env_config
from scripts import ci_agents, lint_rules, mutation_test, preflight, run_attempt, secret_scan

ROOT = Path(__file__).resolve().parents[1]

PROMPT_PLACEHOLDERS = {
    "bootstrap.md": ("{origin}", "{goal}", "{hints}"),
    "bootstrap_conclude.md": ("{origin}", "{goal}", "{hints}"),
    "explore.md": ("{graph_yaml}", "{intent_id}", "{intent_description}"),
    "explore_conclude.md": ("{graph_yaml}", "{intent_id}", "{intent_description}"),
    "reason.md": ("{graph_yaml}", "{fact_ids}", "{open_intents}", "{max_intents}"),
}


def _valid_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = {
        "ARENA_RUN_MODE": "local-interactive",
        "ARENA_SOLVER_API_BASE": "http://127.0.0.1:9/openapi/v1",
        "ARENA_SOLVER_TOKEN": "test-solver-token",
        "ARENA_MODEL_NAME": "test-model",
        "ARENA_MODEL_BASE_URL": "http://127.0.0.1:9/v1",
        "ARENA_MODEL_API_KEY": "test-model-key",
        "ARENA_ALLOWED_MODELS": "test-model,other-model",
        "ARENA_MAX_ONLINE_ENVS": "3",
        "ARENA_ENV_DURATION_S": "1800",
        "ARENA_ATTEMPT_DURATION_S": "18000",
        "ARENA_RUNS_DIR": str(tmp_path / "runs"),
        "ARENA_SOLVER_UID": "1000",
    }
    env.update(overrides)
    return env


def _install_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in list(os.environ):
        if key.startswith("ARENA_"):
            monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _rules(relpath: str, text: str) -> set[str]:
    return {item["rule"] for item in lint_rules.lint_source(relpath, text)}


def _check(relpath: str, text: str, rule: str, expected: bool) -> None:
    rules = _rules(relpath, text)
    if expected:
        assert rule in rules, f"expected {rule} in {sorted(rules)}"
    else:
        assert rule not in rules, f"unexpected {rule} in {sorted(rules)}"


def test_lint_source_new_regression_rules() -> None:
    l010 = "L010-solver-env-start"
    for relpath in ("arena/platform/proxy.py", "arena/worker/tools.py"):
        _check(relpath, 'path = "/start"\n', l010, True)
        _check(relpath, "def start_env(client):\n    pass\n", l010, True)
        _check(relpath, "client.start_env(code)\n", l010, True)
        _check(relpath, "self.platform.start_env(code)\n", l010, False)
    _check("arena/runner.py", "client.start_env(code)\n", l010, False)

    l012 = "L012-broken-pipe"
    _check("arena/graph/server.py", 'self.wfile.write(b"ok")\n', l012, True)
    _check(
        "arena/graph/server.py",
        'try:\n    self.wfile.write(b"ok")\nexcept BrokenPipeError:\n    pass\n',
        l012,
        False,
    )
    _check("scripts/example.py", 'self.wfile.write(b"ok")\n', l012, False)

    l013 = "L013-dispatcher-traceback"
    loop_path = "arena/dispatcher/scheduler/loop.py"
    _check(loop_path, 'log("dispatcher unexpected error")\n', l013, True)
    _check(loop_path, 'log("dispatcher unexpected error")\nLOG.exception("boom")\n', l013, False)
    _check(loop_path, 'log("normal")\n', l013, False)

    l017 = "L017-dict-iteration-snapshot"
    env_path = "arena/dispatcher/envcontrol.py"
    _check(env_path, "for code, rec in self._states.items():\n    pass\n", l017, True)
    _check(env_path, "for rec in self._states.values():\n    pass\n", l017, True)
    _check(
        env_path,
        "for code, rec in list(self._states.items()):\n    pass\nfor rec in list(self._states.values()):\n    pass\n",
        l017,
        False,
    )
    _check("arena/runner.py", "for rec in self._states.values():\n    pass\n", l017, False)
    _check(loop_path, "for task in self.futures.values():\n    pass\n", l017, True)
    _check(loop_path, "for task in self.reason_checkpoints.items():\n    pass\n", l017, True)
    _check(
        loop_path,
        "for task in list(self.futures.values()):\n    pass\n"
        "for task in list(self.reason_checkpoints.items()):\n    pass\n",
        l017,
        False,
    )


def test_lint_source_worker_isolation_and_secret_rules() -> None:
    l014 = "L014-worker-home-isolation"
    runner_path = "arena/runner.py"
    _check(runner_path, 'BASE_ENV_KEYS = ("PATH", "HOME")\n', l014, True)
    _check(runner_path, 'BASE_ENV_KEYS = ("TMPDIR",)\n', l014, True)
    _check(runner_path, 'BASE_ENV_KEYS: tuple[str, ...] = ("HOME",)\n', l014, True)
    _check(runner_path, 'BASE_ENV_KEYS = ("PATH", "LANG")\n', l014, False)

    workspace_path = "arena/dispatcher/runtime/workspace.py"
    _check(workspace_path, 'merged["HOME"] = str(ws)\nmerged["TMPDIR"] = str(tmp)\n', l014, False)
    _check(workspace_path, 'env["HOME"] = "/w"\nenv["TMPDIR"] = "/t"\n', l014, False)
    _check(workspace_path, 'merged["HOME"] = str(ws)\n', l014, True)
    _check(workspace_path, 'env["TMPDIR"] = "/t"\n', l014, True)

    l018 = "L018-runner-secret-scrub"
    _check(runner_path, 'token = os.environ["ARENA_SOLVER_TOKEN"]\n', l018, True)
    _check(
        runner_path,
        'token = os.environ["ARENA_SOLVER_TOKEN"]\ndef _scrub_runtime_secrets():\n    pass\n',
        l018,
        False,
    )
    _check(runner_path, "PATH_ONLY = True\n", l018, False)
    config_path = "arena/config.py"
    _check(config_path, "solver_uid = 1000\n", l018, True)
    _check(config_path, 'solver_uid = _required_int(env, "ARENA_SOLVER_UID")\n', l018, False)
    _check(workspace_path, "uid = self.solver_uid + offset\n", l018, False)
    _check(workspace_path, "uid = self.solver_uid\n", l018, True)


def test_lint_source_platform_confirmation_and_origin_rules() -> None:
    l015 = "L015-complete-platform-check"
    for relpath in ("arena/dispatcher/tasks/bootstrap.py", "arena/dispatcher/tasks/reason.py"):
        _check(relpath, "platform_confirmed = True\nconfirm_complete = check\n", l015, False)
        _check(relpath, "platform_confirmed = True\n", l015, True)
        _check(relpath, "confirm_complete = check\n", l015, True)

    l028 = "L028-platform-token-same-origin"
    arena_path = "arena/platform/arena.py"
    arena_text = "same_origin = 1\ninclude_auth=same_origin\nsame_host = 1\n"
    _check(arena_path, arena_text, l028, False)
    _check(arena_path, arena_text.replace("same_host", "other_host"), l028, True)
    _check(arena_path, arena_text.replace("include_auth=same_origin", "include_auth=False"), l028, True)
    _check(arena_path, "same_origin = 1\n", l028, True)

    l029 = "L029-unverified-completion"
    runner_path = "arena/runner.py"
    _check(runner_path, 'status = "unverified_completed"\n"platform_confirmed": True\n', l029, False)
    _check(runner_path, 'status = "unverified_completed"\n', l029, True)
    _check(runner_path, '"platform_confirmed": True\n', l029, True)

    l030 = "L030-offline-challenge-start"
    _check(runner_path, "if not challenge.online:\n    start()\n", l030, True)
    _check(runner_path, "if challenge.online:\n    start()\n", l030, False)
    _check(runner_path, 'platform_client.start_env("c1")\n', l030, True)
    proxy_path = "arena/platform/proxy.py"
    proxy_text = 'status = "not_started"\nonline = getattr(meta, "online", True)\n'
    _check(proxy_path, proxy_text, l030, False)
    _check(proxy_path, 'online = getattr(meta, "online", True)\n', l030, True)
    _check(proxy_path, 'status = "not_started"\n', l030, True)

    l031 = "L031-run-artifact-permissions"
    runner_text = "_secure_file(path)\npath.chmod(0o711)\n"
    _check(runner_path, runner_text, l031, False)
    _check(runner_path, "_secure_file(path)\n", l031, True)
    _check(runner_path, "path.chmod(0o711)\n", l031, True)


def test_lint_source_prompt_contract_rules() -> None:
    rule = "L025-prompt-contract-placeholders"
    prefix = "arena/dispatcher/prompts/default/"
    for name, placeholders in PROMPT_PLACEHOLDERS.items():
        relpath = prefix + name
        contract = lint_rules.PROMPT_CONTRACT_TOKENS.get(name, ())
        text = "\n".join(placeholders + contract) + "\n"
        _check(relpath, text, rule, False)
        for placeholder in placeholders:
            _check(relpath, text.replace(placeholder, ""), rule, True)
        for token in contract:
            _check(relpath, text.replace(token, ""), rule, True)
        actual = (ROOT / relpath).read_text(encoding="utf-8")
        _check(relpath, actual, rule, False)
    _check(prefix + "other.md", "# empty\n", rule, False)
    common_path = "arena/dispatcher/tasks/common.py"
    common_good = "def write_graph_snapshot_reference():\n    write_text_file(x)\n    return graph_yaml\n"
    _check(common_path, common_good, rule, False)
    _check(common_path, "def write_graph_snapshot_reference():\n    write_text_file(x)\n", rule, True)
    _check(common_path, "def write_graph_snapshot_reference():\n    return graph_yaml\n", rule, True)
    _check("arena/dispatcher/tasks/reason.py", "x = write_graph_snapshot_reference(...)\n", rule, False)
    _check("arena/dispatcher/tasks/reason.py", "x = 1\n", rule, True)
    _check("arena/dispatcher/tasks/explore.py", "x = write_graph_snapshot_reference(...)\n", rule, False)
    _check("arena/dispatcher/tasks/explore.py", "x = 1\n", rule, True)


def test_lint_source_model_env_rules() -> None:
    config_path = "arena/config.py"
    l016_tokens = (
        "ARENA_MODEL_MAX_CONCURRENCY",
        "ARENA_MAX_WORKERS",
        "ARENA_MAX_RUNNING_PROJECTS",
        "ARENA_MAX_PROJECT_WORKERS",
        "ARENA_WORKER_MAX_RUNNING",
    )
    text = "\n".join(f"{token} = 1" for token in (*l016_tokens, "ARENA_MODEL_INITIAL_CONCURRENCY")) + "\n"
    _check(config_path, text, "L016-model-concurrency-env", False)
    _check(config_path, text, "L019-model-initial-concurrency-env", False)
    for token in l016_tokens:
        _check(config_path, text.replace(token, "REMOVED"), "L016-model-concurrency-env", True)
    _check(
        config_path,
        text.replace("ARENA_MODEL_INITIAL_CONCURRENCY", "REMOVED"),
        "L019-model-initial-concurrency-env",
        True,
    )


def test_lint_source_gateway_priority_rule() -> None:
    rule = "L024-priority-slot-reserved"
    gateway_path = "arena/gateway.py"
    text = "priority = True\nlimit = self.effective - 1\n"
    _check(gateway_path, text, rule, False)
    _check(gateway_path, "limit = self.effective - 1\n", rule, True)
    _check(gateway_path, "priority = True\n", rule, True)


def test_lint_source_worker_no_graph_rule() -> None:
    rule = "L020-worker-no-graph-api"
    worker_path = "arena/worker/agent.py"
    _check(worker_path, "from arena.graph.client import GraphClient\n", rule, True)
    _check(worker_path, "graph = 'arena.graph'\n", rule, True)
    _check(worker_path, "client = GraphClient()\n", rule, True)
    _check(worker_path, "x = 1\n", rule, False)
    _check("arena/dispatcher/scheduler/loop.py", "client = GraphClient()\n", rule, False)


def test_lint_source_contract_rule() -> None:
    rule = "L021-contract-validation"
    path = "arena/dispatcher/contracts.py"
    _check(path, "def validate_reason_payload():\n    pass\nmax_intents = 3\n", rule, False)
    _check(path, "def validate_reason_payload():\n    pass\n", rule, True)
    _check(path, "max_intents = 3\n", rule, True)
    reason_path = "arena/dispatcher/tasks/reason.py"
    reason_good = "try:\n    pass\nfinally:\n    best_effort_release_reason(client, p, w)\n"
    _check(reason_path, reason_good, rule, False)
    _check(reason_path, "try:\n    pass\nfinally:\n    pass\n", rule, True)
    _check(reason_path, "best_effort_release_reason(client, p, w)\n", rule, True)
    cli_path = "arena/dispatcher/workers/adapters/agent_cli.py"
    cli_good = 'argv = ["--session-id", s, "--resume"]\ndef build_conclude():\n    pass\n'
    _check(cli_path, cli_good, rule, False)
    _check(cli_path, 'argv = ["--session-id", s]\ndef build_conclude():\n    pass\n', rule, True)
    _check(cli_path, 'argv = ["--resume"]\ndef build_conclude():\n    pass\n', rule, True)


def test_lint_source_target_info_rule() -> None:
    rule = "L022-target-info-tool"
    proxy_path = "arena/platform/proxy.py"
    proxy_text = 'def target_info(self):\n    return path == "/target"\n'
    _check(proxy_path, proxy_text, rule, False)
    _check(proxy_path, "def target_info(self):\n    return {}\n", rule, True)
    _check(proxy_path, 'return path == "/target"\n', rule, True)
    tools_path = "arena/worker/tools.py"
    tools_text = "TOOLS = ('target_info',)\ndef _tool_target_info():\n    pass\n"
    _check(tools_path, tools_text, rule, False)
    _check(tools_path, "def _tool_target_info():\n    pass\n", rule, False)
    _check(tools_path, "TOOLS = ('target_info',)\n", rule, True)
    _check(tools_path, "TOOLS = ()\n", rule, True)
    prompt_path = "arena/worker/prompts.py"
    prompt_text = 'call target_info; "Environment restarts may change the address"\n'
    _check(prompt_path, prompt_text, rule, False)
    _check(prompt_path, "call target_info\n", rule, True)
    _check(prompt_path, '"Environment restarts may change the address"\n', rule, True)


def test_lint_source_limiter_debounce_rule() -> None:
    rule = "L023-adaptive-limiter-debounce"
    gateway_path = "arena/gateway.py"
    text = "_decrease_window_s = 10.0\nlast = now - self._last_decrease\n"
    _check(gateway_path, text, rule, False)
    _check(gateway_path, "last = now - self._last_decrease\n", rule, True)
    _check(gateway_path, "_decrease_window_s = 10.0\n", rule, True)


def test_lint_dockerfile_toolchain_rule() -> None:
    rule = "L027-image-ctf-toolchain"
    tools = lint_rules.DOCKERFILE_TOOLS
    text = "RUN apt-get install " + " ".join(tools) + "\nENV ARENA_SOLVER_UID=1000\n"
    _check("Dockerfile", text, rule, False)
    for tool in tools:
        _check("Dockerfile", text.replace(tool, "missing"), rule, True)
    _check("Dockerfile", text.replace("ARENA_SOLVER_UID=1000", "ARENA_SOLVER_UID=2000"), rule, True)
    actual = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    _check("Dockerfile", actual, rule, False)


def test_lint_no_llm_dispatcher_rule() -> None:
    rule = "L011-no-llm-dispatcher"
    paths = (
        "arena/dispatcher/scheduler/loop.py",
        "arena/dispatcher/tasks/common.py",
        "arena/dispatcher/tasks/bootstrap.py",
        "arena/dispatcher/tasks/explore.py",
        "arena/dispatcher/tasks/reason.py",
    )
    for relpath in paths:
        _check(relpath, "def run():\n    return 1\n", rule, False)
        _check(relpath, "client = ModelClient()\n", rule, True)
        _check(relpath, "value = model_client\n", rule, True)
    _check("arena/worker/agent.py", "client = ModelClient()\n", rule, False)
    _check("arena/config.py", "ARENA_MEMORY_RESERVE_MB = 1\n", rule, True)
    _check("arena/config.py", "ARENA_PER_SOLVER_MB = 1\n", rule, True)
    _check("arena/config.py", "ARENA_DISPATCH_MODEL_TIMEOUT_S = 1\n", rule, True)
    _check("arena/config.py", "ARENA_HEARTBEAT_INTERVAL_S = 1\n", rule, True)
    _check("arena/config.py", "ARENA_IDLE_BACKOFF_S = 1\n", rule, True)
    _check("arena/dispatcher/scheduler/loop.py", "def _memory_allows(): pass\n", rule, True)
    _check("arena/config.py", "ARENA_MAX_WORKERS = 1\n", rule, False)


def test_lint_env_slot_stability_rule() -> None:
    rule = "L026-env-slot-stability"
    loop_path = "arena/dispatcher/scheduler/loop.py"
    text = "_env_holders = {}\n_env_ready_codes = set()\ncontroller.reconcile([], holders=_env_holders)\n"
    _check(loop_path, text, rule, False)
    _check(loop_path, "controller.reconcile([], holders=_env_holders)\n", rule, True)
    _check(loop_path, "_env_holders = {}\n_env_ready_codes = set()\n", rule, True)
    _check(loop_path, "sync([], holders=_env_holders)\n_env_ready_codes = set()\n", rule, True)
    _check("arena/runner.py", text, rule, False)
    env_path = "arena/dispatcher/envcontrol.py"
    env_good = "_safe_hint(code, 'hint')\nif self.env_duration_s > 0:\n    pass\n"
    _check(env_path, env_good, rule, False)
    _check(env_path, "if self.env_duration_s > 0:\n    pass\n", rule, True)
    _check(env_path, "_safe_hint(code, 'hint')\n", rule, True)
    _check(env_path, "x = 1\n", rule, True)


def test_secret_scan_patterns_and_placeholders() -> None:
    key = "sk-" + "A" * 24
    findings = secret_scan.scan_text("x.txt", f"key = {key}\n")
    assert [(item["path"], item["kind"]) for item in findings] == [("x.txt", "model_api_key")]
    placeholder = "sk-" + "test" + "A" * 20
    assert secret_scan.scan_text("x.txt", f"key = {placeholder}\n") == []
    assert secret_scan.scan_text("x.txt", f"key = {key}  # secret-scan-allow\n") == []
    assert secret_scan.is_placeholder("sk-dummy" + "A" * 20)
    assert secret_scan.is_placeholder("abc...")
    assert secret_scan.is_placeholder("abc…")
    assert not secret_scan.is_placeholder(key)
    lines = (
        "github_pat_" + "B" * 24 + "\n"
        "arena_" + "C" * 24 + "\n"
        "st_" + "D" * 24 + "\n" + "-----BEGIN RSA " + "PRIVATE KEY-----" + "\n"
    )
    kinds = [item["kind"] for item in secret_scan.scan_text("multi.txt", lines)]
    assert kinds == ["github_pat", "arena_token", "solver_token", "private_key"]


def test_secret_scan_repo_filters_and_main(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "ok.txt").write_text("nothing sensitive here\n", encoding="utf-8")
    assert secret_scan.scan_repo(clean) == []

    root = tmp_path / "repo"
    root.mkdir()
    key = "sk-" + "A" * 24
    (root / "leak.txt").write_text(f"token = {key}\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text(f"token = {key}\n", encoding="utf-8")
    (root / "image.png").write_text(f"token = {key}\n", encoding="utf-8")
    (root / "binary.dat").write_bytes(b"\x00" + key.encode("ascii"))
    findings = secret_scan.scan_repo(root)
    assert len(findings) == 1
    assert findings[0]["path"] == "leak.txt"
    assert findings[0]["kind"] == "model_api_key"

    assert secret_scan.main([str(clean)]) == 0
    assert "secret scan passed" in capsys.readouterr().out
    assert secret_scan.main([str(root)]) == 1
    captured = capsys.readouterr()
    assert "leak.txt:1: model_api_key" in captured.out
    assert "secret scan failed" in captured.err


def test_ci_agents_parse_verdict_and_evaluate() -> None:
    assert ci_agents.parse_verdict('prefix {"pass": true, "violations": []} suffix') == {
        "pass": True,
        "violations": [],
    }
    invalid = ci_agents.parse_verdict("not json")
    assert invalid["pass"] is False
    assert invalid["violations"][0]["rule"] == "invalid_output"
    assert ci_agents.parse_verdict('{"pass": "yes"}')["pass"] is False
    assert ci_agents.parse_verdict('{"pass": true,}')["pass"] is False

    payload = {
        "pass": True,
        "violations": [
            "ignored",
            {
                "file": "a.py",
                "line": "bad",
                "rule": "r",
                "evidence": "e" * 500,
                "severity": "LOW",
                "suggestion": "s" * 500,
            },
        ],
    }
    low = ci_agents.parse_verdict(json.dumps(payload))
    assert low["pass"] is True
    assert len(low["violations"]) == 1
    assert low["violations"][0]["line"] == 0
    assert len(low["violations"][0]["evidence"]) == 400
    assert len(low["violations"][0]["suggestion"]) == 400
    high = ci_agents.parse_verdict(json.dumps({"pass": True, "violations": [{"severity": "high"}]}))
    assert high["pass"] is False
    defaulted = ci_agents.parse_verdict(json.dumps({"pass": True, "violations": [{"file": "b.py"}]}))
    assert defaulted["pass"] is False
    assert defaulted["violations"][0]["severity"] == "high"

    assert ci_agents.evaluate([]) is True
    assert ci_agents.evaluate([{"pass": True, "violations": []}]) is True
    assert ci_agents.evaluate([{"pass": True, "violations": [{"severity": "low"}]}]) is True
    assert ci_agents.evaluate([{"pass": True, "violations": [{"severity": "medium"}]}]) is False
    assert ci_agents.evaluate([{"pass": True, "violations": [{"severity": ""}]}]) is False
    assert ci_agents.evaluate([{"pass": False, "violations": []}]) is False


def test_ci_agents_snapshot_and_messages(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "business.md").write_text("BUSINESS RULES\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_demo.py").write_text("def test_demo():\n    assert True\n", encoding="utf-8")
    (root / "tests" / "note.md").write_text("not in tests scope\n", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "notes.md").write_text("script notes\n", encoding="utf-8")
    (root / "arena").mkdir()
    (root / "arena" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (root / "README.md").write_text("root readme\n", encoding="utf-8")

    snapshot = ci_agents.build_snapshot(root, "tests")
    assert "===== FILE: tests/test_demo.py =====" in snapshot
    assert "BUSINESS RULES" not in snapshot
    assert "note.md" not in snapshot
    assert "...(truncated)" in ci_agents.build_snapshot(root, "tests", max_file_chars=10)

    small = tmp_path / "small"
    (small / "tests").mkdir(parents=True)
    (small / "tests" / "a.py").write_text("a\n", encoding="utf-8")
    (small / "tests" / "b.py").write_text("b\n", encoding="utf-8")
    capped = ci_agents.build_snapshot(small, "tests", max_total_chars=45)
    assert "tests/a.py" in capped
    assert "(snapshot truncated due to size limit)" in capped
    assert "tests/b.py" not in capped

    assert ci_agents._read_doc(root, "docs/business.md") == "BUSINESS RULES\n"
    assert ci_agents._read_doc(root, "docs/missing.md") == "(missing document: docs/missing.md)"
    all_paths = {path.relative_to(root).as_posix() for path in ci_agents._collect(root, "all")}
    assert {"README.md", "docs/business.md", "tests/test_demo.py", "arena/mod.py", "scripts/notes.md"} <= all_paths
    ledger_paths = {path.relative_to(root).as_posix() for path in ci_agents._collect(root, "ledger")}
    assert "scripts/notes.md" in ledger_paths
    assert "docs/business.md" not in ledger_paths

    messages = ci_agents.build_messages(ci_agents.AGENTS[0], root)
    assert [item["role"] for item in messages] == ["system", "user"]
    assert "只输出一个 JSON" in messages[0]["content"]
    assert "业务测试审查" in messages[1]["content"]
    assert "BUSINESS RULES" in messages[1]["content"]
    assert "test_demo" in messages[1]["content"]


def test_ci_agents_run_agents_and_main_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    calls: list[dict[str, object]] = []

    def fake_chat(messages: list[dict[str, str]], **kwargs: object) -> str:
        calls.append({"messages": messages, **kwargs})
        return '{"pass": true, "violations": []}'

    results = ci_agents.run_agents(
        root,
        base_url="http://127.0.0.1:9/v1",
        api_key="test-key",
        model="test-model",
        agent_names=["agent1-business-tests"],
        chat=fake_chat,
        timeout_s=5.0,
    )
    assert len(results) == 1
    assert results[0]["agent"] == "agent1-business-tests"
    assert results[0]["pass"] is True
    assert calls[0]["base_url"] == "http://127.0.0.1:9/v1"
    assert calls[0]["timeout_s"] == 5.0

    def failing_chat(messages: list[dict[str, str]], **kwargs: object) -> str:
        raise ci_agents.AgentError("backend down")

    failed = ci_agents.run_agents(
        root,
        base_url="http://127.0.0.1:9/v1",
        api_key="test-key",
        model="test-model",
        agent_names=["agent2-rules-invariants"],
        chat=failing_chat,
    )
    assert failed[0]["pass"] is False
    assert failed[0]["violations"][0]["rule"] == "agent_error"

    for name in ("ARENA_MODEL_API_KEY", "ARENA_MODEL_API_KEY_FILE", "ARENA_MODEL_BASE_URL", "ARENA_MODEL_NAME"):
        monkeypatch.delenv(name, raising=False)
    assert ci_agents.main(["--root", str(root)]) == 2
    assert "missing model configuration" in capsys.readouterr().err
    monkeypatch.setenv("ARENA_MODEL_API_KEY", "test-key")
    monkeypatch.setenv("ARENA_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("ARENA_MODEL_NAME", "test-model")
    monkeypatch.setattr(
        ci_agents,
        "run_agents",
        lambda *args, **kwargs: [{"agent": "a", "title": "t", "pass": True, "violations": []}],
    )
    assert ci_agents.main(["--root", str(root)]) == 0
    assert "[PASS] a (t)" in capsys.readouterr().out


def test_mutation_test_collect_and_generate() -> None:
    source = "def f(a, b):\n    return a < b and not a is None\n"
    tree = ast.parse(source)
    collector = mutation_test._Collector()
    collector.visit(tree)
    kinds = [kind for kind, _node in collector.nodes]
    assert kinds.count("compare") == 2
    assert kinds.count("boolop") == 1
    assert kinds.count("not") == 1

    mutants = mutation_test.generate_mutants("mod.py", source, limit=2)
    assert [mutant.index for mutant in mutants] == [0, 1]
    assert all(ast.parse(mutant.source) for mutant in mutants)
    assert any("Lt -> GtE" in mutant.description for mutant in mutants)
    assert mutation_test.generate_mutants("mod.py", "x = 1\n") == []

    bool_tree = ast.parse("x = True\n")
    bool_collector = mutation_test._Collector()
    bool_collector.visit(bool_tree)
    kind, node = bool_collector.nodes[0]
    mutated_tree = mutation_test._Mutator(id(node), kind).visit(bool_tree)
    ast.fix_missing_locations(mutated_tree)
    assert ast.unparse(mutated_tree) == "x = False"


def test_mutation_test_describe_and_targets() -> None:
    tree = ast.parse("a < b and not c\nTrue\n")
    collector = mutation_test._Collector()
    collector.visit(tree)
    descriptions = [mutation_test._describe(kind, node) for kind, node in collector.nodes]
    assert descriptions[0] == "boolop -> Or"
    assert "compare Lt -> GtE" in descriptions
    assert "remove not" in descriptions
    assert "constant True -> mutated" in descriptions
    assert mutation_test._describe("other", tree) == "other"

    targets = mutation_test.TARGETS
    assert targets
    assert "arena/config.py" in targets
    assert "arena/runner.py" in targets
    for module, test_specs in targets.items():
        assert (mutation_test.ROOT / module).is_file(), module
        assert test_specs
        for spec in test_specs:
            test_file = spec.split("::", 1)[0]
            assert (mutation_test.ROOT / test_file).is_file(), spec
    for retired in ("arena/dispatcher/llm.py", "arena/dispatcher/state.py", "arena/dispatcher/loop.py"):
        assert retired not in targets


def test_mutation_test_run_and_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "proj"
    (root / "arena").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "arena" / "__init__.py").write_text("", encoding="utf-8")
    (root / "arena" / "mod.py").write_text("def positive(x):\n    return x > 0\n", encoding="utf-8")
    (root / "tests" / "test_mod.py").write_text(
        "from arena.mod import positive\n\ndef test_positive():\n    assert positive(1)\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(mutation_test, "TARGETS", {"arena/mod.py": ["tests/test_mod.py"]})
    result = mutation_test.run_mutation_testing(root, threshold=0.0, limit_per_module=1, log=lambda _m: None)
    assert result["total"] == 1
    assert result["killed"] == 1
    assert result["passed"] is True
    assert result["modules"]["arena/mod.py"] == {"killed": 1, "survived": 0, "total": 1}

    captured: dict[str, object] = {}

    def fake_run(_root: Path, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"score": 1.0, "killed": 1, "total": 1, "threshold": kwargs["threshold"], "passed": True}

    monkeypatch.setattr(mutation_test, "run_mutation_testing", fake_run)
    code = mutation_test.main(
        ["--threshold", "0.5", "--limit-per-module", "1", "--timeout", "5", "--module", "arena/config.py"]
    )
    assert code == 0
    assert captured["module_filter"] == ["arena/config.py"]
    assert captured["threshold"] == 0.5
    assert "mutation score: 100.0%" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc_info:
        mutation_test.main(["--help"])
    assert exc_info.value.code == 0
    capsys.readouterr()


def test_preflight_valid_and_invalid_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _valid_env(tmp_path)
    ok, messages, config = preflight.run_preflight(env, check_resources=False)
    assert ok is True
    assert config is not None
    assert any("config ok" in message for message in messages)

    missing = dict(env)
    missing.pop("ARENA_SOLVER_API_BASE")
    failed, failed_messages, failed_config = preflight.run_preflight(missing, check_resources=False)
    assert failed is False
    assert failed_config is None
    assert any("config error" in message for message in failed_messages)

    snapshot = SimpleNamespace(available_mb=1024.0, total_mb=2048.0, cpu_count=2, source="fake")
    monkeypatch.setattr(preflight, "make_probe", lambda _mode: SimpleNamespace(snapshot=lambda: snapshot))
    ok_resources, resource_messages, _config = preflight.run_preflight(env, check_resources=True)
    assert ok_resources is True
    assert any("resources: available_mb=1024" in message for message in resource_messages)

    monkeypatch.setattr(preflight, "make_probe", lambda _mode: (_ for _ in ()).throw(RuntimeError("probe down")))
    ok_broken, broken_messages, _config = preflight.run_preflight(env, check_resources=True)
    assert ok_broken is True
    assert any("resource probe failed: probe down" in message for message in broken_messages)


def test_preflight_check_config_and_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = load_env_config(_valid_env(tmp_path))
    assert preflight.check_config(config) == []
    bad = replace(config, run_mode="weird")
    problems = preflight.check_config(bad)
    assert problems and "unsupported run mode" in problems[0]

    seen: list[bool] = []

    def fake_preflight(*, check_resources: bool) -> tuple[bool, list[str], None]:
        seen.append(check_resources)
        return True, ["preflight ok"], None

    monkeypatch.setattr(preflight, "run_preflight", fake_preflight)
    assert preflight.main(["--no-resources"]) == 0
    assert seen == [False]
    assert "preflight ok" in capsys.readouterr().out

    monkeypatch.setattr(preflight, "run_preflight", lambda *, check_resources: (False, ["bad config"], None))
    assert preflight.main([]) == 2
    assert "bad config" in capsys.readouterr().out


def test_run_attempt_argument_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_env(monkeypatch, _valid_env(tmp_path))
    captured: dict[str, object] = {}

    def fake_runner(config: object, *, minutes: float | None, run_id: str | None, stop_event: object) -> dict:
        captured.update({"config": config, "minutes": minutes, "run_id": run_id, "stop_event": stop_event})
        return {"status": "completed"}

    handlers: dict[int, object] = {}
    oom_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(run_attempt, "run_attempt", fake_runner)
    monkeypatch.setattr(run_attempt, "set_oom_score_adj", lambda pid, value: oom_calls.append((pid, value)))
    monkeypatch.setattr(run_attempt.signal, "signal", lambda sig, handler: handlers.setdefault(sig, handler))
    custom_runs = tmp_path / "custom-runs"
    code = run_attempt.main(["--minutes", "1.25", "--run-id", "run-7", "--runs-dir", str(custom_runs)])
    assert code == 0
    assert captured["minutes"] == 1.25
    assert captured["run_id"] == "run-7"
    config = captured["config"]
    assert config.runs_dir == str(custom_runs)
    assert oom_calls and oom_calls[0][1] == -500
    assert set(handlers) == {signal.SIGTERM, signal.SIGINT}
    assert isinstance(captured["stop_event"], object)
    handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert captured["stop_event"].is_set()

    monkeypatch.setattr(run_attempt, "run_attempt", lambda config, **kwargs: {"status": "failed"})
    assert run_attempt.main([]) == 1


def test_run_attempt_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_env(monkeypatch, _valid_env(tmp_path))
    monkeypatch.setattr(run_attempt.signal, "signal", lambda sig, handler: None)
    monkeypatch.setattr(run_attempt, "set_oom_score_adj", lambda pid, value: None)

    def boom(config: object, **kwargs: object) -> dict:
        raise RuntimeError("runner exploded")

    monkeypatch.setattr(run_attempt, "run_attempt", boom)
    assert run_attempt.main([]) == 1
    captured = capsys.readouterr()
    assert "starting competition agent:" in captured.out
    assert "run failed: runner exploded" in captured.err

    def bad_config() -> object:
        raise ConfigError("missing config")

    monkeypatch.setattr(run_attempt, "load_env_config", bad_config)
    assert run_attempt.main([]) == 2
    assert "config error: missing config" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc_info:
        run_attempt.main(["--help"])
    assert exc_info.value.code == 0
    capsys.readouterr()
