"""确定性 Dispatcher 调度循环（对齐 Cairn DispatcherLoop）。

Dispatcher 是唯一协议写入者与调度者：读取图状态，按 bootstrap / reason / explore 规则派发
Worker 任务，维护 intent/reason 租约心跳、超时取消、Worker 健康窗口、reason checkpoint 与在线环境槽位。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from arena.dispatcher.envcontrol import OnlineEnvController
from arena.dispatcher.models import (
    DispatchSettings,
    ReasonCheckpoint,
    RunningTask,
    WorkerConfig,
)
from arena.dispatcher.runtime.cancellation import TaskCancellation
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.scheduler.worker_select import choose_worker
from arena.dispatcher.tasks.bootstrap import run_bootstrap_task
from arena.dispatcher.tasks.common import best_effort_release
from arena.dispatcher.tasks.explore import run_explore_task
from arena.dispatcher.tasks.reason import run_reason_task
from arena.dispatcher.tasks.solve import run_solve_task
from arena.dispatcher.workers.registry import get_driver
from arena.graph.client import GraphClient
from arena.graph.store import BOOTSTRAP_CREATOR, BOOTSTRAP_DESCRIPTION, GraphError

LOG = logging.getLogger(__name__)


class DispatcherLoop:
    """Cairn 风格确定性调度器：无 LLM 决策，仅按图状态与配置上限派发/收敛任务。"""

    def __init__(
        self,
        *,
        settings: DispatchSettings,
        client: GraphClient,
        backend: ProjectWorkspace,
        confirm_complete: Callable[[str], bool],
        env_controller: OnlineEnvController | None = None,
        online_codes: Iterable[str] = (),
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        log: Callable[[str], None] = print,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.client = client
        self.backend = backend
        self.confirm_complete = confirm_complete
        self.env_controller = env_controller
        self.online_codes = list(online_codes)
        self.on_event = on_event
        self.log = log
        self.clock = clock
        self.executor = ThreadPoolExecutor(max_workers=settings.runtime.max_workers)
        self.futures: dict[Future[str], RunningTask] = {}
        self.reason_checkpoints: dict[str, ReasonCheckpoint] = {}
        self._env_hold_started: dict[str, float] = {}
        self._env_last_held: dict[str, float] = {}
        self._solver_retry_after: dict[str, float] = {}
        self._last_platform_check: dict[str, float] = {}
        self.runtime_project_ids: set[str] = set()
        self.worker_unhealthy_until: dict[str, float] = {}
        self.worker_rejected_until: dict[tuple[str, str, str], float] = {}
        self._env_holders: list[str] = []
        self._env_ready_codes: set[str] = set()
        self._online_set = set(self.online_codes)
        self.project_cursor = 0
        self._settings_checked = False
        self._startup_healthchecks_checked = False
        self._closed = False

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(name, payload)
            except Exception:
                return

    def close(self) -> None:
        """停止接受新任务，取消所有运行中任务并等待线程池退出。"""
        if self._closed:
            return
        self._closed = True
        for task in list(self.futures.values()):
            cancellation = task.cancellation
            if hasattr(cancellation, "cancel"):
                cancellation.cancel("shutdown")  # type: ignore[attr-defined]
        self.executor.shutdown(wait=True)

    def run(self, *, stop_event: threading.Event | None = None, deadline: float | None = None) -> None:
        """主循环：每 interval 重读项目状态并派发可执行任务，直到 stop_event/deadline/全部完成。"""
        try:
            self.run_startup_healthchecks()
            while not self._stop_requested(stop_event, deadline):
                try:
                    if not self._settings_checked:
                        self._validate_server_settings()
                        self._settings_checked = True
                    self._reap_futures()
                    summaries = self.client.list_projects()
                    self._initialize_reason_checkpoints(summaries)
                    self._refresh_runtime_projects(summaries)
                    self._cancel_inactive_tasks(summaries)
                    if self.settings.runtime.persistent_solver:
                        self._reconcile_platform_completions(summaries)
                    self._reconcile_envs(summaries)
                    self._dispatch_available(summaries)
                    if not any(item.get("status") == "active" for item in summaries):
                        break
                except GraphError as exc:
                    LOG.warning("dispatcher graph request failed error=%s", exc)
                except Exception:
                    LOG.exception("dispatcher unexpected error")
                self._sleep(stop_event)
        finally:
            self.close()

    def _stop_requested(self, stop_event: threading.Event | None, deadline: float | None) -> bool:
        if stop_event is not None and stop_event.is_set():
            return True
        return deadline is not None and self.clock() >= deadline

    def _sleep(self, stop_event: threading.Event | None) -> None:
        interval = self.settings.runtime.interval_s
        if stop_event is not None:
            stop_event.wait(interval)
        else:
            time.sleep(interval)

    def run_startup_healthchecks(self) -> None:
        if self._startup_healthchecks_checked:
            return
        runtime = self.settings.runtime
        if runtime.worker_healthcheck == "disabled":
            LOG.info("skip startup worker healthchecks because worker_healthcheck=disabled")
            self._startup_healthchecks_checked = True
            return
        healthy = 0
        for worker in self.settings.workers:
            driver = get_driver(worker.type)
            health = driver.check_health(worker, timeout=runtime.healthcheck_timeout_s)
            if health.ok:
                healthy += 1
                LOG.info("worker healthy worker=%s", worker.name)
            else:
                LOG.warning("worker unhealthy worker=%s status=%s detail=%s", worker.name, health.status, health.detail)
        self._startup_healthchecks_checked = True
        if healthy == 0:
            raise RuntimeError("no healthy workers available")

    def _validate_server_settings(self) -> None:
        """校验服务端租约超时与 Dispatcher 心跳续租周期匹配。

        Worker 心跳续租间隔等于 dispatcher interval，因此租约超时必须大于 interval，否则续租前就可能过期；
        小于 2 倍 interval 时只警告，因为余量不足一次心跳周期，调度抖动可能造成租约误过期。
        """
        settings = self.client.settings()
        interval = self.settings.runtime.interval_s
        for name in ("intent_timeout", "reason_timeout"):
            value = float(settings.get(name, 0))
            if value <= interval:
                raise RuntimeError(f"server {name}={value}s must be greater than dispatcher interval={interval}s")
            if value < interval * 2:
                LOG.warning("server %s tight: %ss vs interval=%ss", name, value, interval)

    def _reap_futures(self) -> None:
        done = [future for future in list(self.futures) if future.done()]
        for future in done:
            task = self.futures.pop(future)
            try:
                outcome = future.result()
            except Exception:
                LOG.exception(
                    "task crashed project=%s task=%s worker=%s", task.project_id, task.task_type, task.worker_name
                )
                outcome = "failed"
            self._handle_outcome(task, outcome)
            if task.task_type == "solve":
                self._maybe_complete_on_platform(task.project_id, task.worker_name)
                self._solver_retry_after[task.project_id] = self.clock() + 2.0

    def _handle_outcome(self, task: RunningTask, outcome: str) -> None:
        if outcome != "success":
            LOG.warning(
                "task finished project=%s task=%s worker=%s outcome=%s",
                task.project_id,
                task.task_type,
                task.worker_name,
                outcome,
            )
        self._emit(
            "task_finished",
            {"project": task.project_id, "task": task.task_type, "worker": task.worker_name, "outcome": outcome},
        )
        if outcome == "unhealthy":
            self.worker_unhealthy_until[task.worker_name] = self.clock() + self.settings.runtime.unhealthy_retry_s
        else:
            self.worker_unhealthy_until.pop(task.worker_name, None)
        key = (task.project_id, task.task_type, task.worker_name)
        if outcome == "rejected":
            self.worker_rejected_until[key] = self.clock() + self.settings.runtime.rejected_retry_s
        else:
            self.worker_rejected_until.pop(key, None)
        if outcome == "success" and task.task_type == "reason":
            self.reason_checkpoints[task.project_id] = ReasonCheckpoint(
                fact_count=int(task.fact_count or 0),
                hint_count=int(task.hint_count or 0),
                open_intent_count=int(task.open_intent_count or 0),
            )

    def _initialize_reason_checkpoints(self, summaries: list[dict[str, Any]]) -> None:
        for summary in summaries:
            if summary.get("status") != "active":
                continue
            project_id = str(summary.get("id"))
            if project_id in self.reason_checkpoints:
                continue
            open_count = int(summary.get("working_intent_count", 0) or 0) + int(
                summary.get("unclaimed_intent_count", 0) or 0
            )
            if open_count == 0:
                continue
            self.reason_checkpoints[project_id] = ReasonCheckpoint(
                fact_count=int(summary.get("fact_count", 0) or 0),
                hint_count=int(summary.get("hint_count", 0) or 0),
                open_intent_count=open_count,
            )

    def _refresh_runtime_projects(self, summaries: list[dict[str, Any]]) -> None:
        active_ids = {str(item.get("id")) for item in summaries if item.get("status") == "active"}
        self.runtime_project_ids.intersection_update(active_ids)

    def _cancel_inactive_tasks(self, summaries: list[dict[str, Any]]) -> None:
        status_by_project = {str(item.get("id")): str(item.get("status")) for item in summaries}
        for task in list(self.futures.values()):
            status = status_by_project.get(task.project_id, "deleted")
            if status != "active":
                cancellation = task.cancellation
                if hasattr(cancellation, "cancel") and cancellation.cancel(status):  # type: ignore[attr-defined]
                    LOG.info(
                        "cancelling running task project=%s task=%s status=%s", task.project_id, task.task_type, status
                    )

    def _cancel_project_tasks(self, project_id: str, reason: str) -> None:
        """取消某项目正在运行的任务（用于环境槽位轮换，释放 Worker 与 Intent 租约）。"""
        for task in list(self.futures.values()):
            if task.project_id != project_id:
                continue
            cancellation = task.cancellation
            if hasattr(cancellation, "cancel") and cancellation.cancel(reason):  # type: ignore[attr-defined]
                LOG.info(
                    "cancelling running task project=%s task=%s reason=%s", task.project_id, task.task_type, reason
                )

    def _pick_env_candidate(self, candidates: list[str]) -> str:
        """选择最久未持有环境的候选在线题（从未持有优先），同分按配置顺序。"""
        order = {code: index for index, code in enumerate(self.online_codes)}
        return min(
            candidates,
            key=lambda code: (self._env_last_held.get(code, float("-inf")), order.get(code, 0)),
        )

    def _reconcile_envs(self, summaries: list[dict[str, Any]]) -> None:
        if self.env_controller is None:
            self._env_ready_codes = set(self._online_set)
            return
        active_ids = {str(item.get("id")) for item in summaries if item.get("status") == "active"}
        active_online = [code for code in self.online_codes if code in active_ids]
        holders = [code for code in self._env_holders if code in active_online]
        now = self.clock()
        for code in list(self._env_hold_started):
            if code not in active_online:
                del self._env_hold_started[code]
        for code in holders:
            self._env_hold_started.setdefault(code, now)
        max_online = self.env_controller.max_online
        pending = [code for code in active_online if code not in holders]
        max_hold = float(self.settings.runtime.env_slot_max_s)
        if max_hold > 0 and pending and holders:
            rotated_out: list[str] = []
            for code in list(holders):
                if not pending:
                    break
                if now - self._env_hold_started.get(code, now) < max_hold:
                    continue
                holders.remove(code)
                self._env_hold_started.pop(code, None)
                self._env_last_held[code] = now
                rotated_out.append(code)
                new_code = self._pick_env_candidate(pending)
                pending.remove(new_code)
                holders.append(new_code)
                self._env_hold_started[new_code] = now
            for code in rotated_out:
                self._cancel_project_tasks(code, "env_rotated")
        while len(holders) < max_online:
            candidates = [code for code in active_online if code not in holders]
            if not candidates:
                break
            new_code = self._pick_env_candidate(candidates)
            holders.append(new_code)
            self._env_hold_started.setdefault(new_code, now)
        self._env_holders = holders
        self.env_controller.reconcile(holders)
        view = self.env_controller.state_view()
        self._env_ready_codes = {code for code, state in view.items() if state.get("status") == "ready"}

    def _dispatch_available(self, summaries: list[dict[str, Any]]) -> None:
        runtime = self.settings.runtime
        if len(self.futures) >= runtime.max_workers:
            return
        active = [item for item in summaries if item.get("status") == "active"]
        if not active:
            return
        active_ids = {str(item.get("id")) for item in active}
        running = self._ordered_projects([item for item in active if str(item.get("id")) in self.runtime_project_ids])
        idle = self._ordered_projects([item for item in active if str(item.get("id")) not in self.runtime_project_ids])
        dispatched = True
        while dispatched and len(self.futures) < runtime.max_workers:
            dispatched = False
            for summary in running:
                if self._try_dispatch_project(summary):
                    dispatched = True
                    if len(self.futures) >= runtime.max_workers:
                        return
            if dispatched:
                continue
            if (
                runtime.max_running_projects > 0
                and self._running_project_count(active_ids) >= runtime.max_running_projects
            ):
                return
            for summary in idle:
                if (
                    runtime.max_running_projects > 0
                    and self._running_project_count(active_ids) >= runtime.max_running_projects
                ):
                    return
                if self._try_dispatch_project(summary):
                    dispatched = True
                    break

    def _ordered_projects(self, summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not summaries:
            return []
        ordered = sorted(summaries, key=lambda item: str(item.get("id")))
        offset = self.project_cursor % len(ordered)
        self.project_cursor += 1
        return ordered[offset:] + ordered[:offset]

    def _running_project_count(self, active_ids: set[str]) -> int:
        return len(self.runtime_project_ids & active_ids)

    def _reconcile_platform_completions(self, summaries: list[dict[str, Any]]) -> None:
        """持久模式独立于 worker 存活轮询平台完成状态；确认完成即完成项目并取消任务。"""
        now = self.clock()
        interval = self.settings.runtime.platform_check_s
        for summary in summaries:
            if summary.get("status") != "active":
                continue
            project_id = str(summary.get("id"))
            last = self._last_platform_check.get(project_id)
            if last is not None and now - last < interval:
                continue
            self._last_platform_check[project_id] = now
            if self._maybe_complete_on_platform(project_id, "dispatcher.reconciler"):
                self._cancel_project_tasks(project_id, "completed")

    def _maybe_complete_on_platform(self, project_id: str, worker_name: str) -> bool:
        """持久 solver 模式：平台确认完成后把图项目置为 completed；失败只记日志。"""
        if not callable(self.confirm_complete):
            return False
        try:
            confirmed = bool(self.confirm_complete(project_id))
        except Exception as exc:
            LOG.warning("platform confirmation failed project=%s error=%s", project_id, str(exc)[:200])
            return False
        if not confirmed:
            return False
        try:
            self.client.complete_project(project_id, ["origin"], "平台已确认挑战完成（persistent solver）", worker_name)
            LOG.info("completed project via platform confirmation project=%s", project_id)
            self._emit("project_completed", {"project": project_id, "worker": worker_name})
            return True
        except Exception as exc:
            LOG.info("complete project skipped project=%s error=%s", project_id, str(exc)[:160])
            return False

    def _try_dispatch_solve(self, project_id: str) -> bool:
        if self._project_running_task_count(project_id) >= 1:
            return False
        if self._solver_retry_after.get(project_id, 0.0) > self.clock():
            return False
        project = self.client.get_project(project_id)
        if project["project"].get("status") != "active":
            return False
        if self._maybe_complete_on_platform(project_id, "dispatcher.solver"):
            return False
        worker, _blocked = self._select_worker(project_id, "solve")
        if worker is None:
            return False
        export_yaml = str(self.client.export(project_id, "yaml"))
        cancellation = TaskCancellation()
        try:
            future = self.executor.submit(
                run_solve_task,
                self.settings,
                self.client,
                self.backend,
                project,
                export_yaml,
                worker,
                cancellation,
                confirm_complete=self.confirm_complete,
            )
        except Exception:
            LOG.exception("failed to submit solve task project=%s", project_id)
            return False
        self.futures[future] = RunningTask(project_id, "solve", worker.name, cancellation)
        self.runtime_project_ids.add(project_id)
        LOG.info("dispatched solve project=%s worker=%s", project_id, worker.name)
        self._emit("task_dispatched", {"project": project_id, "task": "solve", "worker": worker.name})
        return True

    def _try_dispatch_project(self, summary: dict[str, Any]) -> bool:
        project_id = str(summary.get("id"))
        if project_id in self._online_set and project_id not in self._env_ready_codes:
            return False
        runtime = self.settings.runtime
        if runtime.persistent_solver:
            return self._try_dispatch_solve(project_id)
        if self._project_running_task_count(project_id) >= runtime.max_project_workers:
            return False
        project = self.client.get_project(project_id)
        if project["project"].get("status") != "active":
            return False
        if self._is_initial_project(project):
            if project["project"].get("reason") is not None:
                return False
            if self._project_requires_bootstrap(project):
                return self._dispatch_initial_project(project)
            export_yaml = self.client.export(project_id, "yaml")
            return self._dispatch_reason(project, str(export_yaml), "initial")
        if project["project"].get("reason") is None:
            trigger = self._reason_trigger(project)
            if trigger is not None:
                export_yaml = self.client.export(project_id, "yaml")
                return self._dispatch_reason(project, str(export_yaml), trigger)
        unclaimed = self._unclaimed_intents(project_id, project)
        if unclaimed:
            newest = max(unclaimed, key=lambda intent: (str(intent.get("created_at") or ""), str(intent.get("id"))))
            export_yaml = self.client.export(project_id, "yaml")
            return self._dispatch_explore(project, str(export_yaml), newest)
        return False

    def _unclaimed_intents(self, project_id: str, project: dict[str, Any]) -> list[dict[str, Any]]:
        running_ids = self._project_running_explore_intents(project_id)
        return [
            intent
            for intent in project.get("intents", [])
            if intent.get("to") is None
            and intent.get("worker") is None
            and intent.get("id") not in running_ids
            and not self._is_bootstrap_intent(intent)
        ]

    def _project_running_task_count(self, project_id: str) -> int:
        return sum(1 for task in list(self.futures.values()) if task.project_id == project_id)

    def _project_running_explore_intents(self, project_id: str) -> set[str]:
        return {
            str(task.intent_id)
            for task in list(self.futures.values())
            if task.project_id == project_id and task.task_type == "explore" and task.intent_id is not None
        }

    def _project_has_running_bootstrap(self, project_id: str) -> bool:
        return any(
            task.project_id == project_id and task.task_type == "bootstrap" for task in list(self.futures.values())
        )

    def _is_bootstrap_intent(self, intent: dict[str, Any]) -> bool:
        return (
            intent.get("description") == BOOTSTRAP_DESCRIPTION
            and intent.get("creator") == BOOTSTRAP_CREATOR
            and intent.get("from") == ["origin"]
            and intent.get("to") is None
        )

    def _get_bootstrap_intent(self, project: dict[str, Any]) -> dict[str, Any] | None:
        intents = [intent for intent in project.get("intents", []) if self._is_bootstrap_intent(intent)]
        if not intents:
            return None
        intents.sort(
            key=lambda intent: (intent.get("worker") is not None, str(intent.get("created_at")), str(intent.get("id")))
        )
        return intents[0]

    def _is_initial_project(self, project: dict[str, Any]) -> bool:
        facts = project.get("facts", [])
        fact_ids = {str(fact.get("id")) for fact in facts}
        if fact_ids != {"origin", "goal"} or len(facts) != 2:
            return False
        intents = project.get("intents", [])
        if not intents:
            return True
        return all(self._is_bootstrap_intent(intent) for intent in intents)

    def _project_requires_bootstrap(self, project: dict[str, Any]) -> bool:
        if not project["project"].get("bootstrap_enabled"):
            return False
        if self._get_bootstrap_intent(project) is not None:
            return True
        return any("bootstrap" in worker.task_types for worker in self.settings.workers)

    def _create_bootstrap_intent(self, project_id: str) -> dict[str, Any] | None:
        response = self.client.create_intent_api(project_id, ["origin"], BOOTSTRAP_DESCRIPTION, BOOTSTRAP_CREATOR)
        if response.status_code == 403:
            return None
        if not response.ok or not isinstance(response.data, dict):
            LOG.warning("bootstrap intent create failed project=%s status=%s", project_id, response.status_code)
            return None
        LOG.info("created bootstrap intent project=%s", project_id)
        return response.data

    def _dispatch_initial_project(self, project: dict[str, Any]) -> bool:
        project_id = str(project["project"]["id"])
        intent = self._get_bootstrap_intent(project)
        if intent is None:
            intent = self._create_bootstrap_intent(project_id)
            if intent is None:
                return False
        if self._project_has_running_bootstrap(project_id) or intent.get("worker") is not None:
            return False
        return self._dispatch_bootstrap(project, intent)

    def _reason_trigger(self, project: dict[str, Any]) -> str | None:
        project_id = str(project["project"]["id"])
        open_count = sum(1 for intent in project.get("intents", []) if intent.get("to") is None)
        checkpoint = self.reason_checkpoints.get(project_id)
        if checkpoint is None:
            return "initial"
        changes: list[str] = []
        if len(project.get("facts", [])) > checkpoint.fact_count:
            changes.append(f"facts:{checkpoint.fact_count}->{len(project.get('facts', []))}")
        if len(project.get("hints", [])) > checkpoint.hint_count:
            changes.append(f"hints:{checkpoint.hint_count}->{len(project.get('hints', []))}")
        if checkpoint.open_intent_count > 0 and open_count == 0:
            changes.append(f"open_intents:{checkpoint.open_intent_count}->0")
        return ",".join(changes) if changes else None

    def _select_worker(self, project_id: str, task_type: str) -> tuple[WorkerConfig | None, dict[str, list[str]]]:
        now = self.clock()
        counts = self._worker_counts()
        candidates: list[WorkerConfig] = []
        blocked_busy: list[str] = []
        blocked_unhealthy: list[str] = []
        blocked_rejected: list[str] = []
        for worker in self.settings.workers:
            if task_type not in worker.task_types:
                continue
            running = counts.get(worker.name, 0)
            if running >= worker.max_running:
                blocked_busy.append(f"{worker.name}({running}/{worker.max_running})")
                continue
            if self.worker_unhealthy_until.get(worker.name, 0.0) > now:
                blocked_unhealthy.append(worker.name)
                continue
            if self.worker_rejected_until.get((project_id, task_type, worker.name), 0.0) > now:
                blocked_rejected.append(worker.name)
                continue
            candidates.append(worker)
        ordered = choose_worker(candidates, counts)
        details = {
            "blocked_busy": blocked_busy,
            "blocked_unhealthy": blocked_unhealthy,
            "blocked_rejected": blocked_rejected,
        }
        return (ordered[0] if ordered else None), details

    def _worker_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for task in list(self.futures.values()):
            counts[task.worker_name] = counts.get(task.worker_name, 0) + 1
        return counts

    def _dispatch_bootstrap(self, project: dict[str, Any], intent: dict[str, Any]) -> bool:
        project_id = str(project["project"]["id"])
        intent_id = str(intent["id"])
        worker, _blocked = self._select_worker(project_id, "bootstrap")
        if worker is None:
            return False
        claim = self.client.heartbeat_api(project_id, intent_id, worker.name)
        if not claim.ok:
            return False
        cancellation = TaskCancellation()
        try:
            future = self.executor.submit(
                run_bootstrap_task,
                self.settings,
                self.client,
                self.backend,
                project,
                intent,
                worker,
                cancellation,
                confirm_complete=self.confirm_complete,
            )
        except Exception:
            LOG.exception("failed to submit bootstrap task project=%s", project_id)
            best_effort_release(self.client, project_id, intent_id, worker.name)
            return False
        self.futures[future] = RunningTask(project_id, "bootstrap", worker.name, cancellation, intent_id=intent_id)
        self.runtime_project_ids.add(project_id)
        LOG.info("dispatched bootstrap project=%s intent=%s worker=%s", project_id, intent_id, worker.name)
        self._emit(
            "task_dispatched", {"project": project_id, "task": "bootstrap", "worker": worker.name, "intent": intent_id}
        )
        return True

    def _dispatch_reason(self, project: dict[str, Any], export_yaml: str, trigger: str) -> bool:
        project_id = str(project["project"]["id"])
        worker, _blocked = self._select_worker(project_id, "reason")
        if worker is None:
            return False
        claim = self.client.claim_reason_api(project_id, worker.name, trigger)
        if not claim.ok:
            return False
        cancellation = TaskCancellation()
        open_count = sum(1 for intent in project.get("intents", []) if intent.get("to") is None)
        try:
            future = self.executor.submit(
                run_reason_task,
                self.settings,
                self.client,
                self.backend,
                project,
                export_yaml,
                worker,
                cancellation,
                confirm_complete=self.confirm_complete,
            )
        except Exception:
            LOG.exception("failed to submit reason task project=%s", project_id)
            self.client.release_reason_api(project_id, worker.name)
            return False
        self.futures[future] = RunningTask(
            project_id,
            "reason",
            worker.name,
            cancellation,
            fact_count=len(project.get("facts", [])),
            hint_count=len(project.get("hints", [])),
            open_intent_count=open_count,
        )
        self.runtime_project_ids.add(project_id)
        LOG.info("dispatched reason project=%s worker=%s trigger=%s", project_id, worker.name, trigger)
        self._emit(
            "task_dispatched", {"project": project_id, "task": "reason", "worker": worker.name, "trigger": trigger}
        )
        return True

    def _dispatch_explore(self, project: dict[str, Any], export_yaml: str, intent: dict[str, Any]) -> bool:
        project_id = str(project["project"]["id"])
        intent_id = str(intent["id"])
        worker, _blocked = self._select_worker(project_id, "explore")
        if worker is None:
            return False
        claim = self.client.heartbeat_api(project_id, intent_id, worker.name)
        if not claim.ok:
            return False
        cancellation = TaskCancellation()
        try:
            future = self.executor.submit(
                run_explore_task,
                self.settings,
                self.client,
                self.backend,
                project,
                export_yaml,
                intent,
                worker,
                cancellation,
                confirm_complete=self.confirm_complete,
            )
        except Exception:
            LOG.exception("failed to submit explore task project=%s", project_id)
            best_effort_release(self.client, project_id, intent_id, worker.name)
            return False
        self.futures[future] = RunningTask(project_id, "explore", worker.name, cancellation, intent_id=intent_id)
        self.runtime_project_ids.add(project_id)
        LOG.info("dispatched explore project=%s intent=%s worker=%s", project_id, intent_id, worker.name)
        self._emit(
            "task_dispatched", {"project": project_id, "task": "explore", "worker": worker.name, "intent": intent_id}
        )
        return True
