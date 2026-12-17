"""固定样例报文（examples/）的加载入口。

样例是契约输入，直接随代码分发；不提供运行时生成器，避免样例与文档漂移。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"

_RELATIONS_FILES = {
    "work-sn-01": "relations-w1.json",
    "work-sn-02": "relations-w2.json",
    None: "relations-empty.json",
}


def _load(name: str) -> Any:
    path = EXAMPLES_DIR / name
    if not path.is_file():
        raise FileNotFoundError(
            f"找不到样例报文 {path}；examples/ 目录需要随 ocu/ 一起分发"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def load(name: str) -> Any:
    """按文件名加载任一固定样例（scenario 的步骤会引用这些名字）。"""
    return _load(name)


def scenario() -> dict:
    return _load("scenario-protection-switch.json")


def topology() -> dict:
    return _load("topology.json")


def topology_multi_oxc() -> dict:
    """手绘多 OXC 拓扑样例（2 台 OXC 并行、NPU server 16 卡 × 7 端口）。"""
    return _load("topology-multi-oxc.json")


def topology_npu_8x7() -> dict:
    """新版真实形态样例：8 个 NPU ×7 端口、每 OXC–L 12 条上联（8 条被既有交叉占用）。"""
    return _load("topology-npu8x7.json")


def relations_multi_oxc() -> dict:
    """多 OXC 拓扑对应的保护关系：NPU server(192.0.2.10) → work-sn-01。"""
    return _load("relations-multi-w1.json")


def relations(work_pod_id: str | None = None) -> dict:
    try:
        name = _RELATIONS_FILES[work_pod_id]
    except KeyError as exc:
        raise ValueError(f"没有为 {work_pod_id} 准备固定样例") from exc
    return _load(name)
