"""Bootstrap 任务：初始项目直接尝试解题；超时/输出非法时用同一 session 进入 conclude 收尾。"""

from __future__ import annotations

import logging
import time
from typing import Any

from arena.dispatcher.contracts import (
    parse_json_output,
    validate_bootstrap_conclude_payload,
    validate_bootstrap_execute_payload,
)
from arena.dispatcher.models import DispatchSettings, WorkerConfig
from arena.dispatcher.prompting import format_hints, load_prompt, render_prompt
from arena.dispatcher.runtime.heartbeat import HeartbeatLease
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.tasks.common import (
    UNCONFIRMED_COMPLETE_HINT,
    add_feedback_hint,
    best_effort_release,
    cancel_reason,
    did_timeout,
    platform_confirmed,
    preview,
    project_allows_conclude_fallback,
    run_worker_process,
    task_env,
    task_healthcheck_enabled,
    write_conclude_result,
    write_conclude_result_with_fact_id,
)
from arena.dispatcher.workers.registry import get_driver

LOG = logging.getLogger(__name__)


def _bootstrap_prompt_replacements(project: dict[str, Any]) -> dict[str, str]:
    facts = {fact["id"]: fact["description"] for fact in project.get("facts", [])}
    hints = [
        {
            "id": hint.get("id", ""),
            "content": hint.get("content", ""),
            "creator": hint.get("creator", ""),
            "created_at": hint.get("created_at", ""),
        }
        for hint in project.get("hints", [])
    ]
    return {
        "origin": facts.get("origin", ""),
        "goal": facts.get("goal", ""),
        "hints": format_hints(hints),
    }


def run_bootstrap_task(
    settings: DispatchSettings,
    client: Any,
    backend: ProjectWorkspace,
    project: dict[str, Any],
    intent: dict[str, Any],
    worker: WorkerConfig,
    cancellation: Any,
    *,
    confirm_complete: Any,
) -> str:
    """执行 bootstrap 主阶段；返回调度结果字符串（success/failed/cancelled/rejected/unhealthy）。

    成功后目标已由平台确认并写入 complete；超时/解析失败按 Cairn 语义进入 conclude 收尾或释放 Intent。
    """
    driver = get_driver(worker.type)
    task_started = time.perf_counter()
    runtime = settings.runtime
    tasks = settings.tasks
    project_id = project["project"]["id"]
    intent_id = intent["id"]
    lease = HeartbeatLease.for_intent(client, project_id, intent_id, worker.name, runtime.interval_s)
    lease.start()
    try:
        workspace = backend.ensure_running(project_id)
        if task_healthcheck_enabled(runtime):
            health = driver.check_health(worker, timeout=runtime.healthcheck_timeout_s)
            if cancellation.is_cancelled:
                best_effort_release(client, project_id, intent_id, worker.name)
                return "cancelled"
            if lease.failure is not None:
                best_effort_release(client, project_id, intent_id, worker.name)
                return "failed"
            if not health.ok:
                LOG.warning("worker unhealthy worker=%s status=%s detail=%s", worker.name, health.status, health.detail)
                best_effort_release(client, project_id, intent_id, worker.name)
                return "unhealthy"
        prompt = render_prompt(
            load_prompt(runtime.prompt_group, "bootstrap.md"), _bootstrap_prompt_replacements(project)
        )
        session = driver.prepare_session()
        execute = driver.build_execute(worker, prompt, session)
        session = execute.session
        execute_started = time.perf_counter()
        first = run_worker_process(
            backend,
            workspace,
            task_env(worker, project_id, "bootstrap"),
            execute.argv,
            phase="bootstrap",
            timeout_seconds=tasks.bootstrap_timeout_s,
            lease=lease,
            cancellation=cancellation,
        )
        execute_ms = int((time.perf_counter() - execute_started) * 1000)
        session = driver.extract_session(session, first.stdout, first.stderr)
        cancelled = cancel_reason(first, cancellation)
        if cancelled is not None:
            LOG.info(
                "bootstrap cancelled project=%s intent=%s worker=%s reason=%s",
                project_id,
                intent_id,
                worker.name,
                cancelled,
            )
            best_effort_release(client, project_id, intent_id, worker.name)
            return "cancelled"
        if lease.failure is not None:
            LOG.warning("heartbeat lost during bootstrap project=%s intent=%s", project_id, intent_id)
            best_effort_release(client, project_id, intent_id, worker.name)
            return "failed"
        if not did_timeout(first) and first.returncode == 0:
            try:
                payload = parse_json_output(driver.extract_response_text(first.stdout, first.stderr))
                kind, data = validate_bootstrap_execute_payload(payload)
            except Exception as exc:
                LOG.warning(
                    "bootstrap parse failed project=%s intent=%s error=%s preview=%s",
                    project_id,
                    intent_id,
                    exc,
                    preview(first.stdout),
                )
                return _try_conclude_fallback(
                    settings, client, backend, workspace, worker, driver, project, intent, session, lease, cancellation
                )
            if kind == "rejected":
                LOG.warning("bootstrap rejected project=%s intent=%s", project_id, intent_id)
                best_effort_release(client, project_id, intent_id, worker.name)
                return "rejected"
            assert isinstance(data, dict)
            return _write_bootstrap_complete_result(
                client,
                project_id,
                intent_id,
                worker.name,
                data["fact_description"],
                data["complete_description"],
                source="bootstrap",
                phase_ms=execute_ms,
                total_ms=int((time.perf_counter() - task_started) * 1000),
                confirm_complete=confirm_complete,
            )
        if did_timeout(first):
            LOG.warning("bootstrap timed out project=%s intent=%s execute_ms=%s", project_id, intent_id, execute_ms)
            return _try_conclude_fallback(
                settings, client, backend, workspace, worker, driver, project, intent, session, lease, cancellation
            )
        LOG.warning(
            "bootstrap command failed project=%s intent=%s code=%s stderr=%s",
            project_id,
            intent_id,
            first.returncode,
            preview(first.stderr),
        )
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    except Exception:
        LOG.exception("bootstrap task crashed project=%s intent=%s worker=%s", project_id, intent_id, worker.name)
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    finally:
        lease.stop()


