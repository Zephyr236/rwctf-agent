"""一次 attempt 的编排：启动图服务、模型网关、平台代理、Dispatcher 与 solver，
等待完成/截止并生成 report.json（INV-13 环境参数全部来自 EnvConfig 注入）。"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from arena.config import EnvConfig
from arena.dispatcher.allocator import SolverAllocator
from arena.dispatcher.envcontrol import OnlineEnvController
from arena.dispatcher.loop import Dispatcher
from arena.gateway import ModelClient, ModelGateway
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
    """把平台返回的附件路径规整为 staging 内安全相对路径；剔除 .. 等段防止目录穿越。"""
    parts = [part for part in Path(path).parts if part not in ("/", "", ".", "..")]
    if not parts:
        return Path("unnamed")
    return Path(*parts)


def build_challenge_brief(challenge: ChallengeMeta, files: list[tuple[str, int]]) -> str:
    """生成 solver 看到的题面简报（基本信息、描述、附件清单与目标地址）。"""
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
    """生成 goal Fact 文本，包含平台要求的正确 flag 数量。"""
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


def _solver_env(
    config: EnvConfig,
    *,
    graph_url: str,
    gateway_url: str,
    platform_proxy_url: str,
    deadline: float,
    source_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """构造 solver 最小环境：基础变量 + ARENA_* 参数 + 目标代理；平台 token 不进入 solver（INV-8）。"""
    inherited = os.environ if source_env is None else source_env
    env = {key: inherited[key] for key in BASE_ENV_KEYS if key in inherited}
    target_proxy = inherited.get("ARENA_TARGET_PROXY", "").strip()
    if target_proxy:
        # 仅 solver 的在线靶机流量走注入的目标代理；runner 自身访问平台/模型不经此代理。
        for key in PROXY_ENV_KEYS:
            env[key] = target_proxy
    env.update(
        {
            "ARENA_GRAPH_URL": graph_url,
            "ARENA_GATEWAY_URL": gateway_url,
            "ARENA_MODEL_NAME": config.model.name,
            "ARENA_PLATFORM_PROXY_URL": platform_proxy_url,
            "ARENA_ATTEMPT_DEADLINE": repr(deadline),
            "ARENA_BOOTSTRAP_TIMEOUT_S": str(config.solver.bootstrap_timeout_s),
            "ARENA_EXPLORE_TIMEOUT_S": str(config.solver.explore_timeout_s),
            "ARENA_REASON_TIMEOUT_S": str(config.solver.reason_timeout_s),
            "ARENA_WRAP_TIMEOUT_S": str(config.solver.wrap_timeout_s),
            "ARENA_HEARTBEAT_INTERVAL_S": str(config.solver.heartbeat_interval_s),
            "ARENA_MAX_TURNS": str(config.solver.max_turns),
            "ARENA_BASH_AUTO_BG_S": str(config.solver.bash_auto_bg_s),
            "ARENA_BASH_MAX_TIMEOUT_S": str(config.solver.bash_max_timeout_s),
            "ARENA_IDLE_BACKOFF_S": str(config.solver.idle_backoff_s),
            "ARENA_JOBS_LIMIT": str(config.solver.jobs_limit),
            "ARENA_MODEL_TIMEOUT_S": str(config.model.timeout_s),
        }
    )
    _merge_no_proxy(env)
    return env


def _prepare_workdir(staging: Path, code: str, workdir: Path) -> None:
    """为 solver lane 准备独立工作目录并复制题面/附件。"""
    workdir.mkdir(parents=True, exist_ok=True)
    source = staging / code
    if source.exists():
        shutil.copytree(source, workdir, dirs_exist_ok=True)


def _stage_challenges(
    platform_client: PlatformClient,
    graph_client: GraphClient,
    staging: Path,
    challenges: list[ChallengeMeta],
    runlog: Callable[[str, dict[str, Any] | None], None],
) -> None:
    """下载每题附件、写 challenge.md，并创建包含 origin/goal 的图项目。"""
    for challenge in challenges:
        staging_dir = staging / challenge.code
        staging_dir.mkdir(parents=True, exist_ok=True)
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
            dest = staging_dir / "files" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            downloaded.append((str(rel), len(data)))
        brief = build_challenge_brief(challenge, downloaded)
        (staging_dir / "challenge.md").write_text(brief, encoding="utf-8")
        graph_client.create_project(
            challenge.code, challenge.title or challenge.code, origin=brief, goal=build_goal(challenge)
        )


def _wait_for_completion(
    graph_client: GraphClient,
    challenges: list[ChallengeMeta],
    stop_event: threading.Event,
    deadline: float,
    poll_interval_s: float,
    clock: Callable[[], float],
) -> str:
    """轮询所有项目状态直到全部 completed、收到停止信号或到达 deadline。"""
    while True:
        if stop_event.is_set():
            return "stopped"
        if clock() >= deadline:
            return "deadline"
        all_done = True
        for challenge in challenges:
            try:
                detail = graph_client.get_project(challenge.code)
            except GraphError:
                all_done = False
                break
            if detail["project"]["status"] != "completed":
                all_done = False
                break
        if all_done:
            return "completed"
        stop_event.wait(min(poll_interval_s, max(0.01, deadline - clock())))


def _snapshot_view(probe: ResourceProbe) -> dict[str, object]:
    """取结束时的资源快照写入报告；失败返回空字典，不影响收尾。"""
    try:
        return probe.snapshot().to_dict()
    except Exception:
        return {}


def _scrub_runtime_secrets() -> None:
    """从 runner 环境变量中移除平台/模型凭据，避免被 solver 子进程继承。

    容器内 solver 以非 root uid 运行（/proc/1/environ 仅 root 可读），同时从 os.environ 清除；注意
    os.environ.pop 不会改写内核对初始 /proc/1/environ 内存块，隔离依赖非 root 权限边界。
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
    """生成环境 Hint 回调：环境重建/启动提示时调用平台查询并追加当前 container_addr 后写入图。"""

    def add_env_hint(code: str, content: str, creator: str) -> None:
        try:
            if content.startswith("环境已重新创建") or content.startswith("环境启动"):
                info = _challenge_target(platform_client, code)
                if info.get("container_addr"):
                    content = f"{content} 当前 container_addr={', '.join(info['container_addr'])}"
            graph_client.add_hint(code, content, creator)
        except GraphError:
            return

    return add_env_hint


