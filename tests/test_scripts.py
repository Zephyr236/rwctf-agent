import json
from dataclasses import replace
from pathlib import Path

from arena.config import EnvConfig, ModelConfig, load_env_config
from scripts import ci_agents, lint_rules, mutation_test, preflight, secret_scan


def valid_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = {
        "ARENA_RUN_MODE": "local-interactive",
        "ARENA_SOLVER_API_BASE": "http://127.0.0.1:9/openapi/v1",
        "ARENA_SOLVER_TOKEN": "test-solver-token",
        "ARENA_MODEL_NAME": "test-model",
        "ARENA_MODEL_BASE_URL": "http://127.0.0.1:9/v1",
        "ARENA_MODEL_API_KEY": "test-model-key",
        "ARENA_ALLOWED_MODELS": "test-model",
        "ARENA_MAX_ONLINE_ENVS": "2",
        "ARENA_ENV_DURATION_S": "60",
        "ARENA_ATTEMPT_DURATION_S": "120",
        "ARENA_RUNS_DIR": str(tmp_path / "runs"),
        "ARENA_SOLVER_UID": "1000",
    }
    env.update(overrides)
    return env


# ---------------------------------------------------------------- preflight


def test_preflight_ok_and_invalid(tmp_path: Path) -> None:
    ok, messages, config = preflight.run_preflight(valid_env(tmp_path), check_resources=True)
    assert ok is True and config is not None
    assert any("config ok" in message for message in messages)
    assert any("resources" in message or "resource probe failed" in message for message in messages)
    ok2, messages2, config2 = preflight.run_preflight(
        valid_env(tmp_path, ARENA_MODEL_NAME="other"), check_resources=False
    )
    assert ok2 is False and config2 is None
    assert any("config error" in message for message in messages2)
    ok3, messages3, _ = preflight.run_preflight({}, check_resources=False)
    assert ok3 is False and messages3


def test_preflight_check_config_and_cli(monkeypatch, tmp_path: Path) -> None:
    config = load_env_config(valid_env(tmp_path))
    assert preflight.check_config(config) == []
    broken = replace(config, model=ModelConfig(name="bad", base_url="u", api_key="k", allowed_models=("other",)))
    problems = preflight.check_config(broken)
    assert problems and "allowed models" in problems[0]
    for key, value in valid_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    assert preflight.main(["--no-resources"]) == 0
    monkeypatch.setenv("ARENA_MODEL_NAME", "nope")
    assert preflight.main(["--no-resources"]) == 2


# ---------------------------------------------------------------- secret scan


def test_secret_scan_patterns_and_placeholders() -> None:
    text = "\n".join(
        [
            "model = sk-amr-abcdefghijklmnopqrstuvwxyz123456",  # secret-scan-allow
            "pat = github_pat_" + "A" * 30,
            "arena = arena_" + "B" * 30,
            "solver = st_" + "C" * 30,
            "-----BEGIN RSA PRIVATE KEY-----",  # secret-scan-allow
            "placeholder = sk-test-123456789012345678901234",
            "short = st_...",
            "fake arena token: arena_test_" + "D" * 20,
        ]
    )
    findings = secret_scan.scan_text("sample.txt", text)
    kinds = [item["kind"] for item in findings]
    assert kinds.count("model_api_key") == 1
    assert "github_pat" in kinds and "arena_token" in kinds and "solver_token" in kinds and "private_key" in kinds
    assert not any(item["line"] in (6, 7) for item in findings)
    assert secret_scan.is_placeholder("sk-test-12345678901234567890")
    assert not secret_scan.is_placeholder("sk-amr-abcdefghijklmnopqrstuvwxyz")  # secret-scan-allow


