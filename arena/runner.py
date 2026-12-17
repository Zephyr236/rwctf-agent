"""一次 attempt 的编排：启动图服务、模型网关、平台代理与 Cairn 风格 Dispatcher，
等待完成/截止并生成 report.json（INV-13 环境参数全部来自 EnvConfig 注入）。"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from arena.config import EnvConfig
from arena.dispatcher.envcontrol import HINT_ENV_RECREATED, OnlineEnvController
from arena.dispatcher.runtime.workspace import ProjectWorkspace
from arena.dispatcher.scheduler.loop import DispatcherLoop
from arena.gateway import ModelGateway
from arena.graph.client import GraphClient
from arena.graph.server import GraphServer
from arena.graph.store import GraphError, GraphStore
from arena.platform.arena import ArenaPlatformClient
from arena.platform.base import ChallengeMeta, PlatformClient, PlatformError
from arena.platform.proxy import PlatformProxyServer
from arena.resources import ResourceProbe, make_probe

LOCAL_HOSTS = "127.0.0.1,localhost"
BASE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "USER", "SHELL", "TERM")
PROXY_ENV_KEYS = ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_relpath(path: str) -> Path:
    """把平台返回的附件路径规整为 workspace 内安全相对路径；剔除 .. 等段防止目录穿越。"""
    parts = [part for part in Path(path).parts if part not in ("/", "", ".", "..")]
    if not parts:
        return Path("unnamed")
    return Path(*parts)


def build_challenge_brief(challenge: ChallengeMeta, files: list[tuple[str, int]]) -> str:
    """生成 Worker 看到的题面简报（基本信息、描述与附件清单）。"""
    lines = [
        f"# {challenge.title}",
        f"- code: {challenge.code}",
        f"- category: {challenge.category or '-'}",
        f"- tags: {', '.join(challenge.tags) or '-'}",
        f"- type: {'online' if challenge.online else 'offline'}",
        f"- points: {challenge.points}",
        f"- flag_count: {challenge.flag_count}",
    ]
    if challenge.container_addr:
        lines.append(f"- target_addr: {', '.join(challenge.container_addr)}")
    lines.extend(["", "## Description", challenge.description or "(no description)"])
    if files:
        lines.extend(["", "## Attachments"])
        for rel, size in files:
            lines.append(f"- files/{rel} ({size} bytes)")
    return "\n".join(lines) + "\n"


def build_goal(challenge: ChallengeMeta) -> str:
    """生成 goal Fact 文本：提交正确 flag 并通过平台校验使本题完成。"""
    if challenge.flag_count > 0:
        return f"提交正确 flag 并通过平台校验，使本题完成（需要正确 flag 数: {challenge.flag_count}）"
    return "提交正确 flag 并通过平台校验，使本题完成"


def _merge_no_proxy(env: dict[str, str]) -> dict[str, str]:
    """把本地地址补进 NO_PROXY，避免本地图/网关/代理请求被外部代理接管。"""
    current = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parts = [part.strip() for part in current.split(",") if part.strip()]
    for host in LOCAL_HOSTS.split(","):
        if host not in parts:
            parts.append(host)
    merged = ",".join(parts)
    env["NO_PROXY"] = merged
    env["no_proxy"] = merged
    return env


def _worker_env(
    config: EnvConfig,
    *,
    gateway_url: str,
    platform_proxy_url: str,
    deadline: float,
    source_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """构造 Worker 最小环境：基础变量 + 本地网关/平台代理/目标代理 + CLI 参数；不含任何 token/key。"""
    inherited = os.environ if source_env is None else source_env
    env = {key: inherited[key] for key in BASE_ENV_KEYS if key in inherited}
    target_proxy = inherited.get("ARENA_TARGET_PROXY", "").strip()
    if target_proxy:
        for key in PROXY_ENV_KEYS:
            env[key] = target_proxy
    repo_root = str(Path(__file__).resolve().parent.parent)
    env.update(
        {
            "ARENA_GATEWAY_URL": gateway_url,
            "ARENA_MODEL_NAME": config.model.name,
            # Worker 客户端超时必须覆盖 gateway 排队/上游超时/重试；任务本身由外层任务超时终止进程。
            "ARENA_MODEL_TIMEOUT_S": str(max(660.0, config.model.timeout_s * (config.model.max_retries + 1) + 120.0)),
            "ARENA_PLATFORM_PROXY_URL": platform_proxy_url,
            "ARENA_ATTEMPT_DEADLINE": repr(deadline),
            "ARENA_BASH_AUTO_BG_S": str(config.worker_cli.bash_auto_bg_s),
            "ARENA_BASH_MAX_TIMEOUT_S": str(config.worker_cli.bash_max_timeout_s),
            "ARENA_JOBS_LIMIT": str(config.worker_cli.jobs_limit),
            "ARENA_MAX_TURNS": str(config.worker_cli.max_turns),
            "PYTHONPATH": repo_root,
            "PYTHONUNBUFFERED": "1",
        }
    )
    _merge_no_proxy(env)
    return env


def _stage_challenges(
    platform_client: PlatformClient,
    graph_client: GraphClient,
    backend: ProjectWorkspace,
    challenges: list[ChallengeMeta],
    runlog: Callable[[str, dict[str, Any] | None], None],
) -> None:
    """下载每题附件到隔离 workspace，并创建包含 origin/goal 的图项目。"""
    for challenge in challenges:
        workspace = Path(backend.ensure_running(challenge.code))
        downloaded: list[tuple[str, int]] = []
        try:
            entries = platform_client.list_files(challenge.code)
        except PlatformError as exc:
            entries = []
            runlog("files_error", {"code": challenge.code, "error": str(exc)[:200]})
        for entry in entries:
            try:
                data = platform_client.download_file(challenge.code, entry)
            except PlatformError as exc:
                runlog("download_error", {"code": challenge.code, "path": entry.path, "error": str(exc)[:200]})
                continue
            rel = _safe_relpath(entry.path)
            dest = workspace / "files" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            downloaded.append((str(rel), len(data)))
        brief = build_challenge_brief(challenge, downloaded)
        (workspace / "challenge.md").write_text(brief, encoding="utf-8")
        backend.chown_tree(challenge.code)
        graph_client.create_project(
            challenge.code, challenge.title or challenge.code, origin=brief, goal=build_goal(challenge)
        )


def _snapshot_view(probe: ResourceProbe) -> dict[str, object]:
    """取结束时的资源快照写入报告；失败返回空字典，不影响收尾。"""
    try:
        return probe.snapshot().to_dict()
    except Exception:
        return {}


def _scrub_runtime_secrets() -> None:
    """从 runner 环境变量中移除平台/模型凭据，避免被 Worker 子进程继承。

    容器内 Worker 以各项目专属非 root uid 运行（/proc/1/environ 仅 root 可读），同时从 os.environ 清除；
    注意 os.environ.pop 不会改写内核初始 /proc/1/environ 内存块，隔离依赖非 root 权限边界。
    """
    for key in (
        "ARENA_SOLVER_TOKEN",
        "ARENA_SOLVER_TOKEN_FILE",
        "ARENA_MODEL_API_KEY",
        "ARENA_MODEL_API_KEY_FILE",
        "BENCHMARK_TOKEN",
    ):
        os.environ.pop(key, None)


def _make_env_hint(platform_client: PlatformClient, graph_client: GraphClient) -> Callable[[str, str, str], None]:
    """环境 Hint 回调：环境重建提示时查询平台并追加当前 container_addr 后写入图。"""

    def add_env_hint(code: str, content: str, creator: str) -> None:
        try:
            if content.startswith(HINT_ENV_RECREATED):
                info = _challenge_target(platform_client, code)
                if info.get("container_addr"):
                    content = f"{content} 当前 container_addr={', '.join(info['container_addr'])}"
            graph_client.add_hint(code, content, creator)
        except GraphError:
            return

    return add_env_hint


def _secure_file(path: Path) -> None:
    """把运行产物文件收紧为仅 runner(owner) 可读写，避免 Worker 读取。"""
    try:
        path.chmod(0o600)
    except OSError:
        return


def _prepare_run_dir(runs_dir: str, run_id: str) -> Path:
    """创建 run 目录与受限权限：目录可穿越（Worker 进入自己 workspace），产物文件仅 runner 可读写。"""
    run_dir = Path(runs_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        run_dir.chmod(0o711)
    _secure_file(run_dir / "runlog.jsonl")
    db_path = run_dir / "graph.db"
    if db_path.exists():
        _secure_file(db_path)
    return run_dir


def _make_runlog(path: Path) -> Callable[[str, dict[str, Any] | None], None]:
    lock = threading.Lock()

    def runlog(kind: str, payload: dict[str, Any] | None = None) -> None:
        record = {"ts": _utc_now(), "kind": kind}
        if payload:
            record.update(payload)
        _secure_file(path)
        with lock, open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    return runlog


def _challenge_target(platform_client: PlatformClient, code: str) -> dict[str, Any]:
    """查询单个题目的平台目标地址（用于环境重建 Hint）。"""
    lister = getattr(platform_client, "list_challenges", None)
    if callable(lister):
        try:
            for meta in lister():
                if meta.code == code:
                    return {
                        "container_addr": list(meta.container_addr),
                        "container_status": meta.container_status,
                    }
        except PlatformError:
            return {}
    return {}


def _platform_completed(platform_client: PlatformClient, challenges: list[ChallengeMeta]) -> set[str] | None:
    """向平台确认已完成题目集合；一次性查询所有题，平台不支持时返回 None。"""
    codes = [challenge.code for challenge in challenges]
    batch = getattr(platform_client, "completed_codes", None)
    if callable(batch):
        try:
            return set(batch(codes))
        except PlatformError:
            return None
    checker = getattr(platform_client, "challenge_completed", None)
    if callable(checker):
        try:
            return {code for code in codes if checker(code)}
        except PlatformError:
            return None
    lister = getattr(platform_client, "list_challenges", None)
    if callable(lister):
        try:
            return {meta.code for meta in lister() if meta.is_completed}
        except PlatformError:
            return None
    return None


def _collect_results(
    graph_client: GraphClient,
    challenges: list[ChallengeMeta],
    platform_completed: set[str] | None = None,
) -> list[dict[str, Any]]:
    """汇总每题平台确认/图状态与 fact/intent 数量用于 report.json。"""
    results: list[dict[str, Any]] = []
    for challenge in challenges:
        try:
            detail = graph_client.get_project(challenge.code)
            graph_status = detail["project"]["status"]
            fact_count = len(detail["facts"])
            intent_count = len(detail["intents"])
        except GraphError:
            graph_status, fact_count, intent_count = "unknown", 0, 0
        if platform_completed is not None:
            status = (
                "completed"
                if challenge.code in platform_completed
                else ("unverified_completed" if graph_status == "completed" else graph_status)
            )
        else:
            status = "unverified_completed" if graph_status == "completed" else graph_status
        results.append(
            {
                "code": challenge.code,
                "title": challenge.title,
                "online": challenge.online,
                "points": challenge.points,
                "status": status,
                "facts": fact_count,
                "intents": intent_count,
            }
        )
    return results


def _run_dispatcher(
    dispatcher: DispatcherLoop,
    *,
    stop_event: threading.Event,
    deadline: float,
    poll_interval_s: float,
    clock: Callable[[], float],
) -> None:
    """在后台线程运行调度循环，直到全部完成、用户停止或 deadline。"""
    dispatcher_stop = threading.Event()
    thread = threading.Thread(
        target=dispatcher.run,
        kwargs={"stop_event": dispatcher_stop, "deadline": deadline},
        daemon=True,
        name="arena-dispatcher",
    )
    thread.start()
    while thread.is_alive():
        if stop_event.is_set():
            dispatcher_stop.set()
        if clock() >= deadline:
            dispatcher_stop.set()
        thread.join(timeout=max(0.01, min(poll_interval_s, 1.0)))


def _wait_for_dispatcher(
    dispatcher: DispatcherLoop,
    *,
    stop_event: threading.Event,
    deadline: float,
    poll_interval_s: float,
    clock: Callable[[], float],
) -> None:
    _run_dispatcher(dispatcher, stop_event=stop_event, deadline=deadline, poll_interval_s=poll_interval_s, clock=clock)


def run_attempt(
    config: EnvConfig,
    *,
    minutes: float | None = None,
    run_id: str | None = None,
    platform: PlatformClient | None = None,
    log: Callable[[str], None] = print,
    clock: Callable[[], float] = time.time,
    stop_event: threading.Event | None = None,
    poll_interval_s: float = 0.2,
) -> dict[str, Any]:
    """编排一次 attempt：启动本地服务与确定性 Dispatcher，等待完成/截止/停止并写 report.json。

    finally 中关闭所有本地服务；平台环境由 env_controller.close_all() 负责回收。
    """
    config.validate()
    _scrub_runtime_secrets()
    stop_event = stop_event or threading.Event()
    started = clock()
    duration = config.limits.attempt_duration_s
    if minutes is not None:
        duration = max(1.0, min(duration, float(minutes) * 60.0))
    deadline = started + duration
    run_id = run_id or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    run_dir = _prepare_run_dir(config.runs_dir, run_id)
    runlog = _make_runlog(run_dir / "runlog.jsonl")
    store = GraphStore(run_dir / "graph.db")
    for name in ("graph.db", "graph.db-wal", "graph.db-shm"):
        _secure_file(run_dir / name)
    graph_server = GraphServer(store)
    gateway: ModelGateway | None = None
    proxy_server: PlatformProxyServer | None = None
    env_controller: OnlineEnvController | None = None
    dispatcher: DispatcherLoop | None = None
    status = "error"
    try:
        graph_url = graph_server.start()
        graph_client = GraphClient(graph_url)
        gateway = ModelGateway(config.model)
        gateway_url = gateway.start()
        platform_client = platform or ArenaPlatformClient(config.solver_api_base, config.solver_token)
        proxy_server = PlatformProxyServer(platform_client, on_event=runlog)
        platform_proxy_url = proxy_server.start()
        challenges = platform_client.list_challenges()
        if not challenges:
            raise RuntimeError("no challenges returned by the platform")
        runlog("run_started", {"run_id": run_id, "challenges": len(challenges), "deadline": deadline})
        workspaces_root = run_dir / "workspaces"
        workspaces_root.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            workspaces_root.chmod(0o711)
        backend = ProjectWorkspace(
            workspaces_root,
            solver_uid=config.solver_uid,
            solver_gid=config.solver_gid,
            term_grace_seconds=config.close_grace_s,
        )
        _stage_challenges(platform_client, graph_client, backend, challenges, runlog)
        worker_env = _worker_env(
            config, gateway_url=gateway_url, platform_proxy_url=platform_proxy_url, deadline=deadline
        )
        worker = replace(config.worker, env={**config.worker.env, **worker_env})
        settings = config.dispatch_settings(workers=(worker,))
        add_env_hint = _make_env_hint(platform_client, graph_client)
        env_controller = OnlineEnvController(
            platform_client,
            max_online=config.limits.max_online_envs,
            env_duration_s=config.limits.env_duration_s,
            retry_s=config.env_retry_s,
            clock=clock,
            on_event=runlog,
            on_hint=add_env_hint,
        )
        # 环境槽有限：按分值从高到低稳定排序在线题（分值相同按 code），优先给高分题分配环境。
        online_codes = [
            challenge.code
            for challenge in sorted(challenges, key=lambda item: (-item.points, item.code))
            if challenge.online
        ]
        dispatcher = DispatcherLoop(
            settings=settings,
            client=graph_client,
            backend=backend,
            confirm_complete=proxy_server.challenge_completed,
            env_controller=env_controller,
            online_codes=online_codes,
            on_event=runlog,
            log=log,
            clock=clock,
        )
        _wait_for_dispatcher(
            dispatcher, stop_event=stop_event, deadline=deadline, poll_interval_s=poll_interval_s, clock=clock
        )
        summaries = graph_client.list_projects()
        if summaries and all(item.get("status") == "completed" for item in summaries):
            status = "completed"
        elif stop_event.is_set():
            status = "stopped"
        else:
            status = "deadline"
        env_controller.close_all()
        env_controller = None
        finished = clock()
        platform_completed = _platform_completed(platform_client, challenges)
        challenge_results = _collect_results(graph_client, challenges, platform_completed)
        solved = sum(1 for item in challenge_results if item["status"] == "completed")
        probe = make_probe(config.resource_probe)
        resources_view = _snapshot_view(probe)
        report: dict[str, Any] = {
            "run_id": run_id,
            "status": status,
            "started_at": started,
            "finished_at": finished,
            "elapsed_s": finished - started,
            "attempt_deadline": deadline,
            "total": len(challenges),
            "solved": solved,
            "challenges": challenge_results,
            "gateway": gateway.stats.snapshot(),
            "platform_confirmed": platform_completed is not None,
            "resources": resources_view,
        }
        report_file = run_dir / "report.json"
        report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        _secure_file(report_file)
        runlog("run_finished", {"status": status, "solved": solved, "total": len(challenges)})
        log(f"run finished: status={status} solved={solved}/{len(challenges)} dir={run_dir}")
        return report
    finally:
        if env_controller is not None:
            env_controller.close_all()
        if proxy_server is not None:
            proxy_server.stop()
        if gateway is not None:
            gateway.stop()
        graph_server.stop()
        store.close()
