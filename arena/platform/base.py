"""平台无关的数据模型与 PlatformClient 协议（切换比赛平台只需实现该协议/适配器）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


class PlatformError(Exception):
    """Raised when a platform call fails."""


class PlatformHTTPError(PlatformError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_addrs(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    result: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            result.append(item.strip())
        elif isinstance(item, dict):
            for key in ("addr", "address", "endpoint", "host"):
                candidate = item.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    result.append(candidate.strip())
                    break
    return tuple(result)


def _normalize_tags(value: Any) -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(str(item).strip() for item in value if str(item).strip())
    if isinstance(value, str) and value.strip():
        return tuple(part.strip() for part in value.split(",") if part.strip())
    return ()


@dataclass(frozen=True)
class ChallengeMeta:
    """题目元数据：code/标题/描述/点数/是否在线/flag 数/环境地址/附件等。"""

    code: str
    title: str
    description: str = ""
    category: str = ""
    tags: tuple[str, ...] = ()
    online: bool = False
    points: float = 0.0
    flag_count: int = 0
    correct_flag_count: int = 0
    is_completed: bool = False
    container_addr: tuple[str, ...] = ()
    container_status: str = ""
    files_url: str = ""
    attachments: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ChallengeMeta:
        code = str(payload.get("unique_code") or payload.get("code") or payload.get("id") or "").strip()
        if not code:
            raise PlatformError("challenge payload has no unique_code")
        tags = _normalize_tags(payload.get("tags"))
        addrs = _normalize_addrs(payload.get("container_addr"))
        online = (
            "online" in {tag.lower() for tag in tags}
            or payload.get("online") is True
            or bool(payload.get("data_plane"))
        )
        return cls(
            code=code,
            title=str(payload.get("title") or payload.get("name") or code),
            description=str(payload.get("description") or ""),
            category=str(payload.get("category") or ""),
            tags=tags,
            online=online,
            points=_as_float(payload.get("points"), _as_float(payload.get("total_score"), 0.0)),
            flag_count=_as_int(payload.get("flag_count")),
            correct_flag_count=_as_int(payload.get("correct_flag_count")),
            is_completed=bool(payload.get("is_completed")),
            container_addr=addrs,
            container_status=str(payload.get("container_status") or ""),
            files_url=str(payload.get("files_url") or ""),
            attachments=_normalize_tags(payload.get("attachments")),
            raw=payload,
        )

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "title": self.title,
            "category": self.category,
            "tags": list(self.tags),
            "online": self.online,
            "points": self.points,
            "flag_count": self.flag_count,
            "correct_flag_count": self.correct_flag_count,
            "is_completed": self.is_completed,
            "container_addr": list(self.container_addr),
        }


@dataclass(frozen=True)
class FileEntry:
    """附件条目（相对路径、大小、下载地址）。"""

    name: str
    path: str
    size: int
    type: str = ""
    url: str = ""

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> FileEntry:
        path = str(payload.get("path") or payload.get("name") or "").strip()
        if not path:
            raise PlatformError("file entry has no path")
        name = str(payload.get("name") or path.rsplit("/", 1)[-1])
        return cls(
            name=name,
            path=path,
            size=_as_int(payload.get("size"), -1),
            type=str(payload.get("type") or ""),
            url=str(payload.get("url") or ""),
        )


@dataclass(frozen=True)
class SubmitResult:
    """提交结果（是否正确、是否已完成、平台原始字段）。"""

    correct: bool
    message: str = ""
    is_completed: bool = False
    correct_flag_count: int = 0
    total_flag_count: int = 0
    awarded: float = 0.0
    verdict: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> SubmitResult:
        return cls(
            correct=bool(payload.get("correct")),
            message=str(payload.get("message") or ""),
            is_completed=bool(payload.get("is_completed")),
            correct_flag_count=_as_int(payload.get("correct_flag_count")),
            total_flag_count=_as_int(payload.get("total_flag_count")),
            awarded=_as_float(payload.get("awarded")),
            verdict=str(payload.get("verdict") or ""),
            raw=payload,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "correct": self.correct,
            "message": self.message,
            "is_completed": self.is_completed,
            "correct_flag_count": self.correct_flag_count,
            "total_flag_count": self.total_flag_count,
            "awarded": self.awarded,
            "verdict": self.verdict,
        }


class PlatformClient(Protocol):
    """平台适配器协议：列题/文件下载/环境启停/提交 flag。"""

    def list_challenges(self) -> list[ChallengeMeta]: ...

    def list_files(self, code: str) -> list[FileEntry]: ...

    def download_file(self, code: str, entry: FileEntry) -> bytes: ...

    def start_env(self, code: str) -> dict[str, Any]: ...

    def close_env(self, code: str) -> dict[str, Any]: ...

    def submit_flag(self, code: str, flag: str) -> SubmitResult: ...
