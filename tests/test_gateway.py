import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from arena.config import ModelConfig
from arena.gateway import ModelClient, ModelError, ModelGateway


class FakeUpstream:
    def __init__(self) -> None:
        self.responses: list[tuple[int, bytes, str]] = []
        self.requests: list[dict] = []
        self.headers_seen: list[dict] = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.delay = 0.0
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.url = ""

    def start(self) -> "FakeUpstream":
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode() or "{}")
                with upstream.lock:
                    upstream.requests.append(payload)
                    upstream.headers_seen.append(dict(self.headers))
                    upstream.active += 1
                    upstream.max_active = max(upstream.max_active, upstream.active)
                try:
                    if upstream.delay:
                        time.sleep(upstream.delay)
                    if upstream.responses:
                        status, body, content_type = upstream.responses.pop(0)
                    else:
                        body = json.dumps(
                            {
                                "id": "chatcmpl-test",
                                "model": payload.get("model"),
                                "choices": [{"message": {"role": "assistant", "content": "pong"}}],
                                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                            }
                        ).encode()
                        status, content_type = 200, "application/json"
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                finally:
                    with upstream.lock:
                        upstream.active -= 1

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)


@pytest.fixture()
def upstream():
    fake = FakeUpstream().start()
    yield fake
    fake.stop()


def make_gateway(upstream: FakeUpstream, **overrides) -> ModelGateway:
    sleeps: list[float] = []
    config = ModelConfig(
        name="test-model",
        base_url=upstream.url + "/v1",
        api_key="test-upstream-key",
        allowed_models=("test-model", "other-model"),
        timeout_s=5.0,
        max_concurrency=overrides.get("max_concurrency", 2),
        max_retries=overrides.get("max_retries", 2),
        retry_backoff_s=overrides.get("retry_backoff_s", 0.01),
        extra_headers=overrides.get("extra_headers", ()),
    )

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    gateway = ModelGateway(config, sleep=fake_sleep)
    gateway.sleeps = sleeps  # type: ignore[attr-defined]
    gateway.start()
    return gateway


def test_gateway_forwards_and_records_usage(upstream: FakeUpstream) -> None:
    gateway = make_gateway(upstream)
    try:
        client = ModelClient(gateway.base_url, "test-model")
        response = client.chat([{"role": "user", "content": "ping"}], max_tokens=16, temperature=0)
        assert response["choices"][0]["message"]["content"] == "pong"
        assert "test-upstream-key" not in json.dumps(response)
        assert upstream.requests[0]["max_tokens"] == 16
        assert upstream.headers_seen[0]["Authorization"] == "Bearer test-upstream-key"
        assert isinstance(upstream.headers_seen[0].get("User-Agent"), str) and upstream.headers_seen[0]["User-Agent"]
        stats = gateway.stats.snapshot()
        assert stats["requests"] == 1
        assert stats["completed"] == 1
        assert stats["total_tokens"] == 7
        assert stats["by_model"]["test-model"] == 1
        with urllib.request.urlopen(gateway.base_url + "/models", timeout=5) as response:
            models_raw = response.read()
            models = json.loads(models_raw)
        assert [item["id"] for item in models["data"]] == ["test-model", "other-model"]
        assert b"test-upstream-key" not in models_raw
        with urllib.request.urlopen(gateway.base_url + "/health", timeout=5) as response:
            health_raw = response.read()
            health = json.loads(health_raw)
        assert health["status"] == "ok"
        assert b"test-upstream-key" not in health_raw
        with pytest.raises(urllib.error.HTTPError) as info:
            urllib.request.urlopen(gateway.base_url + "/unknown", timeout=5)
        assert info.value.code == 404
    finally:
        gateway.stop()


def test_gateway_rejects_disallowed_model_and_bad_requests(upstream: FakeUpstream) -> None:
    gateway = make_gateway(upstream)
    try:
        client = ModelClient(gateway.base_url, "not-allowed")
        with pytest.raises(ModelError) as info:
            client.chat([{"role": "user", "content": "hi"}])
        assert info.value.status == 400
        assert gateway.stats.snapshot()["errors"] == 1

        def post_raw(body: bytes, path: str = "/chat/completions"):
            request = urllib.request.Request(
                gateway.base_url + path, data=body, headers={"Content-Type": "application/json"}, method="POST"
            )
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        status, _body = post_raw(b"{bad", "/chat/completions")
        assert status == 400
        status, _body = post_raw(b"[]", "/chat/completions")
        assert status == 400
        status, _body = post_raw(json.dumps({"model": "test-model"}).encode(), "/chat/completions")
        assert status == 400
        status, _body = post_raw(json.dumps({"model": "test-model", "messages": []}).encode(), "/other")
        assert status == 404
    finally:
        gateway.stop()