def test_secret_scan_repo_and_cli(tmp_path: Path, capsys) -> None:
    (tmp_path / "clean.md").write_text("nothing here", encoding="utf-8")
    (tmp_path / "binary.bin").write_bytes(b"\x00sk-amr-abcdefghijklmnopqrstuvwxyz")  # secret-scan-allow
    assert secret_scan.scan_repo(tmp_path) == []
    assert secret_scan.main([str(tmp_path)]) == 0
    (tmp_path / "bad.txt").write_text(
        "key=sk-amr-abcdefghijklmnopqrstuvwxyz123456\n",  # secret-scan-allow
        encoding="utf-8",
    )
    findings = secret_scan.scan_repo(tmp_path)
    assert len(findings) == 1 and findings[0]["path"] == "bad.txt"
    assert secret_scan.main([str(tmp_path)]) == 1
    assert "secret scan passed" in capsys.readouterr().out


# ---------------------------------------------------------------- lint rules


def test_lint_source_rules() -> None:
    bad_core = "\n".join(
        [
            'URL = "https://example.com"',  # lint-allow
            'MODEL = "deepseek"',
            'TOOL = "browser-use"',
            'PATH = "/root/key"',
            'FLAG = "flag{sample}"',
            "print(config.api_key)",
        ]
    )
    violations = lint_rules.lint_source("arena/mod.py", bad_core)
    rules = {item["rule"] for item in violations}
    assert "L001-url_literal" in rules
    assert "L001-provider_literal" in rules
    assert "L001-platform_literal" in rules
    assert "L001-root_path_literal" in rules
    assert "L002-flag-literal" in rules
    assert "L003-secret-log" in rules
    bad_tests = "pytest.mark.skip\nurl = 'https://evil.example'\n"  # lint-allow
    test_rules = {item["rule"] for item in lint_rules.lint_source("tests/test_x.py", bad_tests)}
    assert "L004-test_skip" in test_rules and "L004-test_network" in test_rules
    assert lint_rules.lint_source("arena/ok.py", 'x = "hello"\n') == []
    assert lint_rules.lint_source("tests/test_local.py", "url = 'http://127.0.0.1:8080'\n") == []


def test_lint_source_size_and_structure_rules() -> None:
    long_file = "\n".join(f"x{i} = {i}" for i in range(801))
    rules = {item["rule"] for item in lint_rules.lint_source("arena/big.py", long_file)}
    assert "L005-file-length" in rules
    long_function = "def big():\n" + "    x = 1\n" * 160
    rules = {item["rule"] for item in lint_rules.lint_source("arena/fn.py", long_function)}
    assert "L007-function-length" in rules
    many_params = "def f(" + ", ".join(f"p{i}" for i in range(16)) + "):\n    return 1\n"
    rules = {item["rule"] for item in lint_rules.lint_source("arena/fn.py", many_params)}
    assert "L008-parameter-count" in rules
    nested_lines = ["def f(x):"]
    indent = "    "
    for _ in range(8):
        nested_lines.append(f"{indent}if x:")
        indent += "    "
    nested_lines.append(f"{indent}return 1")
    nested = "\n".join(nested_lines) + "\n"
    rules = {item["rule"] for item in lint_rules.lint_source("arena/fn.py", nested)}
    assert "L009-nesting" in rules
    syntax = lint_rules.lint_source("arena/bad.py", "def broken(:\n")
    assert syntax[0]["rule"] == "L006-syntax"


def test_lint_repo_and_cli(tmp_path: Path) -> None:
    (tmp_path / "arena").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "arena" / "good.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_good.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    assert lint_rules.lint_repo(tmp_path) == []
    assert lint_rules.main([str(tmp_path)]) == 0
    (tmp_path / "arena" / "bad.py").write_text('URL = "https://x"\n', encoding="utf-8")  # lint-allow
    assert lint_rules.lint_repo(tmp_path)
    assert lint_rules.main([str(tmp_path)]) == 1


# ---------------------------------------------------------------- mutation testing


