"""本地 OpenAI 兼容 Model Gateway：模型白名单校验、并发限制、重试与用量统计。

模型密钥只保存在 gateway 进程配置中；solver 与 Dispatcher 只连本地网关地址（INV-1/INV-8）。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from arena.config import ModelConfig

# 上游网关的临时错误码（含 Cloudflare 风格的 520–524）。
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


class ModelError(Exception):
    """模型调用错误；status=0 表示网络或响应解析失败。"""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class GatewayStats:
    """线程安全的用量与错误统计（请求/完成/错误/重试/token/按模型）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {
            "requests": 0,
            "completed": 0,
            "errors": 0,
            "retries": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "in_flight": 0,
            "waiting": 0,
            "rate_limits": 0,
            "by_model": {},
        }

    def _inc(self, key: str, amount: int = 1) -> None:
        with self._lock:
            self._data[key] = int(self._data[key]) + amount

    def record_request(self, model: str) -> None:
        with self._lock:
            self._data["requests"] = int(self._data["requests"]) + 1
            by_model = self._data["by_model"]
            by_model[model] = int(by_model.get(model, 0)) + 1

    def record_error(self) -> None:
        self._inc("errors")

    def record_retry(self) -> None:
        self._inc("retries")

    def record_completed(self) -> None:
        self._inc("completed")

    def record_in_flight(self, delta: int) -> None:
        self._inc("in_flight", delta)

    def record_waiting(self, delta: int) -> None:
        self._inc("waiting", delta)

    def record_rate_limit(self) -> None:
        self._inc("rate_limits")

    def record_usage(self, usage: dict[str, Any]) -> None:
        with self._lock:
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                try:
                    self._data[key] = int(self._data[key]) + int(usage.get(key, 0) or 0)
                except (TypeError, ValueError):
                    continue

    def snapshot(self) -> dict[str, Any]:
        """返回统计快照字典（请求/完成/错误/重试/token 与按模型计数）。"""
        with self._lock:
            data = json.loads(json.dumps(self._data))
        return data


class AdaptiveLimiter:
    """动态并发限制器：按上游限流反馈 AIMD 调整有效并发，而不是写死外部并发上限。

    正常请求使用 effective-1 个槽位（为 priority 请求留 1 个），当 maximum 或 effective 为 1 时
    normal limit 取 1（无处预留）；连续成功达到 effective 次后有效并发 +1（不超过 maximum），
    收到 429/限流则减半并清零成功计数。
    """

    def __init__(
        self,
        maximum: int,
        initial: int | None = None,
        *,
        decrease_window_s: float = 5.0,
        clock: Any = time.monotonic,
    ) -> None:
        self.maximum = max(1, int(maximum))
        start = self.maximum if not initial else int(initial)
        self.effective = max(1, min(self.maximum, start))
        self._active = 0
        self._priority_active = 0
        self._successes = 0
        self._decrease_window_s = max(0.0, float(decrease_window_s))
        self._clock = clock
        self._last_decrease = float("-inf")
        self._cond = threading.Condition()

    def _normal_limit(self) -> int:
        if self.maximum <= 1:
            return 1
        return max(1, self.effective - 1)

    def acquire(self, priority: bool = False) -> None:
        with self._cond:
            while True:
                if priority:
                    if self._active < self.effective:
                        self._active += 1
                        self._priority_active += 1
                        return
                elif self._active < self._normal_limit():
                    self._active += 1
                    return
                self._cond.wait(timeout=0.5)

    def release(self, priority: bool = False) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            if priority:
                self._priority_active = max(0, self._priority_active - 1)
            self._cond.notify_all()

    def record_success(self) -> int:
        with self._cond:
            self._successes += 1
            if self._successes >= self.effective and self.effective < self.maximum:
                self.effective += 1
                self._successes = 0
                self._cond.notify_all()
            return self.effective

    def record_rate_limit(self) -> int:
        """收到 429 时限流退避：同一时间窗内只减半一次，避免连续 429 把并发瞬间打到 1。"""
        with self._cond:
            self._successes = 0
            now = float(self._clock())
            if self.effective > 1 and now - self._last_decrease >= self._decrease_window_s:
                self.effective = max(1, self.effective // 2)
                self._last_decrease = now
            self._cond.notify_all()
            return self.effective


class _GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], gateway: ModelGateway) -> None:
        self.gateway = gateway
        super().__init__(address, _GatewayHandler)


class _GatewayHandler(BaseHTTPRequestHandler):
    server: _GatewayServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self) -> None:
        gateway = self.server.gateway
        if self.path.rstrip("/").endswith("/models"):
            models = [{"id": name, "object": "model"} for name in gateway.config.allowed_models]
            self._send(200, {"object": "list", "data": models})
            return
        if self.path.rstrip("/").endswith("/health"):
            self._send(200, gateway.health())
            return
        self._send(404, {"error": {"message": "unknown endpoint", "type": "not_found"}})

    def do_POST(self) -> None:
        gateway = self.server.gateway
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send(404, {"error": {"message": "unknown endpoint", "type": "not_found"}})
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send(400, {"error": {"message": "invalid JSON body", "type": "invalid_request_error"}})
            return
        if not isinstance(payload, dict):
            self._send(400, {"error": {"message": "body must be an object", "type": "invalid_request_error"}})
            return
        priority = self.headers.get("X-Arena-Priority", "").strip().lower() in {"1", "true", "dispatcher"}
        status, body = gateway.handle_chat(payload, priority=priority)
        self._send(status, body)


