"""Worker 选择：按 priority、当前运行数与随机顺序排序候选 Worker。"""

from __future__ import annotations

import random

from arena.dispatcher.models import WorkerConfig


def choose_worker(candidates: list[WorkerConfig], running_counts: dict[str, int]) -> list[WorkerConfig]:
    """返回按 (priority asc, running_count asc, random) 排序的 Worker 候选列表。"""
    return sorted(
        candidates,
        key=lambda worker: (
            worker.priority,
            running_counts.get(worker.name, 0),
            random.random(),
        ),
    )