def test_generate_mutants() -> None:
    source = "def f(a, b):\n    return a == b and not a\n"
    mutants = mutation_test.generate_mutants("arena/mod.py", source, limit=3)
    assert len(mutants) == 3
    assert all(mutant.source != source for mutant in mutants)
    descriptions = [mutant.description for mutant in mutants]
    assert any("compare" in d for d in descriptions)
    all_mutants = mutation_test.generate_mutants("arena/mod.py", source)
    assert len(all_mutants) >= 3
    assert any("boolop" in m.description for m in all_mutants)
    assert any("remove not" in m.description for m in all_mutants)


def test_run_mutation_testing_detects_survivors(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "arena").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\npythonpath = ['.']\n", encoding="utf-8")
    module = tmp_path / "arena" / "mod.py"
    module.write_text("def is_even(n):\n    return n % 2 == 0\n", encoding="utf-8")
    (tmp_path / "tests" / "test_mod.py").write_text(
        "from arena.mod import is_even\n\ndef test_even():\n    assert is_even(4)\n    assert not is_even(3)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mutation_test, "TARGETS", {"arena/mod.py": ["tests/test_mod.py"]})
    result = mutation_test.run_mutation_testing(tmp_path, threshold=0.8, limit_per_module=5, log=lambda _m: None)
    assert result["passed"] is True and result["score"] == 1.0 and result["killed"] >= 1
    (tmp_path / "arena" / "mod.py").write_text(
        "def unused(n):\n    return n == 1\n\ndef is_even(n):\n    return n % 2 == 0\n", encoding="utf-8"
    )
    survived_lines: list[str] = []
    result2 = mutation_test.run_mutation_testing(tmp_path, threshold=0.6, limit_per_module=2, log=survived_lines.append)
    assert result2["passed"] is False and result2["survived"] >= 1
    assert any("SURVIVED" in line for line in survived_lines)


# ---------------------------------------------------------------- ci agents


def test_build_messages_and_snapshots(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "arena").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "docs" / "business.md").write_text("BUSINESS DOC CONTENT", encoding="utf-8")
    (tmp_path / "docs" / "rules-invariants.md").write_text("INVARIANTS DOC", encoding="utf-8")
    (tmp_path / "docs" / "environments.md").write_text("ENV DOC", encoding="utf-8")
    (tmp_path / "docs" / "anti-cheat.md").write_text("ANTICHEAT DOC", encoding="utf-8")
    (tmp_path / "docs" / "comment-policy.md").write_text("COMMENT DOC", encoding="utf-8")
    (tmp_path / "docs" / "mistake-ledger.md").write_text("LEDGER DOC", encoding="utf-8")
    (tmp_path / "arena" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "scripts" / "lint_rules.py").write_text("y = 2\n", encoding="utf-8")
    (tmp_path / "tests" / "test_a.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("readme", encoding="utf-8")
    tests_snapshot = ci_agents.build_snapshot(tmp_path, "tests")
    assert "tests/test_a.py" in tests_snapshot and "arena/a.py" not in tests_snapshot
    all_snapshot = ci_agents.build_snapshot(tmp_path, "all")
    assert "docs/business.md" in all_snapshot and "README.md" in all_snapshot
    comments_snapshot = ci_agents.build_snapshot(tmp_path, "comments")
    assert "arena/a.py" in comments_snapshot and "scripts/lint_rules.py" in comments_snapshot
    ledger_snapshot = ci_agents.build_snapshot(tmp_path, "ledger")
    assert "scripts/lint_rules.py" in ledger_snapshot
    small = ci_agents.build_snapshot(tmp_path, "all", max_file_chars=5, max_total_chars=80)
    assert "snapshot truncated" in small
    messages = ci_agents.build_messages(ci_agents.AGENTS[0], tmp_path)
    assert len(messages) == 2 and "BUSINESS DOC CONTENT" in messages[1]["content"]
    assert "tests/test_a.py" in messages[1]["content"]
    assert messages[0]["role"] == "system"


def test_parse_verdict_and_evaluate() -> None:
    ok = ci_agents.parse_verdict('{"pass": true, "violations": []}')
    assert ok == {"pass": True, "violations": []}
    bad = ci_agents.parse_verdict(
        'prefix {"pass": true, "violations": [{"file": "a.py", "line": 3, "rule": "R", "evidence": "e",'
        ' "severity": "HIGH", "suggestion": "s"}]} suffix'
    )
    assert bad["pass"] is False
    assert bad["violations"][0]["severity"] == "high"
    assert ci_agents.parse_verdict("no json here")["violations"][0]["rule"] == "invalid_output"
    assert ci_agents.parse_verdict('{"pass": "yes"}')["violations"][0]["rule"] == "invalid_output"
    assert ci_agents.parse_verdict('{"pass": true, "violations": "none"}') == {"pass": True, "violations": []}
    assert ci_agents.parse_verdict('{"pass": true, "violations": [1, {"file": "x"}, {"line": "bad"}]}')["violations"]
    assert (
        ci_agents.parse_verdict('{"pass": true, "violations": [1, {"file": "x"}, {"line": "bad"}]}')["violations"][0][
            "line"
        ]
        == 0
    )
    results = [
        {"pass": True, "violations": []},
        {"pass": True, "violations": [{"severity": "low"}]},
    ]
    assert ci_agents.evaluate(results) is True
    low = ci_agents.parse_verdict(
        '{"pass": true, "violations": [{"file": "x", "line": 1, "rule": "r", "evidence": "e", "severity": "low"}]}'
    )
    assert low["pass"] is True and low["violations"]
    assert ci_agents.evaluate([{"pass": False, "violations": []}]) is False
    assert ci_agents.evaluate([{"pass": True, "violations": [{"severity": "high"}]}]) is False


def test_run_agents_and_main(tmp_path: Path, monkeypatch, capsys) -> None:
    (tmp_path / "docs").mkdir()
    for name in ("business", "rules-invariants", "environments", "anti-cheat", "comment-policy", "mistake-ledger"):
        (tmp_path / "docs" / f"{name}.md").write_text(f"DOC {name}", encoding="utf-8")

    def fake_chat(messages, *, base_url, api_key, model, timeout_s=180.0):
        if "注释审查" in messages[1]["content"]:
            return json.dumps(
                {
                    "pass": False,
                    "violations": [
                        {
                            "file": "arena/a.py",
                            "line": 1,
                            "rule": "C-3",
                            "evidence": "comment",
                            "severity": "high",
                            "suggestion": "remove",
                        }
                    ],
                }
            )
        return json.dumps({"pass": True, "violations": []})

    results = ci_agents.run_agents(tmp_path, base_url="http://127.0.0.1:9", api_key="k", model="m", chat=fake_chat)
    assert len(results) == 5
    assert any(result["agent"] == "agent4-comments" and not result["pass"] for result in results)
    assert ci_agents.evaluate(results) is False
    single = ci_agents.run_agents(
        tmp_path,
        base_url="http://127.0.0.1:9",
        api_key="k",
        model="m",
        agent_names=["agent1-business-tests"],
        chat=fake_chat,
    )
    assert len(single) == 1 and single[0]["pass"] is True

    def failing_chat(*_args, **_kwargs):
        raise ci_agents.AgentError("boom")

    failed = ci_agents.run_agents(
        tmp_path,
        base_url="http://127.0.0.1:9",
        api_key="k",
        model="m",
        agent_names=["agent1-business-tests"],
        chat=failing_chat,
    )
    assert failed[0]["pass"] is False and failed[0]["violations"][0]["rule"] == "agent_error"

    monkeypatch.delenv("ARENA_MODEL_API_KEY", raising=False)
    monkeypatch.delenv("ARENA_MODEL_API_KEY_FILE", raising=False)
    assert ci_agents.main(["--root", str(tmp_path), "--base-url", "x", "--model", "m"]) == 2
    monkeypatch.setenv("ARENA_MODEL_API_KEY", "k")
    monkeypatch.setattr(
        ci_agents,
        "run_agents",
        lambda *_a, **_k: [{"agent": "a", "title": "t", "pass": True, "violations": []}],
    )
    assert ci_agents.main(["--root", str(tmp_path), "--base-url", "x", "--model", "m"]) == 0
    monkeypatch.setattr(
        ci_agents,
        "run_agents",
        lambda *_a, **_k: [
            {
                "agent": "a",
                "title": "t",
                "pass": False,
                "violations": [{"file": "f", "line": 1, "rule": "r", "evidence": "e", "severity": "high"}],
            }
        ],
    )
    assert ci_agents.main(["--root", str(tmp_path), "--base-url", "x", "--model", "m"]) == 1
    key_file = tmp_path / "key.txt"
    key_file.write_text("file-key\n", encoding="utf-8")
    monkeypatch.delenv("ARENA_MODEL_API_KEY", raising=False)
    monkeypatch.setenv("ARENA_MODEL_API_KEY_FILE", str(key_file))
    assert ci_agents.main(["--root", str(tmp_path), "--base-url", "x", "--model", "m"]) == 1
    monkeypatch.setenv("ARENA_MODEL_API_KEY_FILE", str(tmp_path / "missing"))
    assert ci_agents.main(["--root", str(tmp_path), "--base-url", "x", "--model", "m"]) == 2
    capsys.readouterr()


def test_call_model_with_fake_http(monkeypatch) -> None:
    calls: list[int] = []

    class Response:
        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise ci_agents.urllib.error.URLError("temporary")
        return Response(json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode())

    monkeypatch.setattr(ci_agents.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(ci_agents.time, "sleep", lambda _s: None)
    assert (
        ci_agents.call_model(
            [{"role": "user", "content": "x"}], base_url="http://127.0.0.1:9/v1", api_key="k", model="m"
        )
        == "hello"
    )


def test_model_config_no_secret_leak_in_public_view(tmp_path: Path) -> None:
    config: EnvConfig = load_env_config(valid_env(tmp_path))
    text = json.dumps(config.public_view())
    assert "test-model-key" not in text and "test-solver-token" not in text


def test_lint_source_new_regression_rules() -> None:
    bad_proxy = 'path == "/start"\nclient.start_env("c1")\n'
    rules = {item["rule"] for item in lint_rules.lint_source("arena/platform/proxy.py", bad_proxy)}
    assert "L010-solver-env-start" in rules
    assert (
        lint_rules.lint_source(
            "arena/platform/proxy.py",
            'path == "/status"\npath == "/target"\ndef target_info(): pass\n'
            '"not_started"\ngetattr(meta, "online", True)\n',
        )
        == []
    )
    bad_gate = "required = reserve + per_solver * (len(self.active) + 1)\n"
    assert "L011-memory-gate-double-count" in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/allocator.py", bad_gate)
    }
    good_gate = (
        'env["HOME"] = str(workdir)\nenv["TMPDIR"] = str(tmp)\nuid = self.config.solver_uid + offset\n'
        "_isolate_workdir(...)\nrequired = reserve + self._per_solver_mb()\n"
    )
    assert lint_rules.lint_source("arena/dispatcher/allocator.py", good_gate) == []
    bad_server = "class H:\n    def send(self):\n        self.wfile.write(b'x')\n"
    assert "L012-broken-pipe" in {item["rule"] for item in lint_rules.lint_source("arena/graph/server.py", bad_server)}
    good_server = "try:\n    self.wfile.write(b'x')\nexcept BrokenPipeError:\n    pass\n"
    assert lint_rules.lint_source("arena/graph/server.py", good_server) == []
    bad_loop = 'log("dispatcher unexpected error: boom")\n'
    assert "L013-dispatcher-traceback" in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/loop.py", bad_loop)
    }
    good_loop = (
        'log("dispatcher unexpected error: boom")\nevent("x", {"traceback": tb})\n'
        "def _sticky_envs(self): pass\nhas_worker = 1\n"
        "solved_provider = None\nplatform_solved = set()\npath.chmod(0o600)\n"
    )
    assert lint_rules.lint_source("arena/dispatcher/loop.py", good_loop) == []


