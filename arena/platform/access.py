"""Helpers for attempt access credentials and proxy environment injection."""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def load_access_file(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read access file: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("access file must contain a JSON object")
    return data


def proxy_env_from_access(access: Mapping[str, Any]) -> dict[str, str]:
    endpoint = str(access.get("socks5Endpoint") or "").strip()
    if not endpoint:
        return {}
    username = str(access.get("socks5Username") or "")
    password = str(access.get("socks5Password") or "")
    auth = ""
    if username or password:
        user = urllib.parse.quote(username, safe="")
        pwd = urllib.parse.quote(password, safe="")
        auth = f"{user}:{pwd}@"
    proxy = f"socks5h://{auth}{endpoint}"
    no_proxy = "127.0.0.1,localhost"
    return {
        "ALL_PROXY": proxy,
        "all_proxy": proxy,
        "HTTP_PROXY": proxy,
        "http_proxy": proxy,
        "HTTPS_PROXY": proxy,
        "https_proxy": proxy,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }
