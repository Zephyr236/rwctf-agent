"""HTTP client for the local Challenge Graph service."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from arena.graph.store import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    GraphError,
    NotFoundError,
)


def _raise_for(status: int, message: str) -> None:
    mapping = {400: BadRequestError, 403: ForbiddenError, 404: NotFoundError, 409: ConflictError}
    error_cls = mapping.get(status)
    if error_cls is None:
        raise GraphError(message or f"graph request failed with status {status}")
    raise error_cls(message)


class GraphClient:
    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None, *, raw: bool = False) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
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
        return self._request("GET", "/health")

    def settings(self) -> dict[str, Any]:
        return self._request("GET", "/settings")

    def create_project(
        self,
        project_id: str,
        title: str,
        origin: str,
        goal: str,
        *,
        bootstrap_enabled: bool = True,
        hints: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": project_id,
            "title": title,
            "origin": origin,
            "goal": goal,
            "bootstrap_enabled": bootstrap_enabled,
        }
        if hints:
            body["hints"] = hints
        return self._request("POST", "/projects", body)

    def list_projects(self) -> list[dict[str, Any]]:
        return self._request("GET", "/projects")

    def get_project(self, project_id: str) -> dict[str, Any]:
        return self._request("GET", f"/projects/{project_id}")

    def export(self, project_id: str, fmt: str = "yaml") -> Any:
        if fmt == "yaml":
            return self._request("GET", f"/projects/{project_id}/export?format=yaml", raw=True)
        return self._request("GET", f"/projects/{project_id}/export?format=json")

    def add_hint(self, project_id: str, content: str, creator: str) -> dict[str, Any]:
        return self._request("POST", f"/projects/{project_id}/hints", {"content": content, "creator": creator})

    def create_intent(
        self, project_id: str, from_ids: list[str], description: str, creator: str, worker: str | None = None
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/projects/{project_id}/intents",
            {"from": from_ids, "description": description, "creator": creator, "worker": worker},
        )

    def heartbeat_intent(self, project_id: str, intent_id: str, worker: str) -> dict[str, Any]:
        return self._request("POST", f"/projects/{project_id}/intents/{intent_id}/heartbeat", {"worker": worker})

    def release_intent(self, project_id: str, intent_id: str, worker: str) -> dict[str, Any]:
        return self._request("POST", f"/projects/{project_id}/intents/{intent_id}/release", {"worker": worker})

    def conclude_intent(self, project_id: str, intent_id: str, worker: str, description: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/projects/{project_id}/intents/{intent_id}/conclude",
            {"worker": worker, "description": description},
        )

    def claim_reason(self, project_id: str, worker: str, trigger: str) -> dict[str, Any]:
        return self._request("POST", f"/projects/{project_id}/reason/claim", {"worker": worker, "trigger": trigger})

    def heartbeat_reason(self, project_id: str, worker: str) -> dict[str, Any]:
        return self._request("POST", f"/projects/{project_id}/reason/heartbeat", {"worker": worker})

    def release_reason(self, project_id: str, worker: str) -> dict[str, Any]:
        return self._request("POST", f"/projects/{project_id}/reason/release", {"worker": worker})

    def complete_project(self, project_id: str, from_ids: list[str], description: str, worker: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/projects/{project_id}/complete",
            {"from": from_ids, "description": description, "worker": worker},
        )

    def reopen_project(self, project_id: str, description: str, creator: str) -> dict[str, Any]:
        return self._request("POST", f"/projects/{project_id}/reopen", {"description": description, "creator": creator})
