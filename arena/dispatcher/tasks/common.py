"""Task runner 公共工具：子进程执行、心跳/取消挂接、图快照引用与协议写回。"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from arena.dispatcher.models import RuntimeConfig, WorkerConfig
from arena.dispatcher.runtime.heartbeat import HeartbeatLease
from arena.dispatcher.runtime.process import ProcessResult
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.graph.client import ApiResult

PROCESS_COMMUNICATE_GRACE_SECONDS = 15
LOG_PREVIEW_LIMIT = 1200
LOG = logging.getLogger(__name__)
UNCONFIRMED_COMPLETE_HINT = "平台尚未确认本题完成：请先通过平台工具提交正确结果并确认完成状态，再声明 complete。"


@dataclass(slots=True)
class ConcludeWriteResult:
    """conclude 写回结果：status=success/failed 与新建 Fact id。"""

    status: str
    fact_id: str | None = None


def preview(text: str, limit: int = LOG_PREVIEW_LIMIT) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[:limit] + "..."


def did_timeout(result: ProcessResult) -> bool:
    """判断任务是否超时：显式 timed_out，或惯例超时退出码 124(timeout 命令)/137(被 SIGKILL/强杀)。"""
    return not result.cancelled and (result.timed_out or result.returncode in (124, 137))


def cancel_reason(result: ProcessResult, cancellation: object | None = None) -> str | None:
    if result.cancelled:
        return result.cancel_reason or "cancelled"
    reason = getattr(cancellation, "reason", None) if cancellation is not None else None
    return str(reason) if reason else None


def communicate_timeout(timeout_seconds: float, grace_seconds: float = PROCESS_COMMUNICATE_GRACE_SECONDS) -> float:
    return float(timeout_seconds) + float(grace_seconds)


def task_healthcheck_enabled(runtime: RuntimeConfig) -> bool:
    return runtime.worker_healthcheck == "startup_and_task"


def task_env(worker: WorkerConfig, project_id: str, phase: str) -> dict[str, str]:
    """构造单个 Worker 任务进程环境：worker.env + 本题 code 与任务 phase。"""
    env = dict(worker.env)
    env["ARENA_CHALLENGE"] = project_id
    env["ARENA_TASK_PHASE"] = phase
    return env


def worker_env_with_phase(env: dict[str, str], phase: str) -> dict[str, str]:
    """复制环境并设置本次任务 phase。"""
    merged = dict(env)
    merged["ARENA_TASK_PHASE"] = phase
    return merged


def write_graph_snapshot_reference(backend: ProjectWorkspace, workspace: str, graph_yaml: str, *, phase: str) -> str:
    """把图 YAML 快照写入项目工作区文件，返回供 prompt 引用的路径说明。"""
    path = f"{workspace}/.arena/graphs/{phase}-{uuid.uuid4().hex[:12]}/graph.yaml"
    backend.write_text_file(workspace, path, graph_yaml)
    return (
        "The graph YAML snapshot is stored in this file inside the current workspace:\n\n"
        f"{path}\n\n"
        "Before using the graph, read the entire file and treat its contents as the YAML snapshot "
        "for this Graph section."
    )


def run_worker_process(
    backend: ProjectWorkspace,
    workspace: str,
    env: dict[str, str],
    argv: list[str],
    *,
    phase: str,
    timeout_seconds: float,
    lease: HeartbeatLease | None = None,
    cancellation: object | None = None,
) -> ProcessResult:
    """启动 Worker 进程并挂接心跳租约/取消令牌，等待完成或超时。"""
    LOG.info("starting worker process project=%s phase=%s timeout=%ss", workspace, phase, timeout_seconds)
    process = backend.build_exec_process(workspace, env, argv, timeout_seconds=timeout_seconds)
    process.start()
    if lease is not None:
        lease.attach_process(process)
    if cancellation is not None:
        cancellation.attach_process(process)  # type: ignore[attr-defined]
    try:
        return process.communicate(timeout=communicate_timeout(timeout_seconds))
    finally:
        if lease is not None:
            lease.attach_process(None)
        if cancellation is not None:
            cancellation.attach_process(None)  # type: ignore[attr-defined]


def project_status(client: object, project_id: str) -> str:
    """读取当前项目状态；读取失败返回空串。"""
    try:
        project = client.get_project(project_id)  # type: ignore[attr-defined]
    except Exception:
        return ""
    if isinstance(project, dict):
        meta = project.get("project")
        if isinstance(meta, dict):
            return str(meta.get("status") or "")
    return ""


def project_allows_conclude_fallback(client: object, project_id: str, *, worker_name: str, intent_id: str) -> bool:
    status = project_status(client, project_id)
    if status == "active":
        return True
    LOG.info(
        "skip conclude fallback because project is no longer active project=%s intent=%s worker=%s status=%s",
        project_id,
        intent_id,
        worker_name,
        status or "unknown",
    )
    return False


def platform_confirmed(confirm_complete: object | None, project_id: str) -> bool:
    """平台完成确认回调；未配置或调用失败一律视为未确认（INV-10）。"""
    if not callable(confirm_complete):
        return False
    try:
        return bool(confirm_complete(project_id))
    except Exception as exc:
        LOG.warning("platform completion confirmation failed project=%s error=%s", project_id, str(exc)[:200])
        return False


def add_feedback_hint(client: object, project_id: str, content: str) -> None:
    """Dispatcher 追加一条通用的平台校验反馈 Hint；失败只记日志。"""
    try:
        result = client.add_hint_api(project_id, content, "dispatcher.judge")  # type: ignore[attr-defined]
    except Exception as exc:
        LOG.warning("feedback hint failed project=%s error=%s", project_id, str(exc)[:200])
        return
    if isinstance(result, ApiResult) and not result.ok and result.status_code not in (403, 404):
        LOG.warning("feedback hint rejected project=%s status=%s", project_id, result.status_code)


def best_effort_release_reason(client: object, project_id: str, worker_name: str) -> None:
    response = client.release_reason_api(project_id, worker_name)  # type: ignore[attr-defined]
    if isinstance(response, ApiResult):
        if response.ok:
            LOG.info("released reason project=%s worker=%s", project_id, worker_name)
        elif response.status_code not in (403, 409):
            LOG.warning(
                "reason release failed project=%s worker=%s status=%s",
                project_id,
                worker_name,
                response.status_code,
            )


def best_effort_release(client: object, project_id: str, intent_id: str, worker_name: str) -> None:
    response = client.release_intent_api(project_id, intent_id, worker_name)  # type: ignore[attr-defined]
    if isinstance(response, ApiResult):
        if response.ok:
            LOG.info("released intent project=%s intent=%s worker=%s", project_id, intent_id, worker_name)
        elif response.status_code not in (403, 409):
            LOG.warning(
                "release failed project=%s intent=%s worker=%s status=%s",
                project_id,
                intent_id,
                worker_name,
                response.status_code,
            )


def write_conclude_result(
    client: object,
    project_id: str,
    intent_id: str,
    worker_name: str,
    description: str,
    *,
    source: str,
    phase_ms: int,
    total_ms: int | None = None,
) -> str:
    return write_conclude_result_with_fact_id(
        client,
        project_id,
        intent_id,
        worker_name,
        description,
        source=source,
        phase_ms=phase_ms,
        total_ms=total_ms,
    ).status


def write_conclude_result_with_fact_id(
    client: object,
    project_id: str,
    intent_id: str,
    worker_name: str,
    description: str,
    *,
    source: str,
    phase_ms: int,
    total_ms: int | None = None,
) -> ConcludeWriteResult:
    """调用 conclude 写回 Fact 并解析新 Fact id；失败时释放 Intent。"""
    response = client.conclude_intent_api(project_id, intent_id, worker_name, description)  # type: ignore[attr-defined]
    if isinstance(response, ApiResult) and response.ok:
        fact_id: str | None = None
        if isinstance(response.data, dict):
            fact = response.data.get("fact")
            if isinstance(fact, dict):
                candidate = fact.get("id")
                if isinstance(candidate, str) and candidate:
                    fact_id = candidate
        LOG.info(
            "intent concluded project=%s intent=%s worker=%s source=%s phase_ms=%s total_ms=%s",
            project_id,
            intent_id,
            worker_name,
            source,
            phase_ms,
            total_ms,
        )
        return ConcludeWriteResult(status="success", fact_id=fact_id)
    status = response.status_code if isinstance(response, ApiResult) else 0
    text = response.text if isinstance(response, ApiResult) else ""
    if status == 403:
        LOG.info(
            "project became inactive during conclude project=%s intent=%s worker=%s",
            project_id,
            intent_id,
            worker_name,
        )
    else:
        LOG.warning(
            "conclude write failed project=%s intent=%s worker=%s status=%s body=%s",
            project_id,
            intent_id,
            worker_name,
            status,
            preview(text, 300),
        )
    best_effort_release(client, project_id, intent_id, worker_name)
    return ConcludeWriteResult(status="failed")
