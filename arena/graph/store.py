"""SQLite 实现的 Challenge Graph 存储（Fact–Intent 协议）。

Fact 只追加不可改；Intent 可有多来源（超边）、通过 heartbeat 租约认领/续租、原子地 conclude 成新 Fact；
reason 租约按项目排他；项目完成/重开是显式状态转换。所有公开操作在 RLock 下串行执行。
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from arena.graph.models import Fact, Hint, Intent, ProjectDetail, ProjectMeta, ProjectReason

BOOTSTRAP_CREATOR = "dispatcher.bootstrap"
BOOTSTRAP_DESCRIPTION = "bootstrap"


class GraphError(Exception):
    status = 500

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class BadRequestError(GraphError):
    status = 400


class ForbiddenError(GraphError):
    status = 403


class NotFoundError(GraphError):
    status = 404


class ConflictError(GraphError):
    status = 409


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    bootstrap_enabled INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    reason_worker TEXT,
    reason_trigger TEXT,
    reason_started_at TEXT,
    reason_last_heartbeat_at TEXT
);
CREATE TABLE IF NOT EXISTS facts (
    project_id TEXT NOT NULL,
    id TEXT NOT NULL,
    description TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY (project_id, id)
);
CREATE TABLE IF NOT EXISTS intents (
    project_id TEXT NOT NULL,
    id TEXT NOT NULL,
    to_fact_id TEXT,
    description TEXT NOT NULL,
    creator TEXT NOT NULL,
    worker TEXT,
    last_heartbeat_at TEXT,
    created_at TEXT NOT NULL,
    concluded_at TEXT,
    PRIMARY KEY (project_id, id)
);
CREATE TABLE IF NOT EXISTS intent_sources (
    project_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    fact_id TEXT NOT NULL,
    ord INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS hints (
    project_id TEXT NOT NULL,
    id TEXT NOT NULL,
    content TEXT NOT NULL,
    creator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, id)
);
CREATE TABLE IF NOT EXISTS scoped_counters (
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    value INTEGER NOT NULL,
    PRIMARY KEY (project_id, kind)
);
"""


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BadRequestError(f"{name} must be a non-empty string")
    return value.strip()


def _text_list(values: Any, name: str) -> list[str]:
    if not isinstance(values, list):
        raise BadRequestError(f"{name} must be a non-empty list")
    if not values:
        raise BadRequestError(f"{name} must not be empty")
    result = [_text(item, name) for item in values]
    if "goal" in result:
        raise BadRequestError("goal cannot be used in from")
    return result


