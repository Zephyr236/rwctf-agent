"""Runner 侧平台代理：solver 只访问本机代理提交 flag / 请求环境，不接触平台 token（INV-8）。

平台要求先 start 环境后才能提交；submit 收到 not_started 时会补调 start 再重试一次。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from arena.platform.base import PlatformClient, PlatformError, PlatformHTTPError, SubmitResult


class _ProxyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], proxy: PlatformProxyServer) -> None:
        self.proxy = proxy
        super().__init__(address, _ProxyHandler)


class _ProxyHandler(BaseHTTPRequestHandler):
    server: _ProxyHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise ValueError("body must be an object")
        return payload

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "unknown endpoint"})

    def do_POST(self) -> None:
        proxy = self.server.proxy
        path = self.path.split("?", 1)[0].rstrip("/")
        try:
            body = self._read_json()
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
            return
        try:
            if path == "/submit":
                challenge = str(body.get("challenge") or "")
                flag = str(body.get("flag") or "")
                if not challenge or not flag:
                    self._send(400, {"error": "challenge and flag are required"})
                    return
                self._send(200, proxy.submit(challenge, flag))
                return
            if path == "/start":
                challenge = str(body.get("challenge") or "")
                if not challenge:
                    self._send(400, {"error": "challenge is required"})
                    return
                self._send(200, {"ok": True, "result": proxy.start_env(challenge)})
                return
            self._send(404, {"error": "unknown endpoint"})
        except PlatformError as exc:
            self._send(502, {"error": str(exc)[:300]})


class PlatformProxyServer:
    """本地 HTTP 代理：POST /submit 提交 flag、POST /start 启动环境、GET /health 健康检查。"""

    def __init__(
        self,
        platform: PlatformClient,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.platform = platform
        self._on_event = on_event
        self._server = _ProxyHTTPServer((host, port), self)
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> str:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _event(self, name: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(name, payload)

    def submit(self, challenge: str, flag: str, *, _retry: bool = True) -> dict[str, Any]:
        """代提交 flag；遇到平台 not_started 时自动启动环境并重试一次，结果写 submit 事件。"""
        try:
            result = self.platform.submit_flag(challenge, flag)
        except PlatformError as exc:
            if _retry and "not_started" in str(exc).lower():
                self.platform.start_env(challenge)
                return self.submit(challenge, flag, _retry=False)
            raise
        self._event(
            "submit",
            {"code": challenge, "correct": result.correct, "is_completed": result.is_completed},
        )
        return result.to_dict()

    def start_env(self, challenge: str) -> dict[str, Any]:
        """启动环境并记录 env_start_by_solver 事件。"""
        result = self.platform.start_env(challenge)
        self._event("env_start_by_solver", {"code": challenge})
        return result


class SubmitProxyClient:
    """Solver-side client for the runner's platform proxy (no platform token needed)."""

    def __init__(self, base_url: str, timeout_s: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST JSON 到本地代理；非 2xx 转 PlatformHTTPError 并保留错误文本。"""
        request = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")[:300]
            raise PlatformHTTPError(exc.code, message) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PlatformError(f"platform proxy unreachable: {exc}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PlatformError("invalid JSON from platform proxy") from exc
        if not isinstance(data, dict):
            raise PlatformError("invalid response from platform proxy")
        return data

    def submit_flag(self, code: str, flag: str) -> SubmitResult:
        return SubmitResult.from_payload(self._post("/submit", {"challenge": code, "flag": flag}))

    def start_env(self, code: str) -> dict[str, Any]:
        return self._post("/start", {"challenge": code})