def _try_conclude_fallback(
    settings: DispatchSettings,
    client: Any,
    backend: ProjectWorkspace,
    workspace: str,
    worker: WorkerConfig,
    driver: Any,
    project: dict[str, Any],
    intent: dict[str, Any],
    session: str | None,
    lease: HeartbeatLease,
    cancellation: Any,
) -> str:
    project_id = project["project"]["id"]
    intent_id = intent["id"]
    if not driver.supports_conclude() or not session:
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    if lease.failure is not None or cancellation.is_cancelled:
        best_effort_release(client, project_id, intent_id, worker.name)
        return "cancelled" if cancellation.is_cancelled else "failed"
    if not project_allows_conclude_fallback(client, project_id, worker_name=worker.name, intent_id=intent_id):
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    workspace = backend.ensure_running(project_id)
    prompt = render_prompt(
        load_prompt(settings.runtime.prompt_group, "bootstrap_conclude.md"),
        _bootstrap_prompt_replacements(project),
    )
    conclude_argv = driver.build_conclude(worker, prompt, session)
    LOG.info("starting bootstrap conclude project=%s intent=%s", project_id, intent_id)
    started = time.perf_counter()
    result = run_worker_process(
        backend,
        workspace,
        task_env(worker, project_id, "bootstrap_conclude"),
        conclude_argv,
        phase="bootstrap_conclude",
        timeout_seconds=settings.tasks.bootstrap_conclude_timeout_s,
        lease=lease,
        cancellation=cancellation,
    )
    conclude_ms = int((time.perf_counter() - started) * 1000)
    cancelled = cancel_reason(result, cancellation)
    if cancelled is not None:
        best_effort_release(client, project_id, intent_id, worker.name)
        return "cancelled"
    if lease.failure is not None or result.timed_out or result.returncode != 0:
        LOG.warning("bootstrap conclude failed project=%s intent=%s code=%s", project_id, intent_id, result.returncode)
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    try:
        payload = parse_json_output(driver.extract_response_text(result.stdout, result.stderr))
        kind, fact_description = validate_bootstrap_conclude_payload(payload)
    except Exception as exc:
        LOG.warning("bootstrap conclude parse failed project=%s intent=%s error=%s", project_id, intent_id, exc)
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    if kind == "rejected":
        best_effort_release(client, project_id, intent_id, worker.name)
        return "rejected"
    assert isinstance(fact_description, str)
    return write_conclude_result(
        client,
        project_id,
        intent_id,
        worker.name,
        fact_description,
        source="bootstrap_conclude",
        phase_ms=conclude_ms,
    )


def _write_bootstrap_complete_result(
    client: Any,
    project_id: str,
    intent_id: str,
    worker_name: str,
    fact_description: str,
    complete_description: str,
    *,
    source: str,
    phase_ms: int,
    total_ms: int,
    confirm_complete: Any,
) -> str:
    conclude = write_conclude_result_with_fact_id(
        client,
        project_id,
        intent_id,
        worker_name,
        fact_description,
        source=source,
        phase_ms=phase_ms,
        total_ms=total_ms,
    )
    if conclude.status != "success":
        return "failed"
    if conclude.fact_id is None:
        LOG.warning("bootstrap complete deferred because conclude response omitted fact id project=%s", project_id)
        return "success"
    if not platform_confirmed(confirm_complete, project_id):
        LOG.warning(
            "platform has not confirmed completion; keeping fact only project=%s intent=%s fact=%s",
            project_id,
            intent_id,
            conclude.fact_id,
        )
        add_feedback_hint(client, project_id, UNCONFIRMED_COMPLETE_HINT)
        return "success"
    response = client.complete_project_api(project_id, [conclude.fact_id], complete_description, worker_name)
    if getattr(response, "status_code", 0) in (403, 409):
        LOG.info("bootstrap complete deferred project=%s status=%s", project_id, response.status_code)
        return "success"
    if not getattr(response, "ok", False):
        LOG.warning(
            "bootstrap complete write failed project=%s status=%s", project_id, getattr(response, "status_code", 0)
        )
        return "success"
    LOG.info(
        "bootstrap completed project=%s intent=%s from=%s source=%s",
        project_id,
        intent_id,
        [conclude.fact_id],
        source,
    )
    return "success"