class GraphStore:
    """线程安全的 Fact–Intent 图存储；所有读写前先清理超时的 Intent/reason 租约。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        clock: Callable[[], float] = time.time,
        intent_timeout: float = 120.0,
        reason_timeout: float = 120.0,
    ) -> None:
        self.db_path = str(db_path)
        self._clock = clock
        self.intent_timeout = intent_timeout
        self.reason_timeout = reason_timeout
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self._secure_files()

    def _secure_files(self) -> None:
        """把 SQLite 数据库及其 WAL/SHM 文件收紧为仅 owner 可读写（solver 以独立 uid 运行）。"""
        if self.db_path == ":memory:":
            return
        for suffix in ("", "-wal", "-shm"):
            path = Path(self.db_path + suffix)
            if path.exists():
                with contextlib.suppress(OSError):
                    path.chmod(0o600)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _now(self) -> float:
        return float(self._clock())

    def _iso(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def _expire_locked(self, project_id: str | None = None) -> None:
        """释放 heartbeat 超过超时的 Intent/reason 租约；调用方需持锁。"""
        now = self._now()
        intent_cutoff = self._iso(now - self.intent_timeout)
        reason_cutoff = self._iso(now - self.reason_timeout)
        if project_id is None:
            self._conn.execute(
                "UPDATE intents SET worker = NULL WHERE to_fact_id IS NULL AND worker IS NOT NULL "
                "AND last_heartbeat_at IS NOT NULL AND last_heartbeat_at < ?",
                (intent_cutoff,),
            )
            self._conn.execute(
                "UPDATE projects SET reason_worker = NULL, reason_trigger = NULL, reason_started_at = NULL, "
                "reason_last_heartbeat_at = NULL WHERE reason_worker IS NOT NULL "
                "AND reason_last_heartbeat_at IS NOT NULL AND reason_last_heartbeat_at < ?",
                (reason_cutoff,),
            )
        else:
            self._conn.execute(
                "UPDATE intents SET worker = NULL WHERE project_id = ? AND to_fact_id IS NULL "
                "AND worker IS NOT NULL AND last_heartbeat_at IS NOT NULL AND last_heartbeat_at < ?",
                (project_id, intent_cutoff),
            )
            self._conn.execute(
                "UPDATE projects SET reason_worker = NULL, reason_trigger = NULL, reason_started_at = NULL, "
                "reason_last_heartbeat_at = NULL WHERE id = ? AND reason_worker IS NOT NULL "
                "AND reason_last_heartbeat_at IS NOT NULL AND reason_last_heartbeat_at < ?",
                (project_id, reason_cutoff),
            )
        self._conn.commit()

    def _next_id(self, project_id: str, kind: str, prefix: str) -> str:
        self._conn.execute(
            "INSERT OR IGNORE INTO scoped_counters(project_id, kind, value) VALUES (?, ?, 0)",
            (project_id, kind),
        )
        self._conn.execute(
            "UPDATE scoped_counters SET value = value + 1 WHERE project_id = ? AND kind = ?",
            (project_id, kind),
        )
        row = self._conn.execute(
            "SELECT value FROM scoped_counters WHERE project_id = ? AND kind = ?", (project_id, kind)
        ).fetchone()
        return f"{prefix}{int(row['value']):03d}"

    def _project_row(self, project_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"project {project_id!r} not found")
        return row

    def _require_active(self, project_id: str) -> sqlite3.Row:
        row = self._project_row(project_id)
        if row["status"] != "active":
            raise ForbiddenError(f"project is {row['status']}")
        return row

    def _meta_from_row(self, row: sqlite3.Row) -> ProjectMeta:
        reason = None
        if row["reason_worker"] is not None:
            reason = ProjectReason(
                worker=row["reason_worker"],
                trigger=row["reason_trigger"] or "",
                started_at=row["reason_started_at"] or "",
                last_heartbeat_at=row["reason_last_heartbeat_at"] or "",
            )
        return ProjectMeta(
            id=row["id"],
            title=row["title"],
            status=row["status"],
            bootstrap_enabled=bool(row["bootstrap_enabled"]),
            created_at=row["created_at"],
            reason=reason,
        )

    def _intent_from_row(self, row: sqlite3.Row, project_id: str) -> Intent:
        sources = self._conn.execute(
            "SELECT fact_id FROM intent_sources WHERE project_id = ? AND intent_id = ? ORDER BY ord",
            (project_id, row["id"]),
        ).fetchall()
        return Intent(
            id=row["id"],
            from_facts=tuple(item["fact_id"] for item in sources),
            to=row["to_fact_id"],
            description=row["description"],
            creator=row["creator"],
            worker=row["worker"],
            last_heartbeat_at=row["last_heartbeat_at"],
            created_at=row["created_at"],
            concluded_at=row["concluded_at"],
        )

    def _intent_row(self, project_id: str, intent_id: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM intents WHERE project_id = ? AND id = ?", (project_id, intent_id)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"intent {intent_id!r} not found")
        return row

    def _validate_facts_locked(self, project_id: str, from_ids: list[str]) -> None:
        placeholders = ",".join("?" for _ in from_ids)
        rows = self._conn.execute(
            f"SELECT id FROM facts WHERE project_id = ? AND id IN ({placeholders})",
            (project_id, *from_ids),
        ).fetchall()
        found = {row["id"] for row in rows}
        missing = [fid for fid in from_ids if fid not in found]
        if missing:
            raise NotFoundError(f"facts not found: {', '.join(missing)}")

    def create_project(
        self,
        project_id: str,
        title: str,
        origin: str,
        goal: str,
        *,
        bootstrap_enabled: bool = True,
    ) -> ProjectDetail:
        """创建项目：写入 origin/goal Fact，并在启用时创建指向 origin 的 bootstrap Intent。"""
        project_id = _text(project_id, "project_id")
        title = _text(title, "title")
        origin = _text(origin, "origin")
        goal = _text(goal, "goal")
        with self._lock:
            if self._conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone():
                raise ConflictError("project already exists")
            now_iso = self._iso(self._now())
            self._conn.execute(
                "INSERT INTO projects(id, title, status, bootstrap_enabled, created_at) VALUES (?, ?, ?, ?, ?)",
                (project_id, title, "active", int(bootstrap_enabled), now_iso),
            )
            self._conn.execute(
                "INSERT INTO facts(project_id, id, description, seq) VALUES (?, ?, ?, ?)",
                (project_id, "origin", origin, 1),
            )
            self._conn.execute(
                "INSERT INTO facts(project_id, id, description, seq) VALUES (?, ?, ?, ?)",
                (project_id, "goal", goal, 2),
            )
            if bootstrap_enabled:
                bootstrap_id = self._next_id(project_id, "intent", "i")
                self._conn.execute(
                    "INSERT INTO intents(project_id, id, to_fact_id, description, creator, worker, "
                    "last_heartbeat_at, created_at, concluded_at) VALUES (?, ?, NULL, ?, ?, NULL, NULL, ?, NULL)",
                    (project_id, bootstrap_id, BOOTSTRAP_DESCRIPTION, BOOTSTRAP_CREATOR, now_iso),
                )
                self._conn.execute(
                    "INSERT INTO intent_sources(project_id, intent_id, fact_id, ord) VALUES (?, ?, ?, 0)",
                    (project_id, bootstrap_id, "origin"),
                )
            self._conn.commit()
            return self._detail_locked(project_id)

    def _detail_locked(self, project_id: str) -> ProjectDetail:
        row = self._project_row(project_id)
        facts = tuple(
            Fact(id=item["id"], description=item["description"])
            for item in self._conn.execute(
                "SELECT id, description FROM facts WHERE project_id = ? ORDER BY seq", (project_id,)
            ).fetchall()
        )
        intents = tuple(
            self._intent_from_row(item, project_id)
            for item in self._conn.execute(
                "SELECT * FROM intents WHERE project_id = ? ORDER BY created_at, id", (project_id,)
            ).fetchall()
        )
        hints = tuple(
            Hint(id=item["id"], content=item["content"], creator=item["creator"], created_at=item["created_at"])
            for item in self._conn.execute(
                "SELECT * FROM hints WHERE project_id = ? ORDER BY created_at, id", (project_id,)
            ).fetchall()
        )
        return ProjectDetail(project=self._meta_from_row(row), facts=facts, intents=intents, hints=hints)

    def get_project(self, project_id: str) -> ProjectDetail:
        """返回项目详情（facts、intents、hints、项目元数据）。"""
        with self._lock:
            self._expire_locked(project_id)
            return self._detail_locked(project_id)

    def list_projects(self) -> list[dict[str, Any]]:
        """列出所有项目摘要（状态、计数、reason 租约信息）。"""
        with self._lock:
            self._expire_locked()
            rows = self._conn.execute("SELECT * FROM projects ORDER BY created_at, id").fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                pid = row["id"]
                facts = self._conn.execute("SELECT COUNT(*) AS n FROM facts WHERE project_id = ?", (pid,)).fetchone()
                intents = self._conn.execute(
                    "SELECT COUNT(*) AS total, "
                    "SUM(CASE WHEN to_fact_id IS NULL AND worker IS NOT NULL THEN 1 ELSE 0 END) AS working, "
                    "SUM(CASE WHEN to_fact_id IS NULL AND worker IS NULL THEN 1 ELSE 0 END) AS unclaimed "
                    "FROM intents WHERE project_id = ?",
                    (pid,),
                ).fetchone()
                hints = self._conn.execute("SELECT COUNT(*) AS n FROM hints WHERE project_id = ?", (pid,)).fetchone()
                summary = self._meta_from_row(row).to_dict()
                summary.update(
                    {
                        "fact_count": int(facts["n"]),
                        "intent_count": int(intents["total"] or 0),
                        "working_intent_count": int(intents["working"] or 0),
                        "unclaimed_intent_count": int(intents["unclaimed"] or 0),
                        "hint_count": int(hints["n"]),
                    }
                )
                result.append(summary)
            return result

    def add_hint(self, project_id: str, content: str, creator: str) -> Hint:
        """追加一条 Hint 并返回；Hint 只追加不修改。"""
        content = _text(content, "content")
        creator = _text(creator, "creator")
        with self._lock:
            self._expire_locked(project_id)
            self._project_row(project_id)
            self._conn.execute(
                "INSERT INTO hints(project_id, id, content, creator, created_at) VALUES (?, ?, ?, ?, ?)",
                (project_id, self._next_id(project_id, "hint", "h"), content, creator, self._iso(self._now())),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM hints WHERE project_id = ? ORDER BY rowid DESC LIMIT 1", (project_id,)
            ).fetchone()
            return Hint(id=row["id"], content=row["content"], creator=row["creator"], created_at=row["created_at"])

    def create_intent(
        self,
        project_id: str,
        from_ids: list[str],
        description: str,
        creator: str,
        worker: str | None = None,
    ) -> Intent:
        """声明新 Intent：from_ids 非空且只能是已有非 goal Fact；worker 必须为空或等于 creator。"""
        from_ids = _text_list(from_ids, "from")
        description = _text(description, "description")
        creator = _text(creator, "creator")
        if worker is not None:
            worker = _text(worker, "worker")
            if worker != creator:
                raise BadRequestError("worker must be null or equal to creator")
        with self._lock:
            self._expire_locked(project_id)
            self._require_active(project_id)
            self._validate_facts_locked(project_id, from_ids)
            if description == BOOTSTRAP_DESCRIPTION and creator == BOOTSTRAP_CREATOR:
                existing = self._conn.execute(
                    "SELECT 1 FROM intents WHERE project_id = ? AND description = ? AND creator = ?",
                    (project_id, BOOTSTRAP_DESCRIPTION, BOOTSTRAP_CREATOR),
                ).fetchone()
                if existing:
                    raise ConflictError("bootstrap intent already exists")
            now_iso = self._iso(self._now())
            intent_id = self._next_id(project_id, "intent", "i")
            self._conn.execute(
                "INSERT INTO intents(project_id, id, to_fact_id, description, creator, worker, "
                "last_heartbeat_at, created_at, concluded_at) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, NULL)",
                (project_id, intent_id, description, creator, worker, now_iso if worker else None, now_iso),
            )
            for ord_index, fact_id in enumerate(from_ids):
                self._conn.execute(
                    "INSERT INTO intent_sources(project_id, intent_id, fact_id, ord) VALUES (?, ?, ?, ?)",
                    (project_id, intent_id, fact_id, ord_index),
                )
            self._conn.commit()
            return self._intent_from_row(self._intent_row(project_id, intent_id), project_id)

    def heartbeat_intent(self, project_id: str, intent_id: str, worker: str) -> Intent:
        """认领或续租未结论 Intent；被他人占用抛 ConflictError，超时会先被释放。"""
        worker = _text(worker, "worker")
        with self._lock:
            self._expire_locked(project_id)
            self._require_active(project_id)
            row = self._intent_row(project_id, intent_id)
            if row["to_fact_id"] is not None:
                raise ConflictError("intent already concluded")
            if row["worker"] is not None and row["worker"] != worker:
                raise ConflictError(f"intent is currently claimed by {row['worker']}")
            self._conn.execute(
                "UPDATE intents SET worker = ?, last_heartbeat_at = ? WHERE project_id = ? AND id = ?",
                (worker, self._iso(self._now()), project_id, intent_id),
            )
            self._conn.commit()
            return self._intent_from_row(self._intent_row(project_id, intent_id), project_id)

    def release_intent(self, project_id: str, intent_id: str, worker: str) -> Intent:
        """释放 Intent 认领；已结论或他人持有抛 ConflictError，未认领时幂等返回。"""
        worker = _text(worker, "worker")
        with self._lock:
            self._expire_locked(project_id)
            self._require_active(project_id)
            row = self._intent_row(project_id, intent_id)
            if row["to_fact_id"] is not None:
                raise ConflictError("intent already concluded")
            if row["worker"] is not None and row["worker"] != worker:
                raise ConflictError(f"intent is currently claimed by {row['worker']}")
            if row["worker"] is not None:
                self._conn.execute(
                    "UPDATE intents SET worker = NULL WHERE project_id = ? AND id = ?", (project_id, intent_id)
                )
                self._conn.commit()
            return self._intent_from_row(self._intent_row(project_id, intent_id), project_id)

    def conclude_intent(self, project_id: str, intent_id: str, worker: str, description: str) -> tuple[Fact, Intent]:
        """同一事务内把 Intent 标为已结论并追加新 Fact；被他人持有时抛 ConflictError。"""
        worker = _text(worker, "worker")
        description = _text(description, "description")
        with self._lock:
            self._expire_locked(project_id)
            self._require_active(project_id)
            row = self._intent_row(project_id, intent_id)
            if row["to_fact_id"] is not None:
                raise ConflictError("intent already concluded")
            if row["worker"] is not None and row["worker"] != worker:
                raise ConflictError(f"intent is currently claimed by {row['worker']}")
            now_iso = self._iso(self._now())
            fact_id = self._next_id(project_id, "fact", "f")
            seq_row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM facts WHERE project_id = ?", (project_id,)
            ).fetchone()
            self._conn.execute(
                "INSERT INTO facts(project_id, id, description, seq) VALUES (?, ?, ?, ?)",
                (project_id, fact_id, description, int(seq_row["next_seq"])),
            )
            self._conn.execute(
                "UPDATE intents SET to_fact_id = ?, worker = ?, concluded_at = ? WHERE project_id = ? AND id = ?",
                (fact_id, worker, now_iso, project_id, intent_id),
            )
            self._conn.commit()
            fact = Fact(id=fact_id, description=description)
            intent = self._intent_from_row(self._intent_row(project_id, intent_id), project_id)
            return fact, intent

    def claim_reason(self, project_id: str, worker: str, trigger: str) -> ProjectMeta:
        """抢占项目级 reason 租约；被他人占用抛 ConflictError，同 worker 视为续租。"""
        worker = _text(worker, "worker")
        trigger = _text(trigger, "trigger")
        with self._lock:
            self._expire_locked(project_id)
            row = self._require_active(project_id)
            current = row["reason_worker"]
            if current is not None and current != worker:
                raise ConflictError(f"reason lease is currently held by {current}")
            now_iso = self._iso(self._now())
            if current is None:
                self._conn.execute(
                    "UPDATE projects SET reason_worker = ?, reason_trigger = ?, reason_started_at = ?, "
                    "reason_last_heartbeat_at = ? WHERE id = ?",
                    (worker, trigger, now_iso, now_iso, project_id),
                )
            else:
                self._conn.execute(
                    "UPDATE projects SET reason_last_heartbeat_at = ? WHERE id = ?", (now_iso, project_id)
                )
            self._conn.commit()
            return self._meta_from_row(self._project_row(project_id))

    def heartbeat_reason(self, project_id: str, worker: str) -> ProjectMeta:
        """续租 reason 租约；未持有/被他人持有抛 ConflictError。"""
        worker = _text(worker, "worker")
        with self._lock:
            self._expire_locked(project_id)
            row = self._require_active(project_id)
            if row["reason_worker"] is None:
                raise ConflictError("reason lease is not held")
            if row["reason_worker"] != worker:
                raise ConflictError(f"reason lease is currently held by {row['reason_worker']}")
            self._conn.execute(
                "UPDATE projects SET reason_last_heartbeat_at = ? WHERE id = ?",
                (self._iso(self._now()), project_id),
            )
            self._conn.commit()
            return self._meta_from_row(self._project_row(project_id))

    def release_reason(self, project_id: str, worker: str) -> ProjectMeta:
        """释放 reason 租约；无持有者时幂等返回，被他人持有时抛 ConflictError。"""
        worker = _text(worker, "worker")
        with self._lock:
            self._expire_locked(project_id)
            row = self._require_active(project_id)
            current = row["reason_worker"]
            if current is None:
                return self._meta_from_row(row)
            if current != worker:
                raise ConflictError(f"reason lease is currently held by {current}")
            self._conn.execute(
                "UPDATE projects SET reason_worker = NULL, reason_trigger = NULL, reason_started_at = NULL, "
                "reason_last_heartbeat_at = NULL WHERE id = ?",
                (project_id,),
            )
            self._conn.commit()
            return self._meta_from_row(self._project_row(project_id))

    def complete_project(self, project_id: str, from_ids: list[str], description: str, worker: str) -> dict[str, Any]:
        """写入指向 goal 的完成 Intent（from_ids 为证据 Fact），项目置 completed 并清空 reason 租约。"""
        from_ids = _text_list(from_ids, "from")
        description = _text(description, "description")
        worker = _text(worker, "worker")
        with self._lock:
            self._expire_locked(project_id)
            self._require_active(project_id)
            self._validate_facts_locked(project_id, from_ids)
            now_iso = self._iso(self._now())
            intent_id = self._next_id(project_id, "intent", "i")
            self._conn.execute(
                "INSERT INTO intents(project_id, id, to_fact_id, description, creator, worker, "
                "last_heartbeat_at, created_at, concluded_at) VALUES (?, ?, 'goal', ?, ?, ?, ?, ?, ?)",
                (project_id, intent_id, description, worker, worker, now_iso, now_iso, now_iso),
            )
            for ord_index, fact_id in enumerate(from_ids):
                self._conn.execute(
                    "INSERT INTO intent_sources(project_id, intent_id, fact_id, ord) VALUES (?, ?, ?, ?)",
                    (project_id, intent_id, fact_id, ord_index),
                )
            self._conn.execute(
                "UPDATE projects SET status = 'completed', reason_worker = NULL, reason_trigger = NULL, "
                "reason_started_at = NULL, reason_last_heartbeat_at = NULL WHERE id = ?",
                (project_id,),
            )
            self._conn.commit()
            return {
                "project": self._meta_from_row(self._project_row(project_id)).to_dict(),
                "intent": self._intent_from_row(self._intent_row(project_id, intent_id), project_id).to_dict(),
            }

    def reopen_project(self, project_id: str, description: str, creator: str) -> dict[str, Any]:
        """重开已完成项目：删除完成边、追加外部反馈 Fact+Intent，并把状态改回 active。"""
        description = _text(description, "description")
        creator = _text(creator, "creator")
        with self._lock:
            self._expire_locked(project_id)
            row = self._project_row(project_id)
            if row["status"] != "completed":
                raise BadRequestError("project is not completed")
            completions = self._conn.execute(
                "SELECT id FROM intents WHERE project_id = ? AND to_fact_id = 'goal'", (project_id,)
            ).fetchall()
            if len(completions) != 1:
                raise ConflictError("completed project must have exactly one completion intent")
            completion_id = completions[0]["id"]
            sources = self._conn.execute(
                "SELECT fact_id FROM intent_sources WHERE project_id = ? AND intent_id = ? ORDER BY ord",
                (project_id, completion_id),
            ).fetchall()
            source_ids = [item["fact_id"] for item in sources]
            self._conn.execute(
                "DELETE FROM intent_sources WHERE project_id = ? AND intent_id = ?", (project_id, completion_id)
            )
            self._conn.execute("DELETE FROM intents WHERE project_id = ? AND id = ?", (project_id, completion_id))
            now_iso = self._iso(self._now())
            fact_id = self._next_id(project_id, "fact", "f")
            seq_row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM facts WHERE project_id = ?", (project_id,)
            ).fetchone()
            self._conn.execute(
                "INSERT INTO facts(project_id, id, description, seq) VALUES (?, ?, ?, ?)",
                (project_id, fact_id, description, int(seq_row["next_seq"])),
            )
            intent_id = self._next_id(project_id, "intent", "i")
            self._conn.execute(
                "INSERT INTO intents(project_id, id, to_fact_id, description, creator, worker, "
                "last_heartbeat_at, created_at, concluded_at) VALUES (?, ?, ?, 'external_feedback', ?, ?, ?, ?, ?)",
                (project_id, intent_id, fact_id, creator, creator, now_iso, now_iso, now_iso),
            )
            for ord_index, fact_id_source in enumerate(source_ids):
                self._conn.execute(
                    "INSERT INTO intent_sources(project_id, intent_id, fact_id, ord) VALUES (?, ?, ?, ?)",
                    (project_id, intent_id, fact_id_source, ord_index),
                )
            self._conn.execute(
                "UPDATE projects SET status = 'active', reason_worker = NULL, reason_trigger = NULL, "
                "reason_started_at = NULL, reason_last_heartbeat_at = NULL WHERE id = ?",
                (project_id,),
            )
            self._conn.commit()
            fact = Fact(id=fact_id, description=description)
            intent = self._intent_from_row(self._intent_row(project_id, intent_id), project_id)
            return {
                "project": self._meta_from_row(self._project_row(project_id)).to_dict(),
                "fact": fact.to_dict(),
                "intent": intent.to_dict(),
            }

    def settings(self) -> dict[str, float]:
        """返回租约超时等运行设置。"""
        return {"intent_timeout": self.intent_timeout, "reason_timeout": self.reason_timeout}

    def export_dict(self, project_id: str) -> dict[str, Any]:
        """导出完整项目字典（用于 JSON/YAML 快照）。"""
        detail = self.get_project(project_id)
        facts_by_id = {fact.id: fact.description for fact in detail.facts}
        data: dict[str, Any] = {
            "project": {
                "id": detail.project.id,
                "title": detail.project.title,
                "status": detail.project.status,
                "bootstrap_enabled": detail.project.bootstrap_enabled,
                "origin": facts_by_id.get("origin", ""),
                "goal": facts_by_id.get("goal", ""),
            },
            "hints": [
                {"id": hint.id, "content": hint.content, "creator": hint.creator, "created_at": hint.created_at}
                for hint in detail.hints
            ],
            "facts": [fact.to_dict() for fact in detail.facts],
            "intents": [intent.to_dict() for intent in detail.intents],
        }
        return data
