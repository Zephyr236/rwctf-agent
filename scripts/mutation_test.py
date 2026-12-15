#!/usr/bin/env python3
"""Lightweight AST mutation testing for core modules."""

from __future__ import annotations

import argparse
import ast
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

COMPARE_SWAPS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}

TARGETS: dict[str, list[str]] = {
    "arena/config.py": ["tests/test_config.py"],
    "arena/resources.py": ["tests/test_resources.py"],
    "arena/platform/base.py": ["tests/test_platform.py"],
    "arena/platform/access.py": ["tests/test_platform.py::test_access_helpers"],
    "arena/graph/export.py": [
        "tests/test_graph_store.py::test_export_dict_and_yaml",
        "tests/test_coverage_extra.py::test_yaml_export_edge_shapes",
    ],
    "arena/graph/client.py": ["tests/test_graph_http.py"],
    "arena/graph/store.py": ["tests/test_graph_store.py"],
    "arena/dispatcher/llm.py": [
        "tests/test_dispatcher.py::test_parse_allocation_valid_and_clamping",
        "tests/test_dispatcher.py::test_parse_allocation_types_and_fallbacks",
        "tests/test_dispatcher.py::test_decide_with_stub_model",
        "tests/test_dispatcher.py::test_dispatcher_tick_valid_and_persist",
    ],
    "arena/dispatcher/state.py": ["tests/test_dispatcher.py::test_render_state_contains_sections"],
}


@dataclass
class Mutant:
    module: str
    index: int
    description: str
    source: str


class _Collector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.nodes: list[tuple[str, ast.AST]] = []

    def visit_Compare(self, node: ast.Compare) -> None:
        if len(node.ops) == 1 and type(node.ops[0]) in COMPARE_SWAPS:
            self.nodes.append(("compare", node))
        self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        self.nodes.append(("boolop", node))
        self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
        if isinstance(node.op, ast.Not):
            self.nodes.append(("not", node))
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, bool):
            self.nodes.append(("const", node))
        self.generic_visit(node)


class _Mutator(ast.NodeTransformer):
    def __init__(self, target_id: int, kind: str) -> None:
        self.target_id = target_id
        self.kind = kind

    def _hit(self, node: ast.AST) -> bool:
        return id(node) == self.target_id

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        self.generic_visit(node)
        if self._hit(node) and self.kind == "compare":
            swapped = COMPARE_SWAPS[type(node.ops[0])]
            node.ops[0] = swapped()
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        self.generic_visit(node)
        if self._hit(node) and self.kind == "boolop":
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        self.generic_visit(node)
        if self._hit(node) and self.kind == "not":
            return node.operand
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if self._hit(node) and self.kind == "const" and isinstance(node.value, bool):
            return ast.Constant(value=not node.value)
        return node


def _describe(kind: str, node: ast.AST) -> str:
    if kind == "compare":
        assert isinstance(node, ast.Compare)
        return f"compare {type(node.ops[0]).__name__} -> {COMPARE_SWAPS[type(node.ops[0])].__name__}"
    if kind == "boolop":
        new_op = "Or" if isinstance(node.op, ast.And) else "And"  # type: ignore[attr-defined]
        return f"boolop -> {new_op}"
    if kind == "not":
        return "remove not"
    if kind == "const":
        assert isinstance(node, ast.Constant)
        return f"constant {node.value!r} -> mutated"
    return kind


def generate_mutants(module: str, source: str, limit: int | None = None) -> list[Mutant]:
    probe = ast.parse(source)
    collector = _Collector()
    collector.visit(probe)
    total = len(collector.nodes)
    count = total if limit is None else min(total, limit)
    mutants: list[Mutant] = []
    for index in range(count):
        tree = ast.parse(source)
        nodes: list[tuple[str, ast.AST]] = []
        fresh = _Collector()
        fresh.visit(tree)
        nodes = fresh.nodes
        kind, node = nodes[index]
        description = f"{node.lineno}: {_describe(kind, node)}"
        mutator = _Mutator(id(node), kind)
        mutated_tree = mutator.visit(tree)
        ast.fix_missing_locations(mutated_tree)
        mutants.append(Mutant(module, index, description, ast.unparse(mutated_tree)))
    return mutants


def _copy_workspace(root: Path, workspace: Path) -> None:
    for name in ("arena", "tests"):
        shutil.copytree(
            root / name, workspace / name, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
        )
    for name in ("pyproject.toml",):
        shutil.copy2(root / name, workspace / name)


def run_mutation_testing(
    root: Path,
    *,
    threshold: float = 0.8,
    limit_per_module: int = 30,
    module_filter: list[str] | None = None,
    timeout_s: float = 60.0,
    log: Any = print,
) -> dict[str, Any]:
    targets = {k: v for k, v in TARGETS.items() if not module_filter or k in module_filter}
    per_module: dict[str, dict[str, int]] = {}
    total_killed = 0
    total_survived = 0
    with tempfile.TemporaryDirectory(prefix="mutation-") as tmp:
        workspace = Path(tmp)
        _copy_workspace(root, workspace)
        for module, test_targets in targets.items():
            source = (root / module).read_text(encoding="utf-8")
            mutants = generate_mutants(module, source, limit=limit_per_module)
            killed = 0
            survived = 0
            for mutant in mutants:
                target_path = workspace / module
                target_path.write_text(mutant.source, encoding="utf-8")
                try:
                    result = subprocess.run(
                        [sys.executable, "-m", "pytest", "-q", "-x", *test_targets],
                        cwd=workspace,
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                    )
                    mutant_killed = result.returncode != 0
                except subprocess.TimeoutExpired:
                    mutant_killed = True
                finally:
                    target_path.write_text(source, encoding="utf-8")
                if mutant_killed:
                    killed += 1
                else:
                    survived += 1
                    log(f"  SURVIVED {module}:{mutant.description}")
            per_module[module] = {"killed": killed, "survived": survived, "total": killed + survived}
            total_killed += killed
            total_survived += survived
            log(f"{module}: killed {killed}/{killed + survived}")
    total = total_killed + total_survived
    score = (total_killed / total) if total else 1.0
    return {
        "killed": total_killed,
        "survived": total_survived,
        "total": total,
        "score": score,
        "threshold": threshold,
        "passed": score >= threshold,
        "modules": per_module,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run lightweight mutation testing")
    parser.add_argument("--threshold", type=float, default=0.8)
    parser.add_argument("--limit-per-module", type=int, default=30)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--module", action="append", default=None)
    args = parser.parse_args(argv)
    result = run_mutation_testing(
        ROOT,
        threshold=args.threshold,
        limit_per_module=args.limit_per_module,
        module_filter=args.module,
        timeout_s=args.timeout,
    )
    print(
        f"mutation score: {result['score']:.1%} "
        f"({result['killed']}/{result['total']} killed, threshold {result['threshold']:.0%})"
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
