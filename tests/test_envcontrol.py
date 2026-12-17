import threading
import time

from arena.dispatcher.envcontrol import OnlineEnvController
from arena.platform.base import PlatformError


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------- env controller


class FakeEnvPlatform:
    def __init__(self) -> None:
        self.starts: list[str] = []
        self.closes: list[str] = []
        self.start_error: Exception | None = None
        self.close_error: Exception | None = None
        self.gate: threading.Event | None = None

    def start_env(self, code: str) -> dict:
        self.starts.append(code)
        if self.gate is not None:
            self.gate.wait(timeout=5)
        if self.start_error is not None:
            raise self.start_error
        return {"unique_code": code}

    def close_env(self, code: str) -> dict:
        self.closes.append(code)
        if self.close_error is not None:
            raise self.close_error
        return {"closed": True}


def test_env_controller_sync_lifecycle() -> None:
    platform = FakeEnvPlatform()
    clock = FakeClock()
    events: list[tuple[str, dict]] = []
    controller = OnlineEnvController(
        platform,
        max_online=2,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_event=lambda name, payload: events.append((name, payload)),
        spawn_threads=False,
    )
    controller.reconcile(["a", "b", "c"])
    assert platform.starts == ["a", "b"]
    view = controller.state_view()
    assert view["a"]["status"] == "ready" and view["a"]["epoch"] == 1
    assert view["a"]["remaining_s"] == 30.0
    assert "c" not in view or view["c"]["status"] == "idle"
    controller.reconcile(["a"])
    assert platform.closes == ["b"]
    view = controller.state_view()
    assert view["b"]["status"] == "idle" and view["b"]["started_at"] is None
    clock.advance(31.0)
    controller.reconcile(["a"])
    assert "a" in platform.closes
    assert controller.state_view()["a"]["status"] == "idle"
    clock.advance(6.0)
    controller.reconcile(["a"])
    assert platform.starts == ["a", "b", "a"]
    assert controller.state_view()["a"]["epoch"] == 2
    controller.close_all()
    assert platform.closes[-1] == "a"
    assert controller.state_view()["a"]["status"] == "idle"
    assert any(event[0] == "env_start" for event in events)
    assert any(event[0] == "env_stop" for event in events)


def test_env_controller_swap_closes_before_starting() -> None:
    order: list[tuple[str, str]] = []

    class OrderedPlatform(FakeEnvPlatform):
        def start_env(self, code: str) -> dict:
            order.append(("start", code))
            return super().start_env(code)

        def close_env(self, code: str) -> dict:
            order.append(("close", code))
            return super().close_env(code)

    platform = OrderedPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, retry_s=0.05, spawn_threads=False)
    controller.reconcile(["a"])
    assert platform.starts == ["a"]
    controller.reconcile(["b"])
    assert platform.closes == ["a"]
    assert platform.starts == ["a", "b"]
    assert order == [("start", "a"), ("close", "a"), ("start", "b")]
    view = controller.state_view()
    assert view["a"]["status"] == "idle" and view["b"]["status"] == "ready"
    assert sum(1 for item in view.values() if item["status"] == "ready") == 1


def test_env_controller_failures_and_retry() -> None:
    platform = FakeEnvPlatform()
    platform.start_error = PlatformError("busy")
    clock = FakeClock()
    events: list[tuple[str, dict]] = []
    controller = OnlineEnvController(
        platform,
        max_online=1,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_event=lambda name, payload: events.append((name, payload)),
        spawn_threads=False,
    )
    controller.reconcile(["a"])
    view = controller.state_view()
    assert view["a"]["status"] == "failed" and "busy" in view["a"]["last_error"]
    controller.reconcile(["a"])
    assert platform.starts == ["a"]
    platform.start_error = None
    clock.advance(6.0)
    controller.reconcile(["a"])
    assert platform.starts == ["a", "a"]
    assert controller.state_view()["a"]["status"] == "ready"
    platform.close_error = PlatformError("close failed")
    controller.reconcile([])
    view = controller.state_view()
    assert view["a"]["status"] == "close_failed" and "close failed" in view["a"]["last_error"]
    platform.close_error = None
    controller.reconcile(["b"])
    assert platform.starts == ["a", "a"]
    clock.advance(6.0)
    controller.reconcile(["b"])
    view = controller.state_view()
    assert view["a"]["status"] == "idle" and view["b"]["status"] == "ready"
    assert any(event[0] == "env_start_failed" for event in events)


