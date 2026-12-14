"""执行通道抽象：日志模式（演示）与真实 NCE-T 模式共用同一套决策。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence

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
    preexisting: bool = False  # CREATE 前该端口对已在设备上存在（幂等命中，非本进程所建）


class Gateway(Protocol):
    mode: str

    def apply(self, action: str, ops: Sequence[ExecOp]) -> list[OpResult]: ...


class LogGateway:
    """演示模式：不连 NCE-T，全部按成功返回；操作由上层逐条写审计日志。"""

    mode = "log"

    def apply(self, action: str, ops: Sequence[ExecOp]) -> list[OpResult]:
        return [OpResult(ok=True, verified=True) for _ in ops]
