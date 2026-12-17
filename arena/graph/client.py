"""本地 Challenge Graph HTTP 客户端：封装请求并把状态码映射为 GraphError 子类。

网络请求沿用进程环境代理设置；本地地址由 runner 的 NO_PROXY 保证不被代理接管。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from arena.graph.store import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    GraphError,
    NotFoundError,
)


@dataclass(slots=True)
class ApiResult:
    """协议写操作结果（保留 HTTP 状态码，供 403/409 等竞态分支判断）。"""

    status_code: int
    data: Any | None = None
    text: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300


def _raise_for(status: int, message: str) -> None:
    """按 HTTP 状态码抛出 BadRequest/Forbidden/NotFound/Conflict/GraphError。"""
    mapping = {400: BadRequestError, 403: ForbiddenError, 404: NotFoundError, 409: ConflictError}
    error_cls = mapping.get(status)
    if error_cls is None:
        raise GraphError(message or f"graph request failed with status {status}")
    raise error_cls(message)


class GraphClient:
    """与本地 GraphServer 通信的客户端，方法语义与 GraphStore 一一对应。"""

    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None, *, raw: bool = False) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            message = ""
            try:
                message = json.loads(exc.read().decode("utf-8")).get("error", "")
            except (ValueError, UnicodeDecodeError):
                message = ""
            _raise_for(exc.code, message or f"graph request failed with status {exc.code}")
            raise  # pragma: no cover
        except urllib.error.URLError as exc:
            raise GraphError(f"cannot reach graph service: {exc.reason}") from exc
        if raw:
            return payload.decode("utf-8")
        return json.loads(payload.decode("utf-8"))

    def health(self) -> dict[str, Any]:
        """检查本地图服务健康状态；服务不可达或异常时抛出 GraphError。"""
        return self._request("GET", "/health")

    def settings(self) -> dict[str, Any]:
        """读取服务端的租约超时配置（intent_timeout/reason_timeout）。"""
        return self._request("GET", "/settings")

    def create_project(
        self,
        project_id: str,
        title: str,
        origin: str,
        goal: str,
        *,
        bootstrap_enabled: bool = True,
    ) -> dict[str, Any]:
        """POST /projects 创建项目（标题、origin、goal、是否启用 bootstrap）。"""
        body: dict[str, Any] = {
            "id": project_id,
            "title": title,
            "origin": origin,
            "goal": goal,
            "bootstrap_enabled": bootstrap_enabled,
        }
        return self._request("POST", "/projects", body)

    def list_projects(self) -> list[dict[str, Any]]:
        """列出所有项目摘要（状态、计数与租约信息）。"""
        return self._request("GET", "/projects")

    def get_project(self, project_id: str) -> dict[str, Any]:
        """按项目 id 读取完整详情；不存在时抛出 NotFoundError。"""
        return self._request("GET", f"/projects/{project_id}")

    def export(self, project_id: str, fmt: str = "yaml") -> Any:
        """GET /export 导出 yaml 文本或 json 字典。"""
        if fmt == "yaml":
            return self._request("GET", f"/projects/{project_id}/export?format=yaml", raw=True)
        return self._request("GET", f"/projects/{project_id}/export?format=json")

    def add_hint(self, project_id: str, content: str, creator: str) -> dict[str, Any]:
        """向指定项目追加一条只读提示（content/creator 必填）。"""
        return self._request("POST", f"/projects/{project_id}/hints", {"content": content, "creator": creator})

    def create_intent(
        self, project_id: str, from_ids: list[str], description: str, creator: str, worker: str | None = None
    ) -> dict[str, Any]:
        """POST /intents 声明 Intent：from_ids 映射为超边来源，worker 非空时直接认领。"""
        return self._request(
            "POST",
            f"/projects/{project_id}/intents",
            {"from": from_ids, "description": description, "creator": creator, "worker": worker},
        )

    def heartbeat_intent(self, project_id: str, intent_id: str, worker: str) -> dict[str, Any]:
        """POST heartbeat 认领或续租 Intent。"""
        return self._request("POST", f"/projects/{project_id}/intents/{intent_id}/heartbeat", {"worker": worker})

    def release_intent(self, project_id: str, intent_id: str, worker: str) -> dict[str, Any]:
        """POST release 释放 Intent 认领。"""
        return self._request("POST", f"/projects/{project_id}/intents/{intent_id}/release", {"worker": worker})

    def conclude_intent(self, project_id: str, intent_id: str, worker: str, description: str) -> dict[str, Any]:
        """POST conclude 结论 Intent 并追加 Fact。"""
        return self._request(
            "POST",
            f"/projects/{project_id}/intents/{intent_id}/conclude",
            {"worker": worker, "description": description},
        )

    def claim_reason(self, project_id: str, worker: str, trigger: str) -> dict[str, Any]:
        """POST reason/claim 抢占项目级 reason 租约。"""
        return self._request("POST", f"/projects/{project_id}/reason/claim", {"worker": worker, "trigger": trigger})

    def heartbeat_reason(self, project_id: str, worker: str) -> dict[str, Any]:
        """POST reason/heartbeat 续租 reason 租约。"""
        return self._request("POST", f"/projects/{project_id}/reason/heartbeat", {"worker": worker})

    def release_reason(self, project_id: str, worker: str) -> dict[str, Any]:
        """POST reason/release 释放 reason 租约。"""
        return self._request("POST", f"/projects/{project_id}/reason/release", {"worker": worker})

    def complete_project(self, project_id: str, from_ids: list[str], description: str, worker: str) -> dict[str, Any]:
        """POST complete 写入 goal 完成边并把项目置为 completed。"""
        return self._request(
            "POST",
            f"/projects/{project_id}/complete",
            {"from": from_ids, "description": description, "worker": worker},
        )

    def reopen_project(self, project_id: str, description: str, creator: str) -> dict[str, Any]:
        """POST reopen 重开已完成项目并追加外部反馈 Fact。"""
        return self._request("POST", f"/projects/{project_id}/reopen", {"description": description, "creator": creator})

    def api_request(self, method: str, path: str, body: dict[str, Any] | None = None) -> ApiResult:
        """发起协议写请求并返回 ApiResult；网络错误 status_code=0，不抛异常。"""
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
                status = int(response.status)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")[:300]
            return ApiResult(status_code=int(exc.code), data=None, text=text)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return ApiResult(status_code=0, data=None, text=str(exc)[:300])
        parsed: Any | None = None
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        return ApiResult(status_code=status, data=parsed, text=raw[:300])

    def heartbeat_api(self, project_id: str, intent_id: str, worker: str) -> ApiResult:
        return self.api_request("POST", f"/projects/{project_id}/intents/{intent_id}/heartbeat", {"worker": worker})

    def release_intent_api(self, project_id: str, intent_id: str, worker: str) -> ApiResult:
        return self.api_request("POST", f"/projects/{project_id}/intents/{intent_id}/release", {"worker": worker})

    def conclude_intent_api(self, project_id: str, intent_id: str, worker: str, description: str) -> ApiResult:
        return self.api_request(
            "POST",
            f"/projects/{project_id}/intents/{intent_id}/conclude",
            {"worker": worker, "description": description},
        )

    def claim_reason_api(self, project_id: str, worker: str, trigger: str) -> ApiResult:
        return self.api_request("POST", f"/projects/{project_id}/reason/claim", {"worker": worker, "trigger": trigger})

    def reason_heartbeat_api(self, project_id: str, worker: str) -> ApiResult:
        return self.api_request("POST", f"/projects/{project_id}/reason/heartbeat", {"worker": worker})

    def release_reason_api(self, project_id: str, worker: str) -> ApiResult:
        return self.api_request("POST", f"/projects/{project_id}/reason/release", {"worker": worker})

    def complete_project_api(self, project_id: str, from_ids: list[str], description: str, worker: str) -> ApiResult:
        return self.api_request(
            "POST",
            f"/projects/{project_id}/complete",
            {"from": from_ids, "description": description, "worker": worker},
        )

    def create_intent_api(self, project_id: str, from_ids: list[str], description: str, creator: str) -> ApiResult:
        return self.api_request(
            "POST",
            f"/projects/{project_id}/intents",
            {"from": from_ids, "description": description, "creator": creator, "worker": None},
        )

    def add_hint_api(self, project_id: str, content: str, creator: str) -> ApiResult:
        return self.api_request("POST", f"/projects/{project_id}/hints", {"content": content, "creator": creator})