def _secure_file(path: Path) -> None:
    """把运行产物文件收紧为仅 runner(owner) 可读写，避免其他 uid 的 solver 读取。"""
    try:
        path.chmod(0o600)
    except OSError:
        return


def _prepare_run_dir(runs_dir: str, run_id: str) -> Path:
    """创建 run 目录与受限权限：目录可穿越（solver 进入 work/），产物文件仅 runner 可读写。"""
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
    """编排一次 attempt：启动本地服务、Dispatcher 与 solver，等待完成/截止/停止并写 report.json。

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
    dispatcher: Dispatcher | None = None
    allocator: SolverAllocator | None = None
    env_controller: OnlineEnvController | None = None
    status = "error"
    try:
        graph_url = graph_server.start()
        graph_client = GraphClient(graph_url)
        gateway = ModelGateway(config.model)
        gateway_url = gateway.start()
        model_client = ModelClient(gateway_url, config.model.name, timeout_s=config.model.timeout_s, priority=True)
        platform_client = platform or ArenaPlatformClient(config.solver_api_base, config.solver_token)
        proxy_server = PlatformProxyServer(platform_client, on_event=runlog)
        platform_proxy_url = proxy_server.start()
        challenges = platform_client.list_challenges()
        if not challenges:
            raise RuntimeError("no challenges returned by the platform")
        runlog("run_started", {"run_id": run_id, "challenges": len(challenges), "deadline": deadline})
        staging = run_dir / "staging"
        _stage_challenges(platform_client, graph_client, staging, challenges, runlog)

        probe = make_probe(config.resource_probe)
        solver_env = _solver_env(
            config,
            graph_url=graph_url,
            gateway_url=gateway_url,
            platform_proxy_url=platform_proxy_url,
            deadline=deadline,
        )
        allocator = SolverAllocator(
            solver_env=solver_env,
            python_executable=sys.executable,
            repo_root=Path(__file__).resolve().parent.parent,
            work_root=run_dir / "work",
            probe=probe,
            config=config.dispatcher,
            challenge_order=[challenge.code for challenge in challenges],
            prepare_workdir=lambda code, path: _prepare_workdir(staging, code, path),
            clock=clock,
            on_event=runlog,
        )

        add_env_hint = _make_env_hint(platform_client, graph_client)
        env_controller = OnlineEnvController(
            platform_client,
            max_online=config.limits.max_online_envs,
            env_duration_s=config.limits.env_duration_s,
            retry_s=config.dispatcher.env_retry_s,
            clock=clock,
            on_event=runlog,
            on_hint=add_env_hint,
        )
        dispatcher = Dispatcher(
            config=config.dispatcher,
            challenges=challenges,
            graph=graph_client,
            model_client=model_client,
            probe=probe,
            allocator=allocator,
            env_controller=env_controller,
            run_started_at=started,
            deadline=deadline,
            runlog=runlog,
            dispatcher_json_path=run_dir / "dispatcher.json",
            solved_provider=lambda: _platform_completed(platform_client, challenges),
            clock=clock,
            log=log,
        )
        dispatcher.start()

        status = _wait_for_completion(graph_client, challenges, stop_event, deadline, poll_interval_s, clock)

        last_allocation = dispatcher.last_allocation
        dispatcher.stop()
        dispatcher = None
        allocator.stop_all()
        env_controller.close_all()
        finished = clock()
        platform_completed = _platform_completed(platform_client, challenges)
        challenge_results = _collect_results(graph_client, challenges, platform_completed)
        solved = sum(1 for item in challenge_results if item["status"] == "completed")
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
            "last_allocation": last_allocation,
        }
        report_file = run_dir / "report.json"
        report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        _secure_file(report_file)
        runlog("run_finished", {"status": status, "solved": solved, "total": len(challenges)})
        log(f"run finished: status={status} solved={solved}/{len(challenges)} dir={run_dir}")
        return report
    finally:
        if dispatcher is not None:
            dispatcher.stop()
        if allocator is not None:
            allocator.stop_all()
        if env_controller is not None:
            env_controller.close_all()
        if proxy_server is not None:
            proxy_server.stop()
        if gateway is not None:
            gateway.stop()
        graph_server.stop()
        store.close()
