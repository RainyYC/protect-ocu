"""执行通道抽象：日志模式（演示）与真实 NCE-T 模式共用同一套决策。

Gateway 不持有账本；服务每次收敛都通过 ``snapshot`` 读取设备当前交叉，
计算差集后再 ``apply``。日志模式用内存里的模拟设备状态（不落盘，重启清空），
仅为演示/测试提供“当前交叉”视图。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Protocol, Sequence

from .model import CrossKey


@dataclass(frozen=True, slots=True)
class ExecOp:
    action: str  # CREATE / DELETE
    key: CrossKey
    plane: str
    index: int
    count: int
    backup_pod_id: str
    work_pod_id: str
    reason: str
    down_port: str
    up_port: str


@dataclass(frozen=True, slots=True)
class OpResult:
    ok: bool
    error: str = ""
    verified: bool = False   # 是否经过设备侧回查（log 模式视为已确认）
    error_code: str = ""     # 设备返回的错误码（如 30010323）
    preexisting: bool = False  # CREATE 前该端口对已在设备上存在（仅通道侧信息）


class Gateway(Protocol):
    mode: str

    def snapshot(self, ocs_ip: str) -> set[CrossKey]: ...

    def apply(self, action: str, ops: Sequence[ExecOp]) -> list[OpResult]: ...


class LogGateway:
    """演示模式：不连 NCE-T；内存模拟各 OXC 现有交叉，全部按成功返回。"""

    mode = "log"

    def __init__(self, initial: Mapping[str, Iterable[CrossKey]] | None = None) -> None:
        self._crosses: dict[str, set[CrossKey]] = {
            ocs_ip: set(keys) for ocs_ip, keys in (initial or {}).items()
        }

    def snapshot(self, ocs_ip: str) -> set[CrossKey]:
        return set(self._crosses.get(ocs_ip, ()))

    def apply(self, action: str, ops: Sequence[ExecOp]) -> list[OpResult]:
        results: list[OpResult] = []
        for op in ops:
            store = self._crosses.setdefault(op.key.ocs_ip, set())
            if action == "CREATE":
                store.add(op.key)
            elif action == "DELETE":
                store.discard(op.key)
            results.append(OpResult(ok=True, verified=True))
        return results