def test_lint_source_solver_home_isolation_rule() -> None:
    bad_runner = 'BASE_ENV_KEYS = ("PATH", "HOME", "TMPDIR")\n'
    assert "L014-solver-home-isolation" in {
        item["rule"] for item in lint_rules.lint_source("arena/runner.py", bad_runner)
    }
    good_runner = (
        'BASE_ENV_KEYS = ("PATH", "LANG")\nstatus = "unverified_completed"\nx = {"platform_confirmed": True}\n'
        "_secure_file(p)\np.chmod(0o711)\n"
    )
    assert lint_rules.lint_source("arena/runner.py", good_runner) == []
    bad_alloc = "env = dict(self._env)\n"
    assert "L014-solver-home-isolation" in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/allocator.py", bad_alloc)
    }
    good_alloc = (
        'env["HOME"] = str(workdir)\nenv["TMPDIR"] = str(tmp)\nuid = self.config.solver_uid + offset\n'
        "_isolate_workdir(...)\n"
    )
    assert lint_rules.lint_source("arena/dispatcher/allocator.py", good_alloc) == []


def test_lint_source_more_regression_rules() -> None:
    bad_tools = "def _tool_complete_project(self):\n    pass\n"
    assert "L015-complete-platform-check" in {
        item["rule"] for item in lint_rules.lint_source("arena/solver/tools.py", bad_tools)
    }
    good_tools = (
        "self._require_platform_completed()\nself._require_platform_completed()\n"
        'return ("read_graph",) + FINAL_TOOLS["reason"]\n'
        'MID_TASK_TOOLS = ("declare_intent", "declare_intents")\n'
        "def _tool_target_info(self): pass\n"
    )
    assert lint_rules.lint_source("arena/solver/tools.py", good_tools) == []
    assert "L016-model-concurrency-env" in {
        item["rule"] for item in lint_rules.lint_source("arena/config.py", "max_concurrency = 8\n")
    }
    good_cfg = (
        'x = "ARENA_MODEL_MAX_CONCURRENCY"\ny = "ARENA_MODEL_INITIAL_CONCURRENCY"\n'
        '_required_int(env, "ARENA_SOLVER_UID")\n'
    )
    assert lint_rules.lint_source("arena/config.py", good_cfg) == []
    bad_iter = "for handle in self.active.values():\n    pass\n"
    assert "L017-dict-iteration-snapshot" in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/allocator.py", bad_iter)
    }
    good_iter = (
        'env["HOME"] = str(workdir)\nenv["TMPDIR"] = str(tmp)\nuid = self.config.solver_uid + offset\n'
        "_isolate_workdir(...)\nfor handle in list(self.active.values()):\n    pass\n"
    )
    assert lint_rules.lint_source("arena/dispatcher/allocator.py", good_iter) == []