def test_gateway_retries_then_succeeds(upstream: FakeUpstream) -> None:
    gateway = make_gateway(upstream, max_retries=2)
    try:
        upstream.responses = [
            (503, b'{"error":"busy"}', "application/json"),
            (429, b'{"error":"slow"}', "application/json"),
        ]
        client = ModelClient(gateway.base_url, "test-model")
        response = client.chat([{"role": "user", "content": "hi"}])
        assert response["choices"][0]["message"]["content"] == "pong"
        stats = gateway.stats.snapshot()
        assert stats["retries"] == 2
        sleeps = gateway.sleeps  # type: ignore[attr-defined]
        assert len(sleeps) == 2
        assert 0 < sleeps[0] < sleeps[1]
    finally:
        gateway.stop()


def test_gateway_retries_exhausted(upstream: FakeUpstream) -> None:
    gateway = make_gateway(upstream, max_retries=1)
    try:
        upstream.responses = [
            (500, b"bad things", "text/plain"),
            (502, b"[1,2]", "application/json"),
            (200, b"", "application/json"),
        ]
        client = ModelClient(gateway.base_url, "test-model")
        with pytest.raises(ModelError) as info:
            client.chat([{"role": "user", "content": "hi"}])
        assert info.value.status == 502
        stats = gateway.stats.snapshot()
        assert stats["retries"] == 1
        assert stats["errors"] == 1
    finally:
        gateway.stop()


def test_gateway_upstream_invalid_payloads(upstream: FakeUpstream) -> None:
    gateway = make_gateway(upstream, max_retries=0)
    try:
        upstream.responses = [(200, b"not json", "text/plain")]
        client = ModelClient(gateway.base_url, "test-model")
        with pytest.raises(ModelError) as info:
            client.chat([{"role": "user", "content": "hi"}])
        assert info.value.status == 502
        upstream.responses = [(200, b"[1,2]", "application/json")]
        with pytest.raises(ModelError) as info:
            client.chat([{"role": "user", "content": "hi"}])
        assert info.value.status == 502
        upstream.responses = [(404, b"missing", "text/plain")]
        with pytest.raises(ModelError) as info:
            client.chat([{"role": "user", "content": "hi"}])
        assert info.value.status == 404
    finally:
        gateway.stop()


def test_gateway_unreachable_upstream() -> None:
    config = ModelConfig(
        name="test-model",
        base_url="http://127.0.0.1:1/v1",
        api_key="test-key",
        allowed_models=("test-model",),
        timeout_s=0.5,
        max_retries=0,
        retry_backoff_s=0.01,
    )
    gateway = ModelGateway(config, sleep=lambda _s: None)
    try:
        gateway.start()
        client = ModelClient(gateway.base_url, "test-model", timeout_s=3)
        with pytest.raises(ModelError) as info:
            client.chat([{"role": "user", "content": "hi"}])
        assert info.value.status == 502
    finally:
        gateway.stop()
    with pytest.raises(ModelError):
        ModelClient("http://127.0.0.1:1/v1", "test-model", timeout_s=0.5).chat([{"role": "user", "content": "hi"}])


