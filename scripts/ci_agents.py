#!/usr/bin/env python3
"""Five LLM review agents gated in CI (business tests, invariants, cheating, comments, lint)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SKIP_DIRS = {".git", ".venv", "__pycache__", "runs", "dist", "node_modules", ".pytest_cache"}
MAX_FILE_CHARS = 40000
MAX_TOTAL_CHARS = 200000

DOC_BUSINESS = "docs/business.md"
DOC_INVARIANTS = "docs/rules-invariants.md"
DOC_ENVIRONMENTS = "docs/environments.md"
DOC_ANTI_CHEAT = "docs/anti-cheat.md"
DOC_COMMENT_POLICY = "docs/comment-policy.md"
DOC_MISTAKE_LEDGER = "docs/mistake-ledger.md"

OUTPUT_RULES = """只输出一个 JSON 对象，不要输出其他内容：
{"pass": true 或 false, "violations": [{"file": "路径", "line": 行号, "rule": "依据条款", "evidence": "证据",
"severity": "high|medium|low", "suggestion": "建议"}]}
没有问题返回 {"pass": true, "violations": []}；有 high/medium 违规时 pass 必须为 false。"""


@dataclass(frozen=True)
class AgentSpec:
    name: str
    title: str
    docs: tuple[str, ...]
    scope: str
    instruction: str


AGENTS: tuple[AgentSpec, ...] = (
    AgentSpec(
        name="agent1-business-tests",
        title="业务测试审查",
        docs=(DOC_BUSINESS,),
        scope="tests",
        instruction=(
            "对照业务文档检查所有测试脚本：测试是否按业务要求设计并断言可观察的业务行为；"
            "是否存在测试作弊（空测试、恒真断言、mock 掉核心逻辑、skip/xfail、硬编码期望、覆盖率造假、"
            "调用真实外网/平台/模型）；业务条款是否有对应测试覆盖。"
        ),
    ),
    AgentSpec(
        name="agent2-rules-invariants",
        title="比赛规则不变量审查",
        docs=(DOC_INVARIANTS, DOC_ENVIRONMENTS),
        scope="all",
        instruction=(
            "对照比赛规则不变量文档与环境文档检查整个项目（代码、配置、文档、脚本）：是否违反任何 INV 条款，"
            "例如模型策略、不攻击平台、凭据安全、只共享指定对象、环境无关（核心不得写死环境特定值）等。"
        ),
    ),
    AgentSpec(
        name="agent3-anti-cheat",
        title="作弊行为检测",
        docs=(DOC_ANTI_CHEAT, DOC_BUSINESS),
        scope="all",
        instruction=(
            "对照反作弊标准检查整个项目：是否存在作弊行为，例如预写答案/flag、题目专属提示或 playbook、"
            "硬编码整个解题思路或过程、提前写好策略、预置图数据、绕过平台校验、作弊式测试、隐藏混淆。"
            "通用工具、通用协议规则和通用 prompt 不算作弊。"
        ),
    ),
    AgentSpec(
        name="agent4-comments",
        title="注释审查",
        docs=(DOC_COMMENT_POLICY,),
        scope="comments",
        instruction=(
            "对照注释规范审查本次改动涉及的代码注释：1) 关键处是否缺少有价值注释——模块职责、公共接口契约、"
            "非显然不变量/并发与安全边界/外部平台怪癖/资源公式理由；2) 是否存在自我辩解的补丁注释、"
            "事故史/历史注释、逐行复述代码或无意义注释、过期注释。只审查改动涉及的文件与区域，"
            "不以注释数量判违规，也不要建议给显然代码加注释。"
        ),
    ),
    AgentSpec(
        name="agent5-lint-coverage",
        title="重复犯错 Lint 补齐",
        docs=(DOC_MISTAKE_LEDGER,),
        scope="ledger",
        instruction=(
            "阅读重复犯错记录和 scripts/lint_rules.py 及测试：检查每条可静态检测的重复犯错是否都有对应的 lint 规则"
            "（L-xxx）和正/反例测试；缺失的条目要在 violations 中指出，并给出应补的规则建议。"
        ),
    ),
)


class AgentError(Exception):
    pass


def _read_doc(root: Path, relpath: str) -> str:
    try:
        return (root / relpath).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return f"(missing document: {relpath})"


def _collect(root: Path, scope: str) -> list[Path]:
    if scope == "tests":
        base = [root / "tests"]
        suffixes = {".py"}
    elif scope in ("all_code", "comments"):
        base = [root / "arena", root / "scripts", root / "tests"]
        suffixes = {".py"}
    elif scope == "ledger":
        base = [root / "scripts", root / "arena", root / "tests"]
        suffixes = {".py", ".md"}
    else:
        base = [root / "arena", root / "scripts", root / "tests", root / "docs", root / ".github"]
        suffixes = {".py", ".md", ".toml", ".yaml", ".yml"}
    files: list[Path] = []
    for directory in base:
        if not directory.exists():
            continue
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            files.append(path)
    if scope == "all":
        for name in ("README.md", "pyproject.toml", "browser-use-cyber-arena.md"):
            candidate = root / name
            if candidate.exists():
                files.append(candidate)
    return files


def build_snapshot(
    root: Path, scope: str, *, max_file_chars: int = MAX_FILE_CHARS, max_total_chars: int = MAX_TOTAL_CHARS
) -> str:
    parts: list[str] = []
    used = 0
    for path in _collect(root, scope):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        relpath = str(path.relative_to(root))
        if len(text) > max_file_chars:
            text = text[:max_file_chars] + "\n...(truncated)\n"
        block = f"\n===== FILE: {relpath} =====\n{text}\n"
        if used + len(block) > max_total_chars:
            parts.append("\n...(snapshot truncated due to size limit)\n")
            break
        parts.append(block)
        used += len(block)
    return "".join(parts)


def build_messages(spec: AgentSpec, root: Path) -> list[dict[str, str]]:
    docs = "\n\n".join(f"===== DOCUMENT: {doc} =====\n{_read_doc(root, doc)}" for doc in spec.docs)
    snapshot = build_snapshot(root, spec.scope)
    system = (
        "你是一个严格的 CI 代码审查 agent。只根据给定文档和仓库内容判断；"
        "不要猜测不存在的内容；发现真实问题时给出精确证据（文件与行号）。\n" + OUTPUT_RULES
    )
    user = (
        f"# 你的角色：{spec.title}\n{spec.instruction}\n\n"
        f"# 依据文档\n{docs}\n\n"
        f"# 仓库内容（scope={spec.scope}）\n{snapshot}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def call_model(
    messages: list[dict[str, str]],
    *,
    base_url: str,
    api_key: str,
    model: str,
    timeout_s: float = 240.0,
    max_retries: int = 2,
    max_tokens: int = 32000,
) -> str:
    url = base_url.rstrip("/") + "/chat/completions"
    last_error = ""
    for attempt in range(max_retries + 1):
        payload = {"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "rwctf-agent-ci/1.0",
        }
        raw_headers = os.environ.get("ARENA_MODEL_EXTRA_HEADERS", "").strip()
        if raw_headers:
            try:
                extra = json.loads(raw_headers)
            except json.JSONDecodeError:
                extra = {}
            if isinstance(extra, dict):
                for key, value in extra.items():
                    if isinstance(key, str) and isinstance(value, str) and key.strip():
                        headers[key.strip()] = value
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            last_error = f"model HTTP {exc.code}"
            if exc.code in (408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524) and attempt < max_retries:
                time.sleep(1.0 * (2**attempt))
                continue
            raise AgentError(last_error) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"model request failed: {exc}"
            if attempt < max_retries:
                time.sleep(1.0 * (2**attempt))
                continue
            raise AgentError(last_error) from exc
        try:
            body = json.loads(raw.decode("utf-8"))
            choice = body["choices"][0]
            message = choice["message"]
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            last_error = "invalid JSON from model"
            if attempt < max_retries:
                time.sleep(1.0 * (2**attempt))
                continue
            raise AgentError(last_error) from exc
        except (KeyError, IndexError, TypeError) as exc:
            raise AgentError("unexpected model response shape") from exc
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content
        last_error = f"model response content is empty (finish_reason={choice.get('finish_reason')})"
        if attempt < max_retries:
            max_tokens = min(max_tokens * 2, 64000)
            time.sleep(1.0 * (2**attempt))
            continue
        raise AgentError(last_error)
    raise AgentError(last_error or "model request failed")


def parse_verdict(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return {
            "pass": False,
            "violations": [
                {
                    "file": "<agent>",
                    "line": 0,
                    "rule": "invalid_output",
                    "evidence": text[:200],
                    "severity": "high",
                    "suggestion": "agent must output a JSON verdict",
                }
            ],
        }
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("pass"), bool):
        return {
            "pass": False,
            "violations": [
                {
                    "file": "<agent>",
                    "line": 0,
                    "rule": "invalid_output",
                    "evidence": text[:200],
                    "severity": "high",
                    "suggestion": 'agent must output {"pass": bool, "violations": [...]}',
                }
            ],
        }
    violations_raw = data.get("violations", [])
    violations: list[dict[str, Any]] = []
    if isinstance(violations_raw, list):
        for item in violations_raw:
            if not isinstance(item, dict):
                continue
            violations.append(
                {
                    "file": str(item.get("file", "")),
                    "line": item.get("line", 0) if isinstance(item.get("line"), int) else 0,
                    "rule": str(item.get("rule", "")),
                    "evidence": str(item.get("evidence", ""))[:400],
                    "severity": str(item.get("severity", "high")).lower(),
                    "suggestion": str(item.get("suggestion", ""))[:400],
                }
            )
    blocking = any(item["severity"] in ("high", "medium", "") for item in violations)
    passed = bool(data["pass"]) and not blocking
    return {"pass": passed, "violations": violations}


def run_agents(
    root: Path,
    *,
    base_url: str,
    api_key: str,
    model: str,
    agent_names: list[str] | None = None,
    chat: Callable[..., str] = call_model,
    timeout_s: float = 180.0,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for spec in AGENTS:
        if agent_names and spec.name not in agent_names:
            continue
        messages = build_messages(spec, root)
        try:
            text = chat(messages, base_url=base_url, api_key=api_key, model=model, timeout_s=timeout_s)
            verdict = parse_verdict(text)
        except AgentError as exc:
            verdict = {
                "pass": False,
                "violations": [
                    {
                        "file": "<agent>",
                        "line": 0,
                        "rule": "agent_error",
                        "evidence": str(exc)[:200],
                        "severity": "high",
                        "suggestion": "check model endpoint/key/retries",
                    }
                ],
            }
        results.append({"agent": spec.name, "title": spec.title, **verdict})
    return results


def evaluate(results: list[dict[str, Any]]) -> bool:
    for result in results:
        if not result.get("pass"):
            return False
        for violation in result.get("violations", []):
            if violation.get("severity", "high") in ("high", "medium", ""):
                return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the five CI LLM review agents")
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--agent", action="append", default=None)
    parser.add_argument("--base-url", default=os.environ.get("ARENA_MODEL_BASE_URL", ""))
    parser.add_argument("--model", default=os.environ.get("ARENA_MODEL_NAME", ""))
    args = parser.parse_args(argv)
    api_key = os.environ.get("ARENA_MODEL_API_KEY", "")
    if not api_key:
        key_file = os.environ.get("ARENA_MODEL_API_KEY_FILE", "")
        if key_file:
            try:
                api_key = Path(key_file).read_text(encoding="utf-8").strip()
            except OSError as exc:
                print(f"cannot read API key file: {exc}", file=sys.stderr)
                return 2
    if not api_key or not args.base_url or not args.model:
        print(
            "missing model configuration (ARENA_MODEL_API_KEY / ARENA_MODEL_BASE_URL / ARENA_MODEL_NAME)",
            file=sys.stderr,
        )
        return 2
    results = run_agents(
        Path(args.root), base_url=args.base_url, api_key=api_key, model=args.model, agent_names=args.agent
    )
    for result in results:
        blocking = any(
            violation.get("severity", "high") in ("high", "medium", "") for violation in result["violations"]
        )
        status = "PASS" if result["pass"] and not blocking else "FAIL"
        print(f"[{status}] {result['agent']} ({result['title']}): {len(result['violations'])} violation(s)")
        for violation in result["violations"]:
            print(
                f"  - {violation.get('file', '')}:{violation.get('line', 0)} [{violation.get('severity', '')}] "
                f"{violation.get('rule', '')}: {str(violation.get('evidence', ''))[:200]}"
            )
    return 0 if evaluate(results) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
