"""Reason 任务：读图判断是否完成 / 是否提出新 Intent；Dispatcher 负责 claim/release 与写回。"""

from __future__ import annotations

import logging
import time
from typing import Any

from arena.dispatcher.contracts import parse_json_output, validate_reason_payload
from arena.dispatcher.models import DispatchSettings, WorkerConfig
from arena.dispatcher.prompting import format_fact_ids, format_open_intents, load_prompt, render_prompt
from arena.dispatcher.runtime.heartbeat import HeartbeatLease
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.tasks.common import (
    UNCONFIRMED_COMPLETE_HINT,
    add_feedback_hint,
    best_effort_release_reason,
    cancel_reason,
    did_timeout,
    platform_confirmed,
    preview,
    run_worker_process,
    task_env,
    task_healthcheck_enabled,
    write_graph_snapshot_reference,
)
from arena.dispatcher.workers.registry import get_driver

LOG = logging.getLogger(__name__)


def _open_intents(project: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": intent["id"],
            "from": list(intent.get("from") or []),
            "description": intent.get("description", ""),
            "worker": intent.get("worker"),
        }
        for intent in project.get("intents", [])
        if intent.get("to") is None
    ]


def run_reason_task(
    settings: DispatchSettings,
    client: Any,
    backend: ProjectWorkspace,
    project: dict[str, Any],
    graph_yaml: str,
    worker: WorkerConfig,
    cancellation: Any,
    *,
    confirm_complete: Any,
) -> str:
    """执行一次 reason：complete 需平台确认，intents 创建后由 Dispatcher 返回，其他不写图。"""
    driver = get_driver(worker.type)
    task_started = time.perf_counter()
    runtime = settings.runtime
    tasks = settings.tasks
    project_id = project["project"]["id"]
    lease = HeartbeatLease.for_reason(client, project_id, worker.name, runtime.interval_s)
    lease.start()
    try:
        workspace = backend.ensure_running(project_id)
        if task_healthcheck_enabled(runtime):
            health = driver.check_health(worker, timeout=runtime.healthcheck_timeout_s)
            if cancellation.is_cancelled:
                return "cancelled"
            if lease.failure is not None:
                return "failed"
            if not health.ok:
                return "unhealthy"
        open_intents = _open_intents(project)
        # goal 是终点不是可引用的来源事实（store 校验禁止 from 包含 goal），因此 Valid facts 中排除它。
        allowed_fact_ids = [fact["id"] for fact in project.get("facts", []) if fact.get("id") != "goal"]
        prompt = render_prompt(
            load_prompt(runtime.prompt_group, "reason.md"),
            {
                "graph_yaml": write_graph_snapshot_reference(
                    backend, workspace, graph_yaml.strip(), phase="reason_execute"
                ),
                "fact_ids": format_fact_ids(allowed_fact_ids),
                "open_intents": format_open_intents(open_intents),
                "max_intents": str(tasks.reason_max_intents),
            },
        )
        session = driver.prepare_session()
        execute = driver.build_execute(worker, prompt, session)
        execute_started = time.perf_counter()
        result = run_worker_process(
            backend,
            workspace,
            task_env(worker, project_id, "reason"),
            execute.argv,
            phase="reason",
            timeout_seconds=tasks.reason_timeout_s,
            lease=lease,
            cancellation=cancellation,
        )
        execute_ms = int((time.perf_counter() - execute_started) * 1000)
        total_ms = int((time.perf_counter() - task_started) * 1000)
        cancelled = cancel_reason(result, cancellation)
        if cancelled is not None:
            return "cancelled"
        if lease.failure is not None:
            return "failed"
        if did_timeout(result):
            LOG.warning("reason timed out project=%s execute_ms=%s", project_id, execute_ms)
            return "failed"
        if result.returncode != 0:
            LOG.warning(
                "reason command failed project=%s code=%s stderr=%s",
                project_id,
                result.returncode,
                preview(result.stderr),
            )
            return "failed"
        try:
            payload = parse_json_output(driver.extract_response_text(result.stdout, result.stderr))
            kind, data = validate_reason_payload(
                payload, open_intents_empty=not open_intents, max_intents=tasks.reason_max_intents
            )
        except Exception as exc:
            LOG.warning("reason parse failed project=%s error=%s preview=%s", project_id, exc, preview(result.stdout))
            return "failed"
        if kind == "rejected":
            return "rejected"
        if kind == "complete":
            assert isinstance(data, dict)
            return _apply_reason_complete(
                client,
                project_id,
                worker.name,
                data,
                execute_ms=execute_ms,
                total_ms=total_ms,
                confirm_complete=confirm_complete,
            )
        if kind == "intents":
            assert isinstance(data, list)
            return _apply_reason_intents(
                client, project_id, worker.name, data, execute_ms=execute_ms, total_ms=total_ms
            )
        LOG.info("reason finished without graph change project=%s execute_ms=%s", project_id, execute_ms)
        return "success"
    except Exception:
        LOG.exception("reason task crashed project=%s worker=%s", project_id, worker.name)
        return "failed"
    finally:
        lease.stop()
        best_effort_release_reason(client, project_id, worker.name)


def _apply_reason_complete(
    client: Any,
    project_id: str,
    worker_name: str,
    data: dict[str, Any],
    *,
    execute_ms: int,
    total_ms: int,
    confirm_complete: Any,
) -> str:
    if not platform_confirmed(confirm_complete, project_id):
        LOG.warning(
            "reason complete rejected because platform has not confirmed completion project=%s total_ms=%s",
            project_id,
            total_ms,
        )
        add_feedback_hint(client, project_id, UNCONFIRMED_COMPLETE_HINT)
        return "rejected"
    response = client.complete_project_api(
        project_id, list(data.get("from") or []), str(data.get("description") or ""), worker_name
    )
    if getattr(response, "status_code", 0) == 403:
        LOG.info("project became inactive during reason complete project=%s", project_id)
        return "success"
    if not getattr(response, "ok", False):
        LOG.warning(
            "reason complete write failed project=%s status=%s", project_id, getattr(response, "status_code", 0)
        )
        return "failed"
    LOG.info(
        "project completed project=%s worker=%s from=%s execute_ms=%s total_ms=%s",
        project_id,
        worker_name,
        data.get("from"),
        execute_ms,
        total_ms,
    )
    return "success"


def _apply_reason_intents(
    client: Any,
    project_id: str,
    worker_name: str,
    intents: list[dict[str, Any]],
    *,
    execute_ms: int,
    total_ms: int,
) -> str:
    created = 0
    for intent_data in intents:
        response = client.create_intent_api(
            project_id, list(intent_data.get("from") or []), str(intent_data.get("description") or ""), worker_name
        )
        if getattr(response, "status_code", 0) == 403:
            LOG.info("project became inactive during reason intent create project=%s", project_id)
            return "success"
        if getattr(response, "status_code", 0) == 409:
            LOG.info("reason intent lost race project=%s from=%s", project_id, intent_data.get("from"))
            continue
        if not getattr(response, "ok", False):
            LOG.warning(
                "reason intent write failed project=%s status=%s", project_id, getattr(response, "status_code", 0)
            )
            continue
        created += 1
    LOG.info(
        "reason finished project=%s created_intents=%s/%s execute_ms=%s total_ms=%s",
        project_id,
        created,
        len(intents),
        execute_ms,
        total_ms,
    )
    return "success" if created > 0 else "failed"
