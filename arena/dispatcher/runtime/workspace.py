"""Local 执行后端：每个 challenge 一个隔离工作目录（对应 Cairn 的 per-project container）。"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from arena.dispatcher.runtime.process import LocalProcess

LOG = logging.getLogger(__name__)


class ProjectWorkspace:
    """为每个项目创建/持有独立 workdir，并把工作目录中的文件归属给该项目专属 uid。

    runner 在容器内以 root 运行时，每个项目分配唯一非 root uid，防止 Worker 读取 runner 的
    0600 产物、/proc/1/environ 或其他项目 workspace；solver_uid 为 None 时（开发/单测）不降权。
    """

    def __init__(
        self,
        root: str | Path,
        *,
        solver_uid: int | None = None,
        solver_gid: int | None = None,
        term_grace_seconds: float = 5.0,
    ) -> None:
        self.root = Path(root)
        self.solver_uid = solver_uid
        self.solver_gid = solver_gid
        self._term_grace = term_grace_seconds
        self._uids: dict[str, tuple[int | None, int | None]] = {}

    def workspace_dir(self, project_id: str) -> Path:
        return self.root / project_id.replace("/", "-")

    def container_name(self, project_id: str) -> str:
        """兼容 Cairn 命名：返回作为工作目录句柄的绝对路径字符串。"""
        return str(self.workspace_dir(project_id))

    def _identity(self, project_id: str) -> tuple[int | None, int | None]:
        if project_id not in self._uids:
            if self.solver_uid is None:
                self._uids[project_id] = (None, None)
            else:
                offset = len(self._uids)
                uid = self.solver_uid + offset
                gid = (self.solver_gid if self.solver_gid is not None else self.solver_uid) + offset
                self._uids[project_id] = (uid, gid)
        return self._uids[project_id]

    def ensure_running(self, project_id: str, *, chown_tree: bool = False) -> str:
        """创建项目 workdir（含 .arena 子目录）并返回目录路径；可选递归 chown 已暂存文件。"""
        workspace = self.workspace_dir(project_id)
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / ".arena").mkdir(exist_ok=True)
        self._chown(workspace, project_id)
        self._chmod(workspace, 0o700 if self.solver_uid is not None else 0o755)
        if chown_tree:
            self.chown_tree(project_id)
        LOG.debug("project workspace ready project=%s dir=%s", project_id, workspace)
        return str(workspace)

    def chown_tree(self, project_id: str) -> None:
        """把项目 workspace 内所有文件归属到该项目 uid（附件由 runner 以 root 下载）。"""
        uid, gid = self._identity(project_id)
        if uid is None or gid is None:
            return
        workspace = self.workspace_dir(project_id)
        for dirpath, dirnames, filenames in os.walk(workspace):
            os.chown(dirpath, uid, gid)
            for name in dirnames:
                path = Path(dirpath) / name
                if not path.is_symlink():
                    os.chown(path, uid, gid)
            for name in filenames:
                path = Path(dirpath) / name
                if not path.is_symlink():
                    os.chown(path, uid, gid)

    def build_exec_process(
        self,
        container_name: str,
        env: dict[str, str],
        command: list[str],
        timeout_seconds: float | None = None,
    ) -> LocalProcess:
        """构造项目 workdir 内的子进程；HOME/TMPDIR 强制指向该 workdir 的私有路径。"""
        workspace = Path(container_name)
        project_id = workspace.name
        uid, gid = self._identity(project_id)
        merged = dict(env)
        tmp_dir = workspace / ".arena" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        self._chown(tmp_dir, project_id)
        merged["HOME"] = str(workspace)
        merged["TMPDIR"] = str(tmp_dir)
        return LocalProcess(
            command,
            cwd=str(workspace),
            env=merged,
            timeout_seconds=timeout_seconds,
            term_grace_seconds=self._term_grace,
            user=uid,
            group=gid,
        )

    def write_text_file(self, container_name: str, path: str, content: str) -> None:
        """在工作区内写文件（图快照等），目录不存在时自动创建并归属项目 uid。

        目标必须是 workspace 内的绝对路径，越界路径直接拒绝。
        """
        target = Path(path)
        if not target.is_absolute():
            raise ValueError(f"workspace file path must be absolute: {path}")
        workspace = Path(container_name)
        try:
            target.resolve().relative_to(workspace.resolve())
        except ValueError as exc:
            raise ValueError(f"workspace file path must stay inside workspace: {path}") from exc
        project_id = workspace.name
        uid, gid = self._identity(project_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        os.chmod(target, 0o600 if uid is not None else 0o644)
        if uid is not None and gid is not None:
            cur = target.parent
            while cur != workspace.parent and cur != cur.parent:
                if cur == workspace:
                    os.chown(cur, uid, gid)
                    break
                cur = cur.parent
            os.chown(target.parent, uid, gid)
            os.chown(target, uid, gid)

    def _chown(self, path: Path, project_id: str) -> None:
        uid, gid = self._identity(project_id)
        if uid is None or gid is None:
            return
        try:
            os.chown(path, uid, gid)
        except OSError:
            LOG.warning("chown failed path=%s uid=%s gid=%s", path, uid, gid)

    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            return
