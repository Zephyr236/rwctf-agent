"""Persistent solver task：单个挑战一个长会话，跨任务恢复同一 Worker session。"""

from __future__ import annotations

from typing import Any

from arena.dispatcher.models import DispatchSettings, WorkerConfig
from arena.dispatcher.prompting import format_hints, load_prompt, render_prompt
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.tasks.common import (
    run_worker_process,
    task_env,
    task_healthcheck_enabled,
    write_graph_snapshot_reference,
)
from arena.dispatcher.workers.registry import get_driver


def solver_session_id(project_id: str) -> str:
    """每个项目固定一个 session id，供跨任务 resume 复用。"""
    return f"solver-{project_id}"


def _fact_text(project: dict[str, Any], fact_id: str) -> str:
    for fact in project.get("facts", []):
        if fact.get("id") == fact_id:
            return str(fact.get("description") or "")
    return ""


def run_solve_task(
    settings: DispatchSettings,
    client: Any,
    backend: ProjectWorkspace,
    project: dict[str, Any],
    graph_yaml: str,
    worker: WorkerConfig,
    cancellation: Any,
    *,
    confirm_complete: Any = None,
) -> str:
    """执行持久 solver 任务：主会话或恢复会话；不强制 conclude，不写图协议。"""
    del client, confirm_complete
    driver = get_driver(worker.type)
    runtime = settings.runtime
    tasks = settings.tasks
    project_id = str(project["project"]["id"])
    workspace = backend.ensure_running(project_id)
    if task_healthcheck_enabled(runtime):
        health = driver.check_health(worker, timeout=runtime.healthcheck_timeout_s)
        if cancellation.is_cancelled:
            return "cancelled"
        if not health.ok:
            return "unhealthy"
    session_id = solver_session_id(project_id)
    session_path = backend.workspace_dir(project_id) / ".arena" / "sessions" / f"{session_id}.json"
    resumed = session_path.exists()
    graph_block = write_graph_snapshot_reference(backend, workspace, graph_yaml.strip(), phase="solve_execute")
    resume_note = (
        "This is a resumed session. Continue from your previous work in this conversation and the workspace; "
        "re-check target_info if the target address may have changed."
        if resumed
        else "This is a fresh session for this challenge."
    )
    prompt = render_prompt(
        load_prompt(runtime.prompt_group, "solve.md"),
        {
            "origin": _fact_text(project, "origin"),
            "goal": _fact_text(project, "goal"),
            "hints": format_hints(project.get("hints", [])),
            "graph_yaml": graph_block,
            "resume_note": resume_note,
        },
    )
    if resumed:
        argv = driver.build_resume(worker, prompt, session_id)
    else:
        argv = driver.build_execute(worker, prompt, session_id).argv
    result = run_worker_process(
        backend,
        workspace,
        task_env(worker, project_id, "solve"),
        argv,
        phase="solve",
        timeout_seconds=tasks.solve_timeout_s,
        cancellation=cancellation,
    )
    if cancellation.is_cancelled:
        return "cancelled"
    if result.timed_out:
        return "timeout"
    return "success" if result.returncode == 0 else "failed"
