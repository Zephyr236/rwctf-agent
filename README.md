# rwctf-agent

Autonomous **Competition Agent** for the **Real World CTF Agent Challenge** (Cyber Arena, 智能体挑战赛).

The project splits into an **invariant core** (Dispatcher, Solvers, Challenge Graph, Model Gateway, protocol and rules)
and an **injected variable layer** (Environment Profile, Platform Adapter, Resource Probe) so switching between the
pre-test environment and the real competition only changes injected configuration / adapters, not the core.

## Documentation

- `docs/glossary.md` — 术语表（中英文对照；开发智能体 Coding Agent / 参赛智能体 Competition Agent 等）。
- `docs/plan.md` — 项目完整计划（架构、协议、CI 门禁、里程碑）。
- `docs/environments.md` — 环境档案与变量注入（EnvConfig、Platform Adapter、Resource Probe、环境变量名）。
- `docs/business.md` — 业务文档（模块职责、测试设计原则）。
- `docs/rules-invariants.md` — 比赛规则不变量（INV-1…INV-13）。
- `docs/anti-cheat.md` — 反作弊检测标准。
- `docs/comment-policy.md` — 注释规范。
- `docs/mistake-ledger.md` — 重复犯错记录（运行数据分析维护，Agent 5 的依据）。
- `docs/observations.md` — 每次测评运行中的观察记录与待修复项（含 ctr-2 发现的完成校验问题）。
- `docs/improvement-plan.md` — 基于测评数据的改进策略、优先级与 A/B/C 验证实验设计。
- `browser-use-cyber-arena.md` — 开发智能体在 interactive 测试环境用 browser-use 操作平台的操作手册
  （参赛智能体运行时不使用 browser-use）。

## Quickstart (development)

Requires Python >= 3.12. Runtime has no third-party dependencies; tests/lint need pytest, pytest-cov and ruff.

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python pytest pytest-cov ruff

# checks (same as CI static job)
.venv/bin/ruff check arena scripts tests
.venv/bin/ruff format --check arena scripts tests
.venv/bin/python scripts/lint_rules.py
.venv/bin/python scripts/secret_scan.py

# tests + coverage gate (>= 95% on arena)
.venv/bin/pytest -q --cov=arena --cov-report=term-missing

# mutation testing gate
.venv/bin/python scripts/mutation_test.py --threshold 0.8 --limit-per-module 12 --timeout 60
```

## Running an attempt (Competition Agent runtime)

All environment-specific values are injected via environment variables (names in `docs/environments.md` §7).
Never commit credentials; use environment variables or files outside the repository (`*_FILE`).

```bash
# configure ARENA_* variables (model config, solver API + token, limits, resource probe, ...)
python scripts/preflight.py          # development-side checks
python scripts/run_attempt.py        # starts Graph Store, Model Gateway, Dispatcher and Solvers
# optional: shorter window for development
python scripts/run_attempt.py --minutes 30 --run-id dev-short
```

Runtime outputs go to `ARENA_RUNS_DIR/<run-id>/`: `graph.db`, `runlog.jsonl`, `dispatcher.json`, per-lane work
directories under `work/`, and `report.json`.

For the pre-test environment (`local-interactive`), the **Coding Agent** prepares the attempt using
`browser-use-cyber-arena.md` (create attempt, start access, read the solver token), injects the credentials and
network proxy env variables, then starts the runtime entry point above. In `hosted` mode the platform launches the
same entry point with injected configuration.

## CI (`.github/workflows/ci.yml`)

- `static`: ruff lint + format check, custom lint rules (`scripts/lint_rules.py`), secret scan (`scripts/secret_scan.py`).
- `test`: pytest + coverage >= 95%.
- `mutation`: AST mutation testing, score >= 80%.
- `llm-review`: five LLM review agents (`scripts/ci_agents.py`) using `docs/business.md`,
  `docs/rules-invariants.md`, `docs/anti-cheat.md`, `docs/comment-policy.md`, `docs/mistake-ledger.md`
  (requires repository secret `ARENA_MODEL_API_KEY`; model name/base URL from repository variables or defaults).

## Running in Docker (recommended for tests)

The Competition Agent is a single container: the Coding Agent prepares the attempt/access on the host, writes a
0600 env file, and starts the container; inside the container only the runtime entry point runs (no browser-use /
participant API).

```bash
docker build -t rwctf-agent:dev .
# write /root/arena-run.env with ARENA_* variables (never commit it; include ARENA_TARGET_PROXY if targets need
# the SOCKS5 tunnel; do NOT include browser/console steps in the container)
docker run --rm --network host --memory=5g --memory-swap=6g --cpus=4 \
  --env-file /root/arena-run.env -v /root/arena-runs/ctr-1:/data \
  rwctf-agent:dev --minutes 30 --run-id ctr-1
```

- Image: Python 3.14 + common CTF tools (gcc/gdb/binutils, pwntools, tshark/tcpdump, radare2, sqlmap, nmap, node,
  JDK headless, curl/wget/openssl/zip/7z, socat/nc, patchelf ...), see `Dockerfile`.
- Inside the container `ARENA_RESOURCE_PROBE` defaults to `cgroup`; memory limits set by `--memory` are what the
  Dispatcher sees (reclaimable file cache is credited back; swap is reported but never counted in the allocation
  budget). The memory gate is dynamic: reserve = 8% of the limit (256–1024MB), per-solver estimate = measured average
  solver RSS × 1.5 (min 64MB); `ARENA_MEMORY_RESERVE_MB`/`ARENA_PER_SOLVER_MB` can override (0 = auto).
  Solver processes get a higher OOM score than the runner so a spike kills a solver, not the whole run.
  `ARENA_RUNS_DIR` defaults to `/data/runs`; mount `/data` to keep logs/work/report on the host.
- Solver child processes are spawned inside the same container; host OS is protected from untrusted challenge
  binaries. Model key/platform token are injected at run time via `--env-file`, never baked into the image.
- Interactive helper (development side, on host): run browser-use / platform API to create attempt, start access,
  read the solver token, then put values into the env file and start the container.
- Formal competition uses the same image/entrypoint; the platform injects configuration and runs the container.
