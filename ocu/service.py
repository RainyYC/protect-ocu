"""OCU 协调器：维护 applied 账本，按「先删后建」收敛到期望集合。"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from .audit import Audit
from .gateway import ExecOp, Gateway, OpResult
from .model import CrossKey, Topology, natural_key, parse_relations
from .planner import Plan, build_plan


@dataclass(frozen=True, slots=True)
class AppliedCross:
    key: CrossKey
    plane: str
    index: int
    count: int
    work_pod_id: str
    down_port: str
    up_port: str


class OcuService:
    def __init__(self, gateway: Gateway, audit: Audit) -> None:
        self._lock = threading.RLock()
        self._gateway = gateway
        self._audit = audit
        self._topology: Topology | None = None
        self._relations: list = []
        self._relations_seen = False
        self._applied: dict[str, dict[CrossKey, AppliedCross]] = {}
        self._batch = 0

    # ------------------------------------------------------------------ 输入
    def handle_topology(self, payload: Any) -> dict:
        topology = Topology.parse(payload)
        with self._lock:
            self._topology = topology
            self._batch += 1
            self._audit.emit(
                "topology_received",
                batch=self._batch,
                backupSuperPods=len(topology.backup_pods),
                workSuperPods=len(topology.work_pods),
                issues=len(topology.issues),
            )
            for issue in topology.issues:
                self._audit.emit(
                    "issue", batch=self._batch, source="topology", message=issue
                )
            if not self._relations_seen:
                return self._skipped("topology", "relations-not-seen")
            return self._reconcile("topology")

    def handle_relations(self, payload: Any) -> dict:
        relations = parse_relations(payload)
        with self._lock:
            self._relations = relations
            self._relations_seen = True
            self._batch += 1
            self._audit.emit(
                "relations_received", batch=self._batch, relations=len(relations)
            )
            if self._topology is None:
                return self._skipped("relations", "topology-not-seen")
            return self._reconcile("relations")

    # ------------------------------------------------------------------ 收敛
    def _reconcile(self, trigger: str) -> dict:
        assert self._topology is not None
        plan = build_plan(self._topology, self._relations)
        for issue in plan.issues:
            self._audit.emit(
                "issue", batch=self._batch, source="planner", message=issue
            )

        for pod_id in sorted(self._applied):
            if pod_id not in self._topology.backup_pods:
                self._audit.emit(
                    "issue",
                    batch=self._batch,
                    source="state",
                    message=(
                        f"applied 中的保护超节点 {pod_id} 已不在当前拓扑中，"
                        "无法定位 OCS，保留其交叉不处理"
                    ),
                )

        adopted = self._adopt_existing(plan)

        deletes, creates = self._diff(plan)
        deletes.sort(key=self._sort_key)
        creates.sort(key=self._sort_key)

        delete_ok = delete_failed = 0
        if deletes:
            results = self._apply("DELETE", deletes)
            for op, result in zip(deletes, results):
                self._log_cross_op(op, result)
                if result.ok:
                    self._drop_applied(op)
                    delete_ok += 1
                else:
                    delete_failed += 1

        create_ok = create_failed = 0
        if creates:
            results = self._apply("CREATE", creates)
            for op, result in zip(creates, results):
                self._log_cross_op(op, result)
                if result.ok:
                    self._add_applied(op)
                    create_ok += 1
                else:
                    create_failed += 1

        summary = {
            "batch": self._batch,
            "trigger": trigger,
            "mode": self._gateway.mode,
            "desiredCrosses": sum(
                len(desired.crosses)
                for desired in plan.pods.values()
                if desired is not None
            ),
            "deletePlanned": len(deletes),
            "deleteOk": delete_ok,
            "deleteFailed": delete_failed,
            "createPlanned": len(creates),
            "createOk": create_ok,
            "createFailed": create_failed,
            "adopted": adopted,
            "appliedCrosses": self._applied_count(),
            "issues": plan.issues,
        }
        self._audit.emit(
            "reconcile",
            **{key: value for key, value in summary.items() if key != "issues"},
            issues=len(plan.issues),
        )
        return summary

    def _adopt_existing(self, plan: Plan) -> int:
        """重启对账：设备上已存在的期望端口对直接补进账本，避免重复下发。

        只补「期望集合里已有」的端口对；账本不认识的其它交叉一律不碰。
        """
        snapshot = getattr(self._gateway, "snapshot", None)
        if snapshot is None:
            return 0
        adopted = 0
        for pod_id, desired in plan.pods.items():
            if desired is None or not desired.crosses:
                continue
            ocs_ip = next(iter(desired.crosses)).ocs_ip
            try:
                present = snapshot(ocs_ip)
            except Exception as exc:  # noqa: BLE001 - 对账失败不阻断本次收敛
                self._audit.emit(
                    "issue",
                    batch=self._batch,
                    source="adopt",
                    message=f"{pod_id} 读取设备交叉失败，跳过补账：{exc}",
                )
                continue
            applied = self._applied.get(pod_id, {})
            added: dict[CrossKey, AppliedCross] = {}
            for key, want in desired.crosses.items():
                if key in applied or key not in present:
                    continue
                added[key] = AppliedCross(
                    key=key,
                    plane=want.plane,
                    index=want.index,
                    count=want.count,
                    work_pod_id=want.work_pod_id,
                    down_port=want.down_port,
                    up_port=want.up_port,
                )
            if not added:
                continue
            applied.update(added)
            self._applied[pod_id] = applied
            adopted += len(added)
            for key, cross in sorted(added.items(), key=str):
                self._audit.emit(
                    "adopt_cross",
                    batch=self._batch,
                    ocsIp=ocs_ip,
                    backupSuperPod=pod_id,
                    workSuperPod=cross.work_pod_id,
                    plane=cross.plane,
                    pair=f"{cross.index}/{cross.count}",
                    downPort=cross.down_port,
                    upPort=cross.up_port,
                    reason="restart-align",
                )
        return adopted

    def _diff(self, plan: Plan) -> tuple[list[ExecOp], list[ExecOp]]:
        deletes: list[ExecOp] = []
        creates: list[ExecOp] = []

        for pod_id, desired in plan.pods.items():
            if desired is None:
                continue
            applied = self._applied.get(pod_id, {})
            old_keys = set(applied)
            new_keys = set(desired.crosses)

            for key in old_keys - new_keys:
                cross = applied[key]
                deletes.append(
                    ExecOp(
                        action="DELETE",
                        key=key,
                        plane=cross.plane,
                        index=cross.index,
                        count=cross.count,
                        backup_pod_id=pod_id,
                        work_pod_id=cross.work_pod_id,
                        reason=self._delete_reason(desired.work_pod_id, cross),
                        down_port=cross.down_port,
                        up_port=cross.up_port,
                    )
                )

            old_targets = sorted({item.work_pod_id for item in applied.values()})
            for key in new_keys - old_keys:
                want = desired.crosses[key]
                creates.append(
                    ExecOp(
                        action="CREATE",
                        key=key,
                        plane=want.plane,
                        index=want.index,
                        count=want.count,
                        backup_pod_id=pod_id,
                        work_pod_id=want.work_pod_id,
                        reason=self._create_reason(old_targets, want.work_pod_id),
                        down_port=want.down_port,
                        up_port=want.up_port,
                    )
                )

        return deletes, creates

    @staticmethod
    def _delete_reason(desired_target: str | None, cross: AppliedCross) -> str:
        if desired_target is None:
            return "protection-removed"
        if desired_target != cross.work_pod_id:
            return f"target-changed {cross.work_pod_id}->{desired_target}"
        return "pair-changed"

    @staticmethod
    def _create_reason(old_targets: list[str], new_target: str) -> str:
        if not old_targets:
            return f"target-added {new_target}"
        if new_target not in old_targets:
            return f"target-changed {','.join(old_targets)}->{new_target}"
        return "pair-changed"

    @staticmethod
    def _sort_key(op: ExecOp) -> tuple:
        return (
            op.key.ocs_ip,
            natural_key(op.key.port_a),
            natural_key(op.key.port_b),
            op.backup_pod_id,
        )

    # ------------------------------------------------------------------ 执行
    def _apply(self, action: str, ops: list[ExecOp]) -> list[OpResult]:
        try:
            results = self._gateway.apply(action, ops)
        except Exception as exc:  # noqa: BLE001 - 执行通道异常不能污染账本
            self._audit.emit(
                "issue",
                batch=self._batch,
                source="gateway",
                message=f"{action} 执行通道异常，按整批失败处理：{exc}",
            )
            return [OpResult(ok=False, error=f"执行通道异常：{exc}") for _ in ops]
        if len(results) == len(ops):
            return results
        # 执行器违约时按失败处理，不猜成功
        fixed: list[OpResult] = []
        for position in range(len(ops)):
            if position < len(results):
                fixed.append(results[position])
            else:
                fixed.append(OpResult(ok=False, error="执行器返回结果条数不足"))
        return fixed

    def _log_cross_op(self, op: ExecOp, result: OpResult) -> None:
        fields: dict[str, Any] = {
            "batch": self._batch,
            "mode": self._gateway.mode,
            "action": op.action,
            "status": "ok" if result.ok else "failed",
            "verified": result.verified,
            "ocsIp": op.key.ocs_ip,
            "backupSuperPod": op.backup_pod_id,
            "workSuperPod": op.work_pod_id,
            "plane": op.plane,
            "pair": f"{op.index}/{op.count}",
            "downPort": op.down_port,
            "upPort": op.up_port,
            "reason": op.reason,
        }
        if not result.ok:
            fields["error"] = result.error
            if result.error_code:
                fields["errorCode"] = result.error_code
        self._audit.emit("cross_op", **fields)

    def _drop_applied(self, op: ExecOp) -> None:
        pod_map = self._applied.get(op.backup_pod_id)
        if not pod_map:
            return
        pod_map.pop(op.key, None)
        if not pod_map:
            self._applied.pop(op.backup_pod_id, None)

    def _add_applied(self, op: ExecOp) -> None:
        self._applied.setdefault(op.backup_pod_id, {})[op.key] = AppliedCross(
            key=op.key,
            plane=op.plane,
            index=op.index,
            count=op.count,
            work_pod_id=op.work_pod_id,
            down_port=op.down_port,
            up_port=op.up_port,
        )

    def _applied_count(self) -> int:
        return sum(len(crosses) for crosses in self._applied.values())

    # ------------------------------------------------------------------ 查询
    def _skipped(self, trigger: str, reason: str) -> dict:
        summary = {
            "batch": self._batch,
            "trigger": trigger,
            "mode": self._gateway.mode,
            "skipped": reason,
            "desiredCrosses": 0,
            "deletePlanned": 0,
            "deleteOk": 0,
            "deleteFailed": 0,
            "createPlanned": 0,
            "createOk": 0,
            "createFailed": 0,
            "adopted": 0,
            "appliedCrosses": self._applied_count(),
            "issues": [],
        }
        self._audit.emit(
            "reconcile_skipped",
            batch=self._batch,
            trigger=trigger,
            reason=reason,
            mode=self._gateway.mode,
        )
        return summary

    def snapshot(self) -> dict:
        with self._lock:
            pods = []
            for pod_id in sorted(self._applied):
                crosses = self._applied[pod_id]
                targets = sorted({cross.work_pod_id for cross in crosses.values()})
                pods.append(
                    {
                        "backupSuperPod": pod_id,
                        "workSuperPod": targets,
                        "appliedCrosses": len(crosses),
                        "planes": sorted({cross.plane for cross in crosses.values()}),
                    }
                )
            return {
                "mode": self._gateway.mode,
                "batch": self._batch,
                "topologySeen": self._topology is not None,
                "relationsSeen": self._relations_seen,
                "relations": len(self._relations),
                "appliedCrosses": self._applied_count(),
                "backupSuperPods": pods,
            }