class ModelGateway:
    """本地模型中转服务：白名单校验、信号量限并发、指数退避重试并记录统计。

    网络请求沿用进程环境中的代理设置，不做硬编码覆盖。
    """

    def __init__(self, config: ModelConfig, *, host: str = "127.0.0.1", port: int = 0, sleep: Any = time.sleep) -> None:
        self.config = config
        self.host = host
        self._port = port
        self._sleep = sleep
        self.stats = GatewayStats()
        self.limiter = AdaptiveLimiter(config.max_concurrency, initial=config.initial_concurrency or None)
        self._server: _GatewayServer | None = None
        self._thread: threading.Thread | None = None
        self._closed = False

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("gateway not started")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def health(self) -> dict[str, Any]:
        """返回 /health 内容：状态、网关统计、硬上限与当前有效并发（Dispatcher 状态展示用）。"""
        return {
            "status": "ok",
            "max_concurrency": int(self.config.max_concurrency),
            "effective_concurrency": int(self.limiter.effective),
            "stats": self.stats.snapshot(),
        }

    def start(self) -> str:
        """启动本地 HTTP 服务（幂等：已启动时不重启）并返回 base_url。"""
        if self._server is None:
            self._server = _GatewayServer((self.host, self._port), self)
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
        return self.base_url

    def stop(self) -> None:
        """停止服务并关闭监听；标记 _closed 使后续请求不再重试，后台线程最多等待 5 秒。"""
        self._closed = True
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _validate(self, payload: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
        """检查模型在 allowed_models 内且 messages 为列表；失败返回 400 错误体。"""
        model = payload.get("model")
        if not isinstance(model, str) or model not in self.config.allowed_models:
            return None, {"error": {"message": "model is not allowed", "type": "invalid_request_error"}}
        if not isinstance(payload.get("messages"), list):
            return None, {"error": {"message": "messages must be a list", "type": "invalid_request_error"}}
        return model, None

    def _post_upstream(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """转发到上游 /chat/completions；HTTP 错误保留状态码，网络/解析错误统一返回 502 错误体。"""
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "rwctf-agent/1.0",
        }
        for name, value in self.config.extra_headers:
            headers[name] = value
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_s) as response:
                raw = response.read()
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return 502, {"error": {"message": "invalid JSON from upstream", "type": "upstream_error"}}
                if not isinstance(body, dict):
                    return 502, {"error": {"message": "invalid upstream response", "type": "upstream_error"}}
                return 200, body
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {"error": {"message": raw.decode("utf-8", errors="replace")[:300], "type": "upstream_error"}}
            if not isinstance(body, dict):
                body = {"error": {"message": str(body)[:300], "type": "upstream_error"}}
            return exc.code, body
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 502, {"error": {"message": f"upstream request failed: {exc}", "type": "upstream_error"}}

    def handle_chat(self, payload: dict[str, Any], *, priority: bool = False) -> tuple[int, dict[str, Any]]:
        """校验后在自适应并发限制内转发；priority 请求可用保留槽位，可重试状态按指数退避重试。"""
        model, error = self._validate(payload)
        if error is not None:
            self.stats.record_error()
            return 400, error
        assert model is not None
        self.stats.record_request(model)
        self.stats.record_waiting(1)
        try:
            self.limiter.acquire(priority=priority)
        finally:
            self.stats.record_waiting(-1)
        self.stats.record_in_flight(1)
        try:
            attempt = 0
            while True:
                status, body = self._post_upstream(payload)
                if status == 429:
                    self.stats.record_rate_limit()
                    self.limiter.record_rate_limit()
                retryable = status in RETRYABLE_STATUS
                if retryable and attempt < self.config.max_retries and not self._closed:
                    self.stats.record_retry()
                    self._sleep(self.config.retry_backoff_s * (2**attempt))
                    attempt += 1
                    continue
                if status == 200:
                    self.stats.record_completed()
                    self.limiter.record_success()
                    usage = body.get("usage")
                    if isinstance(usage, dict):
                        self.stats.record_usage(usage)
                else:
                    self.stats.record_error()
                return status, body
        finally:
            self.stats.record_in_flight(-1)
            self.limiter.release(priority=priority)


class ModelClient:
    """网关客户端：只访问本地 gateway，非 2xx/网络错误转为 ModelError。"""

    def __init__(self, base_url: str, model: str, *, timeout_s: float = 600.0, priority: bool = False) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.priority = priority

    def health(self) -> dict[str, Any]:
        """读取本地网关卡 /health（并发/排队/用量指标），失败抛 ModelError。"""
        root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        request = urllib.request.Request(root + "/health", headers={"Accept": "application/json"}, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ModelError(f"gateway health failed: {exc}") from exc
        if not isinstance(data, dict):
            raise ModelError("invalid gateway health response")
        return data

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """调用 /chat/completions；可选 tools/tool_choice/max_tokens/temperature，返回响应 JSON 对象。"""
        payload: dict[str, Any] = {"model": self.model, "messages": messages}
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if temperature is not None:
            payload["temperature"] = temperature
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.priority:
            headers["X-Arena-Priority"] = "1"
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s or self.timeout_s) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode("utf-8"))
                message = str(detail.get("error", detail))[:300]
            except (ValueError, UnicodeDecodeError):
                message = f"model gateway HTTP {exc.code}"
            raise ModelError(message, status=exc.code) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ModelError(f"model gateway unreachable: {exc}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ModelError("invalid JSON from model gateway") from exc
        if not isinstance(body, dict):
            raise ModelError("invalid response from model gateway")
        return body
