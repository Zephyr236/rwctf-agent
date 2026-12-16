"""本地 Challenge Graph HTTP 服务（绑定 127.0.0.1 随机端口），提供图读写与 YAML/JSON 导出。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from arena.graph.export import to_yaml
from arena.graph.store import BadRequestError, GraphError, GraphStore


class _GraphHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], store: GraphStore) -> None:
        self.store = store
        super().__init__(server_address, _GraphHandler)


class _GraphHandler(BaseHTTPRequestHandler):
    server: _GraphHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, status: int, data: Any) -> None:
        if isinstance(data, bytes):
            body, content_type = data, "application/octet-stream"
        elif isinstance(data, str):
            body, content_type = data.encode("utf-8"), "text/yaml; charset=utf-8"
        else:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BadRequestError("invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise BadRequestError("JSON body must be an object")
        return payload

    def _handle_error(self, exc: GraphError) -> None:
        self._send(exc.status, {"error": exc.message})

    def do_GET(self) -> None:
        try:
            self._dispatch_get()
        except GraphError as exc:
            self._handle_error(exc)

    def do_POST(self) -> None:
        try:
            self._dispatch_post()
        except GraphError as exc:
            self._handle_error(exc)

    def _dispatch_get(self) -> None:
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        store = self.server.store
        if parts == ["health"]:
            self._send(200, {"status": "ok"})
            return
        if parts == ["settings"]:
            self._send(200, store.settings())
            return
        if parts == ["projects"]:
            self._send(200, store.list_projects())
            return
        if len(parts) == 2 and parts[0] == "projects":
            self._send(200, store.get_project(parts[1]).to_dict())
            return
        if len(parts) == 3 and parts[0] == "projects" and parts[2] == "export":
            query = parse_qs(parsed.query)
            fmt = (query.get("format") or ["json"])[0]
            data = store.export_dict(parts[1])
            if fmt == "yaml":
                self._send(200, to_yaml(data))
            else:
                self._send(200, data)
            return
        raise BadRequestError("unknown endpoint")

    def _dispatch_post(self) -> None:
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        store = self.server.store
        body = self._read_json()
        if parts == ["projects"]:
            project_id = body.get("id") or body.get("project_id")
            detail = store.create_project(
                project_id,
                body.get("title"),
                body.get("origin"),
                body.get("goal"),
                bootstrap_enabled=bool(body.get("bootstrap_enabled", True)),
            )
            self._send(200, detail.to_dict())
            return
        if len(parts) >= 3 and parts[0] == "projects":
            project_id, action = parts[1], parts[2]
            self._dispatch_project_action(store, project_id, action, parts[3:], body)
            return
        raise BadRequestError("unknown endpoint")

    def _dispatch_project_action(
        self, store: GraphStore, project_id: str, action: str, rest: list[str], body: dict[str, Any]
    ) -> None:
        if action == "hints" and not rest:
            hint = store.add_hint(project_id, body.get("content"), body.get("creator"))
            self._send(200, hint.to_dict())
            return
        if action == "intents" and not rest:
            intent = store.create_intent(
                project_id, body.get("from"), body.get("description"), body.get("creator"), body.get("worker")
            )
            self._send(200, intent.to_dict())
            return
        if action == "complete" and not rest:
            result = store.complete_project(project_id, body.get("from"), body.get("description"), body.get("worker"))
            self._send(200, result)
            return
        if action == "reopen" and not rest:
            result = store.reopen_project(project_id, body.get("description"), body.get("creator"))
            self._send(200, result)
            return
        if action == "reason" and len(rest) == 1:
            if rest[0] == "claim":
                self._send(200, store.claim_reason(project_id, body.get("worker"), body.get("trigger")).to_dict())
            elif rest[0] == "heartbeat":
                self._send(200, store.heartbeat_reason(project_id, body.get("worker")).to_dict())
            elif rest[0] == "release":
                self._send(200, store.release_reason(project_id, body.get("worker")).to_dict())
            else:
                raise BadRequestError("unknown reason action")
            return
        if action == "intents" and len(rest) == 2:
            intent_id, verb = rest
            if verb == "heartbeat":
                self._send(200, store.heartbeat_intent(project_id, intent_id, body.get("worker")).to_dict())
            elif verb == "release":
                self._send(200, store.release_intent(project_id, intent_id, body.get("worker")).to_dict())
            elif verb == "conclude":
                fact, intent = store.conclude_intent(project_id, intent_id, body.get("worker"), body.get("description"))
                self._send(200, {"fact": fact.to_dict(), "intent": intent.to_dict()})
            else:
                raise BadRequestError("unknown intent action")
            return
        raise BadRequestError("unknown endpoint")


class GraphServer:
    """线程化 HTTP 服务包装 GraphStore；start() 返回 base_url，stop() 关闭监听。"""

    def __init__(self, store: GraphStore, host: str = "127.0.0.1", port: int = 0) -> None:
        self.store = store
        self.host = host
        self._server = _GraphHTTPServer((host, port), store)
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> str:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