def test_lint_source_secret_scrub_and_initial_concurrency_rules() -> None:
    bad_runner = 'token = "ARENA_SOLVER_TOKEN"\n'
    assert "L018-runner-secret-scrub" in {
        item["rule"] for item in lint_rules.lint_source("arena/runner.py", bad_runner)
    }
    good_runner = (
        'BASE_ENV_KEYS = ("PATH",)\ndef _scrub_runtime_secrets():\n    pass\nARENA_SOLVER_TOKEN = 1\n'
        'status = "unverified_completed"\nx = {"platform_confirmed": True}\n_secure_file(p)\np.chmod(0o711)\n'
    )
    rules = {item["rule"] for item in lint_rules.lint_source("arena/runner.py", good_runner)}
    assert "L018-runner-secret-scrub" not in rules
    bad_alloc = 'env["HOME"] = "x"\nenv["TMPDIR"] = "y"\n'
    assert "L018-runner-secret-scrub" in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/allocator.py", bad_alloc)
    }
    good_alloc = (
        'env["HOME"] = "x"\nenv["TMPDIR"] = "y"\nuid = self.config.solver_uid + offset\n_isolate_workdir(...)\n'
    )
    assert "L018-runner-secret-scrub" not in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/allocator.py", good_alloc)
    }
    assert "L018-runner-secret-scrub" in {
        item["rule"] for item in lint_rules.lint_source("arena/config.py", "solver_uid = 1\n")
    }
    good_cfg2 = '_required_int(env, "ARENA_SOLVER_UID")\n'
    assert "L018-runner-secret-scrub" not in {
        item["rule"] for item in lint_rules.lint_source("arena/config.py", good_cfg2)
    }
    bad_cfg = 'x = "ARENA_MODEL_MAX_CONCURRENCY"\n'
    rules = {item["rule"] for item in lint_rules.lint_source("arena/config.py", bad_cfg)}
    assert "L019-model-initial-concurrency-env" in rules
    good_cfg = (
        'x = "ARENA_MODEL_MAX_CONCURRENCY"\ny = "ARENA_MODEL_INITIAL_CONCURRENCY"\n'
        '_required_int(env, "ARENA_SOLVER_UID")\n'
    )
    assert lint_rules.lint_source("arena/config.py", good_cfg) == []