def test_gateway_enforces_concurrency(upstream: FakeUpstream) -> None:
    upstream.delay = 0.1
    gateway = make_gateway(upstream, max_concurrency=1)
    try:
        client = ModelClient(gateway.base_url, "test-model")
        results: list[bool] = []

        def call() -> None:
            response = client.chat([{"role": "user", "content": "hi"}])
            results.append(response["choices"][0]["message"]["content"] == "pong")

        threads = [threading.Thread(target=call) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert results == [True, True]
        assert upstream.max_active == 1
    finally:
        gateway.stop()


def test_model_client_payload_fields(upstream: FakeUpstream) -> None:
    gateway = make_gateway(upstream)
    try:
        client = ModelClient(gateway.base_url, "test-model")
        tools = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
        client.chat([{"role": "user", "content": "x"}], tools=tools, tool_choice="auto", max_tokens=10, temperature=0.5)
        request = upstream.requests[-1]
        assert request["tools"] == tools
        assert request["tool_choice"] == "auto"
        assert request["temperature"] == 0.5
    finally:
        gateway.stop()


def test_gateway_priority_lane_and_health_metrics(upstream: FakeUpstream) -> None:
    upstream.delay = 0.3
    gateway = make_gateway(upstream, max_concurrency=2)
    try:
        normal = ModelClient(gateway.base_url, "test-model")
        priority = ModelClient(gateway.base_url, "test-model", priority=True)
        errors: list[Exception] = []

        def call_normal() -> None:
            try:
                normal.chat([{"role": "user", "content": "normal"}])
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=call_normal)
        thread.start()
        deadline = time.time() + 2
        while time.time() < deadline and upstream.active < 1:
            time.sleep(0.01)
        response = priority.chat([{"role": "user", "content": "priority"}])
        assert response["choices"][0]["message"]["content"] == "pong"
        thread.join(timeout=5)
        assert not errors
        assert upstream.max_active == 2
        health = priority.health()
        assert health["max_concurrency"] == 2
        assert health["stats"]["completed"] == 2
        assert health["stats"]["in_flight"] == 0
        assert health["stats"]["waiting"] == 0
    finally:
        gateway.stop()


def test_gateway_sends_extra_headers(upstream: FakeUpstream) -> None:
    gateway = make_gateway(upstream, extra_headers=(("x-session", "s1"),))
    try:
        client = ModelClient(gateway.base_url, "test-model")
        client.chat([{"role": "user", "content": "hi"}])
        headers = upstream.headers_seen[0]
        assert headers["X-Session"] == "s1" or headers.get("x-session") == "s1"
        assert "User-Agent" in headers
    finally:
        gateway.stop()


def test_adaptive_limiter_aimd_and_priority_slots(upstream: FakeUpstream) -> None:
    from arena.gateway import AdaptiveLimiter

    limiter = AdaptiveLimiter(4, initial=2)
    assert limiter.effective == 2
    # effective=2 时普通请求只能占用 1 个槽位（为 priority 预留 1 个）：
    # 第二个普通请求必须阻塞，priority 请求仍可拿到保留槽位。
    limiter.acquire(False)
    assert limiter._active == 1
    acquired_second: list[bool] = []
    second = threading.Thread(target=lambda: (limiter.acquire(False), acquired_second.append(True)), daemon=True)
    second.start()
    time.sleep(0.1)
    assert limiter._active == 1 and not acquired_second
    limiter.acquire(True)
    assert limiter._active == 2
    limiter.release(True)
    assert limiter._active == 1 and not acquired_second
    limiter.release(False)
    second.join(timeout=2)
    assert acquired_second and limiter._active == 1
    limiter.release(False)
    assert limiter._active == 0
    for _ in range(2):
        limiter.record_success()
    assert limiter.effective == 3
    # 同一时间窗内的连续 429 只减半一次；窗口过后再减半。
    now = [0.0]
    limiter2 = AdaptiveLimiter(8, initial=8, decrease_window_s=5.0, clock=lambda: now[0])
    assert limiter2.record_rate_limit() == 4
    assert limiter2.record_rate_limit() == 4
    now[0] = 6.0
    assert limiter2.record_rate_limit() == 2
    assert limiter.record_rate_limit() == 1


def test_gateway_shrinks_effective_concurrency_on_429(upstream: FakeUpstream) -> None:
    upstream.responses = [(429, b'{"error":"rate limited"}', "application/json")] * 3
    gateway = make_gateway(upstream, max_concurrency=4, max_retries=0)
    try:
        before = gateway.health()["effective_concurrency"]
        assert before == 4
        client = ModelClient(gateway.base_url, "test-model")
        with pytest.raises(ModelError) as info:
            client.chat([{"role": "user", "content": "hi"}])
        assert info.value.status == 429
        health = gateway.health()
        assert health["effective_concurrency"] == 2
        assert health["stats"]["rate_limits"] == 1
    finally:
        gateway.stop()
