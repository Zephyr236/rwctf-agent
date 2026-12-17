"""Explore 任务：执行一个已认领 Intent，产出 Fact；超时/非法输出用同一 session 收尾。"""

from __future__ import annotations

import logging
import time
from typing import Any

from arena.dispatcher.contracts import parse_json_output, validate_explore_payload
from arena.dispatcher.models import DispatchSettings, WorkerConfig
from arena.dispatcher.prompting import load_prompt, render_prompt
from arena.dispatcher.runtime.heartbeat import HeartbeatLease
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.tasks.common import (
    best_effort_release,
    cancel_reason,
    did_timeout,
    preview,
    project_allows_conclude_fallback,
    run_worker_process,
    task_env,
    task_healthcheck_enabled,
    write_conclude_result,
    write_graph_snapshot_reference,
)
from arena.dispatcher.workers.registry import get_driver

LOG = logging.getLogger(__name__)


def _explore_prompt(
    settings: DispatchSettings,
    backend: ProjectWorkspace,
    workspace: str,
    graph_yaml: str,
    intent: dict[str, Any],
    *,
    template: str,
    phase: str,
) -> str:
    return render_prompt(
        load_prompt(settings.runtime.prompt_group, template),
        {
            "graph_yaml": write_graph_snapshot_reference(backend, workspace, graph_yaml.strip(), phase=phase),
            "intent_id": intent["id"],
            "intent_description": intent.get("description", ""),
        },
    )


def run_explore_task(
    settings: DispatchSettings,
    client: Any,
    backend: ProjectWorkspace,
    project: dict[str, Any],
    graph_yaml: str,
    intent: dict[str, Any],
    worker: WorkerConfig,
    cancellation: Any,
    *,
    confirm_complete: Any,
) -> str:
    """执行 explore 主阶段并在成功/收尾时 conclude 对应 Intent。"""
    del confirm_complete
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
                best_effort_release(client, project_id, intent_id, worker.name)
                return "unhealthy"
        prompt = _explore_prompt(
            settings, backend, workspace, graph_yaml, intent, template="explore.md", phase="explore_execute"
        )
        session = driver.prepare_session()
        execute = driver.build_execute(worker, prompt, session)
        session = execute.session
        execute_started = time.perf_counter()
        first = run_worker_process(
            backend,
            workspace,
            task_env(worker, project_id, "explore_execute"),
            execute.argv,
            phase="explore_execute",
            timeout_seconds=tasks.explore_timeout_s,
            lease=lease,
            cancellation=cancellation,
        )
        execute_ms = int((time.perf_counter() - execute_started) * 1000)
        session = driver.extract_session(session, first.stdout, first.stderr)
        cancelled = cancel_reason(first, cancellation)
        if cancelled is not None:
            best_effort_release(client, project_id, intent_id, worker.name)
            return "cancelled"
        if lease.failure is not None:
            best_effort_release(client, project_id, intent_id, worker.name)
            return "failed"
        if not did_timeout(first) and first.returncode == 0:
            try:
                payload = parse_json_output(driver.extract_response_text(first.stdout, first.stderr))
                kind, description = validate_explore_payload(payload)
            except Exception as exc:
                LOG.warning(
                    "explore parse failed project=%s intent=%s error=%s preview=%s",
                    project_id,
                    intent_id,
                    exc,
                    preview(first.stdout),
                )
                return _try_conclude_fallback(
                    settings,
                    client,
                    backend,
                    workspace,
                    graph_yaml,
                    worker,
                    driver,
                    project,
                    intent,
                    session,
                    lease,
                    cancellation,
                )
            if kind == "rejected":
                best_effort_release(client, project_id, intent_id, worker.name)
                return "rejected"
            assert isinstance(description, str)
            return write_conclude_result(
                client,
                project_id,
                intent_id,
                worker.name,
                description,
                source="explore_execute",
                phase_ms=execute_ms,
                total_ms=int((time.perf_counter() - task_started) * 1000),
            )
        if did_timeout(first):
            LOG.warning("explore timed out project=%s intent=%s execute_ms=%s", project_id, intent_id, execute_ms)
            return _try_conclude_fallback(
                settings,
                client,
                backend,
                workspace,
                graph_yaml,
                worker,
                driver,
                project,
                intent,
                session,
                lease,
                cancellation,
            )
        LOG.warning(
            "explore command failed project=%s intent=%s code=%s stderr=%s",
            project_id,
            intent_id,
            first.returncode,
            preview(first.stderr),
        )
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    except Exception:
        LOG.exception("explore task crashed project=%s intent=%s worker=%s", project_id, intent_id, worker.name)
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    finally:
        lease.stop()


def _try_conclude_fallback(
    settings: DispatchSettings,
    client: Any,
    backend: ProjectWorkspace,
    workspace: str,
    graph_yaml: str,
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
    prompt = _explore_prompt(
        settings, backend, workspace, graph_yaml, intent, template="explore_conclude.md", phase="explore_conclude"
    )
    conclude_argv = driver.build_conclude(worker, prompt, session)
    LOG.info("starting explore conclude project=%s intent=%s", project_id, intent_id)
    started = time.perf_counter()
    result = run_worker_process(
        backend,
        workspace,
        task_env(worker, project_id, "explore_conclude"),
        conclude_argv,
        phase="explore_conclude",
        timeout_seconds=settings.tasks.explore_conclude_timeout_s,
        lease=lease,
        cancellation=cancellation,
    )
    conclude_ms = int((time.perf_counter() - started) * 1000)
    cancelled = cancel_reason(result, cancellation)
    if cancelled is not None:
        best_effort_release(client, project_id, intent_id, worker.name)
        return "cancelled"
    if lease.failure is not None or result.timed_out or result.returncode != 0:
        LOG.warning("explore conclude failed project=%s intent=%s code=%s", project_id, intent_id, result.returncode)
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    try:
        payload = parse_json_output(driver.extract_response_text(result.stdout, result.stderr))
        kind, description = validate_explore_payload(payload)
    except Exception as exc:
        LOG.warning("explore conclude parse failed project=%s intent=%s error=%s", project_id, intent_id, exc)
        best_effort_release(client, project_id, intent_id, worker.name)
        return "failed"
    if kind == "rejected":
        best_effort_release(client, project_id, intent_id, worker.name)
        return "rejected"
    assert isinstance(description, str)
    return write_conclude_result(
        client, project_id, intent_id, worker.name, description, source="explore_conclude", phase_ms=conclude_ms
    )