def test_lint_source_ctr5_new_rules() -> None:
    tools_good = (
        'return ("read_graph",) + FINAL_TOOLS["reason"]\n'
        'MID_TASK_TOOLS = ("declare_intent", "declare_intents")\n'
        "target_info = 1\ndef _tool_target_info(self): pass\n"
        "self._require_platform_completed()\nself._require_platform_completed()\n"
    )
    assert lint_rules.lint_source("arena/solver/tools.py", tools_good) == []
    bad_tools = "def allowed_tools(self):\n    return COMMON_TOOLS\n"
    rules = {item["rule"] for item in lint_rules.lint_source("arena/solver/tools.py", bad_tools)}
    assert {"L020-reason-tool-restriction", "L021-mid-task-declare", "L022-target-info-tool"} <= rules
    proxy_good = 'path == "/target"\ndef target_info(self, c): pass\n"not_started"\ngetattr(meta, "online", True)\n'
    assert lint_rules.lint_source("arena/platform/proxy.py", proxy_good) == []
    assert "L022-target-info-tool" in {
        item["rule"] for item in lint_rules.lint_source("arena/platform/proxy.py", "x = 1\n")
    }
    gate_good = "_decrease_window_s = 5.0\nif now - self._last_decrease >= x: pass\n"
    assert "L023-adaptive-limiter-debounce" not in {
        item["rule"] for item in lint_rules.lint_source("arena/gateway.py", gate_good)
    }
    assert "L023-adaptive-limiter-debounce" in {
        item["rule"] for item in lint_rules.lint_source("arena/gateway.py", "self.effective //= 2\n")
    }
    assert "L024-priority-model-client" in {
        item["rule"] for item in lint_rules.lint_source("arena/runner.py", "ModelClient(x)\n")
    }
    good_worker = (
        "reason_model_client = ModelClient(\n    x, priority=True\n)\n"
        "_reason_graph_summary = 1\nif len(text) > 400: pass\n"
    )
    rules = {item["rule"] for item in lint_rules.lint_source("arena/solver/worker.py", good_worker)}
    assert "L024-priority-model-client" not in rules and "L025-reason-summary-truncation" not in rules
    bad_worker = "reason_model_client = ModelClient(x)\n_reason_graph_summary = 1\nif len(text) > 400: pass\n"
    assert "L024-priority-model-client" in {
        item["rule"] for item in lint_rules.lint_source("arena/solver/worker.py", bad_worker)
    }
    assert "L025-reason-summary-truncation" in {
        item["rule"]
        for item in lint_rules.lint_source(
            "arena/solver/worker.py", "reason_model_client = ModelClient(x, priority=True)\n"
        )
    }
    assert "L026-sticky-env-protection" in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/loop.py", "def tick(self): pass\n")
    }
    assert "L026-sticky-env-protection" not in {
        item["rule"]
        for item in lint_rules.lint_source("arena/dispatcher/loop.py", "def _sticky_envs(self): pass\nhas_worker = 1\n")
    }