def test_env_controller_async_start_cancel_and_error_paths() -> None:
    platform = FakeEnvPlatform()
    platform.gate = threading.Event()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, retry_s=0.05, spawn_threads=True)
    controller.reconcile(["a"])
    deadline = time.time() + 2
    while time.time() < deadline and "a" not in controller.state_view():
        time.sleep(0.005)
    assert controller.state_view()["a"]["status"] == "starting"
    controller.reconcile([])
    platform.gate.set()
    deadline = time.time() + 3
    while time.time() < deadline and controller.state_view()["a"]["status"] != "idle":
        time.sleep(0.01)
    assert controller.state_view()["a"]["status"] == "idle"
    assert platform.starts == ["a"] and platform.closes == ["a"]
    platform.gate = None
    time.sleep(0.08)
    controller.reconcile(["a"])
    deadline = time.time() + 3
    while time.time() < deadline and controller.state_view()["a"]["status"] != "ready":
        time.sleep(0.01)
    assert controller.state_view()["a"]["status"] == "ready"
    controller.close_all()
    assert controller.state_view()["a"]["status"] == "idle"
    controller.close_all()


def test_env_controller_close_all_retries_close_failed() -> None:
    platform = FakeEnvPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, retry_s=5.0, spawn_threads=False)
    controller.reconcile(["a"])
    platform.close_error = PlatformError("close failed")
    controller.reconcile([])
    assert controller.state_view()["a"]["status"] == "close_failed"
    platform.close_error = None
    controller.close_all()
    view = controller.state_view()
    assert view["a"]["status"] == "idle"
    assert platform.closes == ["a", "a"]


def test_env_controller_unexpected_state_guard() -> None:
    platform = FakeEnvPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, spawn_threads=False)
    controller.reconcile(["a"])
    controller._states["a"].status = "idle"
    controller._do_start("a")
    # 平台启动已发出但状态不是 starting 时，必须立刻补关平台环境，且不得标记为 ready。
    assert platform.closes == ["a"]
    assert controller.state_view()["a"]["status"] == "idle"


def test_env_controller_writes_hints_on_expiry_and_restart() -> None:
    platform = FakeEnvPlatform()
    clock = FakeClock()
    hints: list[tuple[str, str, str]] = []
    controller = OnlineEnvController(
        platform,
        max_online=1,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_hint=lambda code, content, creator: hints.append((code, content, creator)),
        spawn_threads=False,
    )
    controller.reconcile(["a"])
    assert hints == []
    clock.advance(31.0)
    controller.reconcile(["a"])
    assert any("即将关闭并重建" in content for _, content, _ in hints)
    assert not any("container_addr" in content or "list_challenges" in content for _, content, _ in hints)
    clock.advance(6.0)
    controller.reconcile(["a"])
    assert any("已重新创建" in content for _, content, _ in hints)
    assert not any("container_addr" in content or "list_challenges" in content for _, content, _ in hints)
    controller.reconcile(["b"])
    assert any("已由调度器关闭" in content for _, content, _ in hints)


def test_env_controller_hint_callback_failure_is_ignored() -> None:
    platform = FakeEnvPlatform()
    clock = FakeClock()

    def broken_hint(_code: str, _content: str, _creator: str) -> None:
        raise RuntimeError("hint store down")

    controller = OnlineEnvController(
        platform,
        max_online=1,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_hint=broken_hint,
        spawn_threads=False,
    )
    controller.reconcile(["a"])
    clock.advance(31.0)
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "idle"


def test_env_controller_stale_start_still_closes_platform_env() -> None:
    platform = FakeEnvPlatform()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=30.0, spawn_threads=False)
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "ready"
    # 模拟平台启动响应到达前状态已被其他路径改成 closing/idle：必须补关已启动的平台环境。
    controller._states["a"].status = "idle"
    controller._do_start("a")
    assert platform.closes == ["a"]
    assert controller.state_view()["a"]["status"] == "idle"


def test_env_controller_platform_429_cooldown_retry() -> None:
    from arena.platform.base import PlatformHTTPError

    class CooldownPlatform(FakeEnvPlatform):
        def __init__(self) -> None:
            super().__init__()
            self.first = True

        def start_env(self, code: str) -> dict:
            self.starts.append(code)
            if self.first:
                self.first = False
                raise PlatformHTTPError(429, '{"code":"environment_cooldown","retryAfterSeconds":5}')
            return {"unique_code": code}

    platform = CooldownPlatform()
    clock = FakeClock()
    events: list[tuple[str, dict]] = []
    controller = OnlineEnvController(
        platform,
        max_online=1,
        env_duration_s=30.0,
        retry_s=5.0,
        clock=clock,
        on_event=lambda name, payload: events.append((name, payload)),
        spawn_threads=False,
    )
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "failed"
    assert any(name == "env_start_failed" for name, _ in events)
    controller.reconcile(["a"])
    assert len(platform.starts) == 1
    clock.advance(6.0)
    controller.reconcile(["a"])
    assert len(platform.starts) == 2
    assert controller.state_view()["a"]["status"] == "ready"


def test_env_controller_zero_duration_never_expires() -> None:
    platform = FakeEnvPlatform()
    clock = FakeClock()
    controller = OnlineEnvController(platform, max_online=1, env_duration_s=0, spawn_threads=False, clock=clock)
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "ready"
    assert controller.state_view()["a"]["remaining_s"] is None
    clock.advance(100000.0)
    controller.reconcile(["a"])
    assert controller.state_view()["a"]["status"] == "ready"
    assert platform.closes == []
