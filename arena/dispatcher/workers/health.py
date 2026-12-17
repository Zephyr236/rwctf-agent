"""Worker 健康检查结果与本地网关 HTTP 探活。"""

from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import dataclass


@dataclass(slots=True)
class HealthResult:
    """健康检查结果：ok 表示模型配置可用，status 为 HTTP 状态码（0 表示连接失败）。"""

    ok: bool
    status: int = 0
    detail: str = ""


def gateway_health_url(gateway_url: str) -> str:
    """从 OpenAI 兼容 base url（.../v1）推导本地网关 /health 地址。"""
    base = gateway_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base + "/health"


def http_ping_health(gateway_url: str, timeout: float) -> HealthResult:
    """GET 本地网关 /health；2xx 视为健康。"""
    url = gateway_health_url(gateway_url)
    # 本地网关 health 探测必须显式绕过环境代理（进程可能注入了指向平台 SOCKS5 的代理变量）。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            return HealthResult(
                ok=200 <= status < 300, status=status, detail="" if 200 <= status < 300 else "unhealthy"
            )
    except urllib.error.HTTPError as exc:
        return HealthResult(ok=False, status=int(exc.code), detail=f"http {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return HealthResult(ok=False, status=0, detail=str(exc)[:200])