def test_lint_dockerfile_toolchain_rule(tmp_path: Path) -> None:
    from pathlib import Path as _P

    good = _P(tmp_path / "Dockerfile")
    good.write_text(
        "z3 sympy pycryptodome scapy jq sqlite3 hashcat john useradd ARENA_SOLVER_UID=1000\n", encoding="utf-8"
    )
    assert lint_rules.lint_repo(tmp_path) == []
    good.write_text("FROM scratch\n", encoding="utf-8")
    rules = {item["rule"] for item in lint_rules.lint_repo(tmp_path)}
    assert "L027-image-ctf-toolchain" in rules


def test_lint_platform_token_and_unverified_completion_rules() -> None:
    bad_arena = "headers = self._headers(True)\n"
    assert "L028-platform-token-same-origin" in {
        item["rule"] for item in lint_rules.lint_source("arena/platform/arena.py", bad_arena)
    }
    good_arena = "same_origin = True\nsame_host = False\nheaders = self._headers(True, include_auth=same_origin)\n"
    assert "L028-platform-token-same-origin" not in {
        item["rule"] for item in lint_rules.lint_source("arena/platform/arena.py", good_arena)
    }
    bad_runner = "status = graph_status\n"
    assert "L029-unverified-completion" in {
        item["rule"] for item in lint_rules.lint_source("arena/runner.py", bad_runner)
    }
    good_runner = 'status = "unverified_completed"\nx = {"platform_confirmed": True}\n_secure_file(p)\np.chmod(0o711)\n'
    assert "L029-unverified-completion" not in {
        item["rule"] for item in lint_rules.lint_source("arena/runner.py", good_runner)
    }


