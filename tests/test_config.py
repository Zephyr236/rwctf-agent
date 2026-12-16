from pathlib import Path

import pytest

from arena.config import ConfigError, EnvConfig, load_env_config


def valid_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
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


def test_load_valid_config(tmp_path: Path) -> None:
    config = load_env_config(valid_env(tmp_path))
    assert isinstance(config, EnvConfig)
    assert config.run_mode == "local-interactive"
    assert config.model.name == "test-model"
    assert config.model.allowed_models == ("test-model", "other-model")
    assert config.limits.max_online_envs == 3
    assert config.resource_probe == "host"
    assert config.solver.bootstrap_timeout_s == 900.0
    assert config.dispatcher.interval_s == 75.0


def test_hosted_run_mode_config(tmp_path: Path) -> None:
    config = load_env_config(valid_env(tmp_path, ARENA_RUN_MODE="hosted"))
    assert config.run_mode == "hosted"
    assert config.validate() is None
    from arena.runner import _solver_env

    env = _solver_env(
        config,
        graph_url="http://127.0.0.1:1",
        gateway_url="http://127.0.0.1:2/v1",
        platform_proxy_url="http://127.0.0.1:3",
        deadline=123.0,
        source_env={"PATH": "/usr/bin"},
    )
    assert env["ARENA_PLATFORM_PROXY_URL"] == "http://127.0.0.1:3"
    assert not any("access" in key.lower() or "browser" in key.lower() for key in env)


def test_public_view_hides_secrets(tmp_path: Path) -> None:
    config = load_env_config(valid_env(tmp_path))
    view = config.public_view()
    assert view["solver_token_present"] is True
    text = str(view) + repr(config) + str(config)
    assert "test-model-key" not in text
    assert "test-solver-token" not in text


def test_secret_can_come_from_file(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("file-secret\n", encoding="utf-8")
    env = valid_env(tmp_path)
    env.pop("ARENA_MODEL_API_KEY")
    env["ARENA_MODEL_API_KEY_FILE"] = str(key_file)
    env.pop("ARENA_SOLVER_TOKEN")
    token_file = tmp_path / "token"
    token_file.write_text("file-token\n", encoding="utf-8")
    env["ARENA_SOLVER_TOKEN_FILE"] = str(token_file)
    config = load_env_config(env)
    assert config.model.api_key == "file-secret"
    assert config.solver_token == "file-token"


def test_missing_required_variables(tmp_path: Path) -> None:
    for name in ("ARENA_SOLVER_API_BASE", "ARENA_MODEL_NAME", "ARENA_MODEL_BASE_URL", "ARENA_MAX_ONLINE_ENVS"):
        env = valid_env(tmp_path)
        env.pop(name)
        with pytest.raises(ConfigError):
            load_env_config(env)
    with pytest.raises(ConfigError):
        load_env_config(valid_env(tmp_path, ARENA_SOLVER_TOKEN="", ARENA_MODEL_API_KEY=""))


def test_missing_secret_file(tmp_path: Path) -> None:
    env = valid_env(tmp_path)
    env.pop("ARENA_MODEL_API_KEY")
    env["ARENA_MODEL_API_KEY_FILE"] = str(tmp_path / "missing")
    with pytest.raises(ConfigError):
        load_env_config(env)


def test_model_must_be_allowed(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_env_config(valid_env(tmp_path, ARENA_ALLOWED_MODELS="another-model"))


def test_allowed_models_are_required(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_env_config(valid_env(tmp_path, ARENA_ALLOWED_MODELS=""))


def test_invalid_numbers_and_modes(tmp_path: Path) -> None:
    for name, value in (
        ("ARENA_MAX_ONLINE_ENVS", "nan"),
        ("ARENA_ENV_DURATION_S", "abc"),
        ("ARENA_MODEL_TIMEOUT_S", "0"),
        ("ARENA_MODEL_MAX_CONCURRENCY", "0"),
        ("ARENA_BOOTSTRAP_TIMEOUT_S", "0"),
        ("ARENA_MAX_TURNS", "0"),
        ("ARENA_JOBS_LIMIT", "0"),
        ("ARENA_DISPATCH_INTERVAL_S", "0"),
    ):
        with pytest.raises(ConfigError):
            load_env_config(valid_env(tmp_path, **{name: value}))
    with pytest.raises(ConfigError):
        load_env_config(valid_env(tmp_path, ARENA_RUN_MODE="weird"))
    with pytest.raises(ConfigError):
        load_env_config(valid_env(tmp_path, ARENA_RESOURCE_PROBE="gpu"))
    with pytest.raises(ConfigError):
        load_env_config(valid_env(tmp_path, ARENA_MAX_ONLINE_ENVS="-1"))


def test_extra_model_headers_config(tmp_path: Path) -> None:
    env = valid_env(tmp_path)
    env["ARENA_MODEL_EXTRA_HEADERS"] = '{"User-Agent": "rwctf-agent/1.0", "x-session": "abc"}'
    cfg = load_env_config(env)
    assert cfg.model.extra_headers == (("User-Agent", "rwctf-agent/1.0"), ("x-session", "abc"))
    for raw in ("not-json", "[]", '{"X": 1}', '{"": "v"}'):
        bad = dict(env)
        bad["ARENA_MODEL_EXTRA_HEADERS"] = raw
        try:
            load_env_config(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected failure for {raw!r}")


def test_initial_concurrency_and_solver_uid_config(tmp_path: Path) -> None:
    env = valid_env(tmp_path, ARENA_MODEL_MAX_CONCURRENCY="16", ARENA_MODEL_INITIAL_CONCURRENCY="4")
    cfg = load_env_config(env)
    assert cfg.model.max_concurrency == 16
    assert cfg.model.initial_concurrency == 4
    cfg2 = load_env_config(valid_env(tmp_path, ARENA_SOLVER_UID="1000", ARENA_SOLVER_GID="1001"))
    assert cfg2.dispatcher.solver_uid == 1000 and cfg2.dispatcher.solver_gid == 1001
    missing_uid = valid_env(tmp_path)
    missing_uid.pop("ARENA_SOLVER_UID")
    try:
        load_env_config(missing_uid)
    except ValueError:
        pass
    else:
        raise AssertionError("ARENA_SOLVER_UID must be required")
    for bad in ({"ARENA_MODEL_INITIAL_CONCURRENCY": "99"}, {"ARENA_SOLVER_UID": "abc"}):
        try:
            load_env_config(valid_env(tmp_path, **bad))
        except ValueError:
            continue
        raise AssertionError(f"expected failure for {bad}")
