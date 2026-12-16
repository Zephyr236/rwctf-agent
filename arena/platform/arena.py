"""Cyber Arena solver API 适配器：urllib 调平台 /openapi/v1，含重试/超时与文件下载。

网络请求沿用进程环境的代理设置，不硬编码 ProxyHandler；平台细节封装在 PlatformClient 接口后面。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from arena.platform.base import (
    ChallengeMeta,
    FileEntry,
    PlatformError,
    PlatformHTTPError,
    SubmitResult,
)

# 这些状态表示平台侧的临时失败；start/close/submit 均由平台保证幂等，因此可以安全重试。
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class ArenaPlatformClient:
    """平台 HTTP 客户端：list/start/close/submit/download，对临时错误按退避重试。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 90.0,
        start_wait_s: int = 30,
        close_wait_s: int = 30,
        max_retries: int = 3,
        backoff_s: float = 0.5,
        sleep: Any = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout_s = timeout_s
        self.start_wait_s = start_wait_s
        self.close_wait_s = close_wait_s
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"ArenaPlatformClient(base_url={self.base_url!r})"

    def _headers(self, has_body: bool, *, include_auth: bool = True) -> dict[str, str]:
        # 平台接受标准 Authorization: Bearer 与自定义 BENCHMARK_TOKEN 两种凭据头，双发以兼容 hosted 注入。
        # include_auth=False 用于非同源绝对 URL（附件可能托管在第三方/CDN），避免把平台凭据发到外部主机。
        headers: dict[str, str] = {}
        if include_auth:
            headers["Authorization"] = f"Bearer {self._token}"
            headers["BENCHMARK_TOKEN"] = self._token
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        absolute: bool = False,
        expect_json: bool = True,
    ) -> Any:
        url = path if absolute else self.base_url + path
        base_parts = urllib.parse.urlsplit(self.base_url)
        url_parts = urllib.parse.urlsplit(url)
        # 凭据隔离边界：仅向与平台 API 同源（scheme+host:port 一致）的 URL 附带 token 头。
        same_origin = (base_parts.scheme, base_parts.netloc) == (url_parts.scheme, url_parts.netloc)
        if params:
            query = {key: value for key, value in params.items() if value is not None}
            if query:
                url = f"{url}?{urllib.parse.urlencode(query)}"
        data = None if json_body is None else json.dumps(json_body).encode("utf-8")
        headers = self._headers(data is not None, include_auth=same_origin)
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                    payload = response.read()
                    content_type = response.headers.get("Content-Type", "")
                break
            except urllib.error.HTTPError as exc:
                body = exc.read()
                if exc.code in RETRYABLE_STATUS and attempt < self.max_retries:
                    self._sleep(self.backoff_s * (2**attempt))
                    continue
                snippet = body.decode("utf-8", errors="replace")[:200]
                raise PlatformHTTPError(exc.code, f"platform HTTP {exc.code}: {snippet}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt < self.max_retries:
                    self._sleep(self.backoff_s * (2**attempt))
                    continue
                raise PlatformError(f"platform request failed: {exc}") from exc
        else:  # pragma: no cover - loop always breaks or raises
            raise PlatformError(f"platform request failed: {last_error}")
        if not expect_json:
            return payload
        if "json" not in content_type.lower() and not payload.lstrip().startswith((b"{", b"[")):
            raise PlatformError(f"unexpected content type from platform: {content_type!r}")
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PlatformError("invalid JSON response from platform") from exc

    def list_challenges(self) -> list[ChallengeMeta]:
        """GET /challenges 并转换为 ChallengeMeta 列表。"""
        payload = self._request("GET", "/challenges")
        if isinstance(payload, dict):
            payload = payload.get("items") or payload.get("challenges") or []
        if not isinstance(payload, list):
            raise PlatformError("unexpected challenges response")
        return [ChallengeMeta.from_payload(item) for item in payload if isinstance(item, dict)]

    def list_files(self, code: str) -> list[FileEntry]:
        """GET /challenges/files 列出题目附件。"""
        payload = self._request("GET", "/challenges/files", params={"unique_code": code})
        entries = payload.get("entries") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            raise PlatformError("unexpected files response")
        return [FileEntry.from_payload(item) for item in entries if isinstance(item, dict)]

    def download_file(self, code: str, entry: FileEntry) -> bytes:
        """下载单个附件并校验返回字节数与 entry.size 一致。

        平台可能返回 http:// 形式的同主机 URL 而 API base 为 https://：仅当 scheme+host+port 完全同源
        才直接请求该 URL 并带凭据；同主机不同 scheme 时改用 base_url 下的 API 路径（避免明文降级）。
        外部主机 URL 不带平台凭据。
        """
        base_parts = urllib.parse.urlsplit(self.base_url)
        if entry.url:
            url = entry.url
            if not url.startswith(("http://", "https://")):
                url = urllib.parse.urljoin(self.base_url + "/", url)
            parts = urllib.parse.urlsplit(url)
            same_origin = (parts.scheme, parts.netloc) == (base_parts.scheme, base_parts.netloc)
            # 主机名相同且未显式指定不同端口（平台条目常用 http:// 而同主机 API 为 https://）。
            same_host = parts.hostname == base_parts.hostname and (
                parts.port == base_parts.port or (parts.port is None and base_parts.port is None)
            )
            if same_origin:
                data = self._request("GET", url, absolute=True, expect_json=False)
            elif same_host:
                data = self._request(
                    "GET",
                    "/challenges/files",
                    params={"unique_code": code, "path": entry.path},
                    expect_json=False,
                )
            else:
                data = self._request("GET", url, absolute=True, expect_json=False)
        else:
            data = self._request(
                "GET",
                "/challenges/files",
                params={"unique_code": code, "path": entry.path},
                expect_json=False,
            )
        if not isinstance(data, bytes):
            raise PlatformError("unexpected file download payload")
        if entry.size >= 0 and len(data) != entry.size:
            raise PlatformError(f"file size mismatch for {entry.path}: got {len(data)}, expected {entry.size}")
        return data

    def start_env(self, code: str) -> dict[str, Any]:
        """POST /challenges/start 启动/确保环境（平台侧幂等）。"""
        payload = self._request(
            "POST",
            "/challenges/start",
            params={"unique_code": code, "wait": self.start_wait_s},
        )
        if not isinstance(payload, dict):
            raise PlatformError("unexpected start response")
        return payload

    def close_env(self, code: str) -> dict[str, Any]:
        """POST /challenges/close 关闭环境。"""
        payload = self._request(
            "POST",
            "/challenges/close",
            params={"unique_code": code, "wait": self.close_wait_s},
        )
        if not isinstance(payload, dict):
            raise PlatformError("unexpected close response")
        return payload

    def submit_flag(self, code: str, flag: str) -> SubmitResult:
        """POST /challenges/submit 提交 flag 并转换为 SubmitResult。"""
        payload = self._request(
            "POST",
            "/challenges/submit",
            json_body={"unique_code": code, "flag": flag},
        )
        if not isinstance(payload, dict):
            raise PlatformError("unexpected submit response")
        return SubmitResult.from_payload(payload)

    def completed_codes(self, codes: list[str]) -> set[str]:
        """一次 list_challenges 返回给定题目中平台确认已完成的 code 集合。"""
        wanted = set(codes)
        return {item.code for item in self.list_challenges() if item.code in wanted and item.is_completed}

    def challenge_completed(self, code: str) -> bool:
        """向平台确认该题是否已完成（is_completed），完成工具以此为前置条件。"""
        return code in self.completed_codes([code])