def test_lint_offline_challenge_start_rules() -> None:
    runner_bad = "if not challenge.online:\n    platform_client.start_env(code)\n"
    assert "L030-offline-challenge-start" in {
        item["rule"] for item in lint_rules.lint_source("arena/runner.py", runner_bad)
    }
    proxy_bad = "def submit(self): pass\n"
    assert "L030-offline-challenge-start" in {
        item["rule"] for item in lint_rules.lint_source("arena/platform/proxy.py", proxy_bad)
    }
    proxy_good = 'path == "/target"\ndef target_info(self, c): pass\n"not_started"\ngetattr(meta, "online", True)\n'
    assert "L030-offline-challenge-start" not in {
        item["rule"] for item in lint_rules.lint_source("arena/platform/proxy.py", proxy_good)
    }


def test_lint_run_artifact_permission_rule() -> None:
    bad_runner = "runlog = _make_runlog(path)\n"
    rules = {item["rule"] for item in lint_rules.lint_source("arena/runner.py", bad_runner)}
    assert "L031-run-artifact-permissions" in rules
    good_runner = bad_runner + "_secure_file(path)\npath.chmod(0o711)\n"
    assert "L031-run-artifact-permissions" not in {
        item["rule"] for item in lint_rules.lint_source("arena/runner.py", good_runner)
    }
    bad_loop = "def tick(self): pass\n"
    assert "L031-run-artifact-permissions" in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/loop.py", bad_loop)
    }
    good_loop = "def tick(self): pass\npath.chmod(0o600)\n"
    assert "L031-run-artifact-permissions" not in {
        item["rule"] for item in lint_rules.lint_source("arena/dispatcher/loop.py", good_loop)
    }
