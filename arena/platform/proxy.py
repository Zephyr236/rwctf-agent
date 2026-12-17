"""Runner 侧平台代理：solver 只访问本机代理提交 flag / 查询完成状态，不接触平台 token（INV-8）。

在线环境的启停只由 Dispatcher 经 runner 直接调用平台 API；代理不向 solver 暴露启动环境接口。
唯一例外：离线题（无在线容器）平台同样要求 submit 前先 start，代理在收到 not_started 时仅对离线题补一次
平台 start 后重试（不占在线环境并发名额）。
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
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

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
            if path == "/status":
                challenge = str(body.get("challenge") or "")
                if not challenge:
                    self._send(400, {"error": "challenge is required"})
                    return
                self._send(200, {"code": challenge, "is_completed": proxy.challenge_completed(challenge)})
                return
            if path == "/target":
                challenge = str(body.get("challenge") or "")
                if not challenge:
                    self._send(400, {"error": "challenge is required"})
                    return
                self._send(200, proxy.target_info(challenge))
                return
            self._send(404, {"error": "unknown endpoint"})
        except PlatformError as exc:
            self._send(502, {"error": str(exc)[:300]})


class PlatformProxyServer:
    """本地 HTTP 代理：/submit 提交 flag、/status 完成状态、/target 目标地址、/health 健康检查。"""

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

    def _offline_meta(self, challenge: str) -> Any:
        lister = getattr(self.platform, "list_challenges", None)
        if not callable(lister):
            return None
        try:
            for meta in lister():
                if meta.code == challenge:
                    return meta
        except Exception:
            return None
        return None

    def submit(self, challenge: str, flag: str) -> dict[str, Any]:
        """代提交 flag 并记录 submit 事件。

        平台要求 submit 前先 start；若离线题（无在线容器）收到 not_started，代理补一次平台 start 后重试；
        在线题的环境只由 Dispatcher 控制，不在此补启动（直接把错误返回 solver）。
        """
        try:
            result = self.platform.submit_flag(challenge, flag)
        except PlatformError as exc:
            if "not_started" not in str(exc).lower():
                raise
            meta = self._offline_meta(challenge)
            if meta is None or getattr(meta, "online", True):
                raise
            self.platform.start_env(challenge)
            result = self.platform.submit_flag(challenge, flag)
        self._event(
            "submit",
            {"code": challenge, "correct": result.correct, "is_completed": result.is_completed},
        )
        return result.to_dict()

    def challenge_completed(self, challenge: str) -> bool:
        """向平台确认题目是否已完成；供 solver 完成工具做前置校验。"""
        checker = getattr(self.platform, "challenge_completed", None)
        if callable(checker):
            return bool(checker(challenge))
        for meta in self.platform.list_challenges():
            if meta.code == challenge:
                return bool(meta.is_completed)
        return False

    def target_info(self, challenge: str) -> dict[str, Any]:
        """查询平台当前题目状态与目标地址（solver 通过 /target 获取在线靶机 container_addr）。"""
        lister = getattr(self.platform, "list_challenges", None)
        if callable(lister):
            for meta in lister():
                if meta.code == challenge:
                    return {
                        "code": challenge,
                        "online": bool(meta.online),
                        "container_status": meta.container_status,
                        "container_addr": list(meta.container_addr),
                        "is_completed": bool(meta.is_completed),
                    }
        return {
            "code": challenge,
            "online": False,
            "container_status": "",
            "container_addr": [],
            "is_completed": False,
        }


class SubmitProxyClient:
    """solver 侧代理客户端：提交 flag、查询完成状态；不持有平台 token，也不能启停环境。"""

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

    def challenge_completed(self, code: str) -> bool:
        data = self._post("/status", {"challenge": code})
        return bool(data.get("is_completed"))

    def target_info(self, code: str) -> dict[str, Any]:
        """查询当前目标地址/容器状态；地址可能随环境重启变化，需要时重新调用。"""
        return self._post("/target", {"challenge": code})
