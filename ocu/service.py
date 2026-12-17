"""OCU 协调器：无账本、无持久化。

每次收敛的流程：
1. 从拓扑 + 全量关系计算期望集合（多 OXC、按平面匹配）；
2. 对每台有保护相关端口的 OXC 读取当前交叉快照（Gateway.snapshot）；
3. 全局删除范围 = 现有交叉中「任一端落在保护超节点相关端口上、且不在全局
   期望中」的交叉；与保护超节点无关端口的交叉永远不碰；
4. 新建 = 期望中设备上还没有的交叉；先发完 DELETE 再发 CREATE；
5. 任何快照读取/增删失败，或计划被阻断（plan.blocked 非空）都汇总为
   ok=false（errors/blocked/failedOps），供北向接口按失败上报。

计划被跳过（数据冲突/缺失/算不出交叉）的保护超节点或平面：其相关端口记为冻结，
不参与删除，避免误删。
"""

from __future__ import annotations

import threading
from typing import Any

from .audit import Audit
from .gateway import ExecOp, Gateway, OpResult
from .model import CrossKey, Topology, natural_key, parse_relations
from .planner import DesiredCross, Plan, build_plan


class OcuService:
    def __init__(self, gateway: Gateway, audit: Audit) -> None:
        self._lock = threading.RLock()
        self._gateway = gateway
        self._audit = audit
        self._topology: Topology | None = None
        self._relations: list = []
        self._relations_seen = False
        self._batch = 0
        self._last_summary: dict[str, Any] | None = None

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
        topology = self._topology
        plan = build_plan(topology, self._relations)
        for issue in plan.issues:
            self._audit.emit(
                "issue", batch=self._batch, source="planner", message=issue
            )

        desired: dict[CrossKey, DesiredCross] = {}
        desired_pod: dict[CrossKey, str] = {}
        for pod_id in sorted(plan.pods):
            desired_pod_plan = plan.pods[pod_id]
            if desired_pod_plan is None:
                continue
            for key, cross in desired_pod_plan.crosses.items():
                desired[key] = cross
                desired_pod[key] = pod_id
        desired_by_ocs: dict[str, list[tuple[str, DesiredCross]]] = {}
        for key, cross in desired.items():
            desired_by_ocs.setdefault(key.ocs_ip, []).append((desired_pod[key], cross))
        for items in desired_by_ocs.values():
            items.sort(
                key=lambda item: (
                    natural_key(item[1].down_port),
                    natural_key(item[1].up_port),
                )
            )

        snapshot_errors: list[str] = []
        deletes: list[ExecOp] = []
        creates: list[ExecOp] = []
        current_related = 0

        for ocs_ip in sorted(plan.protection_ports, key=natural_key):
            try:
                current = set(self._gateway.snapshot(ocs_ip))
            except Exception as exc:  # noqa: BLE001 - 单台查询失败不能拖垮其它 OXC
                message = f"读取 OXC {ocs_ip} 现有交叉失败：{exc}"
                snapshot_errors.append(message)
                self._audit.emit(
                    "issue", batch=self._batch, source="gateway", message=message
                )
                continue

            scope = plan.protection_ports.get(ocs_ip, set())
            frozen = plan.frozen_ports.get(ocs_ip, set())
            managed = {
                key
                for key in current
                if (key.port_a in scope or key.port_b in scope)
                and not (key.port_a in frozen or key.port_b in frozen)
            }
            current_related += len(managed)

            wanted_here = desired_by_ocs.get(ocs_ip, [])
            wanted_keys = {cross.key for _, cross in wanted_here}
            for key in sorted(managed - wanted_keys, key=self._key_sort):
                deletes.append(self._delete_op(key, plan))
            for pod_id, want in wanted_here:
                if want.key in current:
                    continue
                creates.append(
                    ExecOp(
                        action="CREATE",
                        key=want.key,
                        plane=want.plane,
                        index=want.index,
                        count=want.count,
                        backup_pod_id=pod_id,
                        work_pod_id=want.work_pod_id,
                        reason="missing-in-device",
                        down_port=want.down_port,
                        up_port=want.up_port,
                    )
                )

        deletes.sort(key=self._sort_key)
        creates.sort(key=self._sort_key)

        delete_ok = delete_failed = 0
        failed_ops: list[dict[str, Any]] = []
        if deletes:
            results = self._apply("DELETE", deletes)
            for op, result in zip(deletes, results):
                self._log_cross_op(op, result)
                if result.ok:
                    delete_ok += 1
                else:
                    delete_failed += 1
                    failed_ops.append(self._failed_op_record(op, result))

        create_ok = create_failed = 0
        if creates:
            results = self._apply("CREATE", creates)
            for op, result in zip(creates, results):
                self._log_cross_op(op, result)
                if result.ok:
                    create_ok += 1
                else:
                    create_failed += 1
                    failed_ops.append(self._failed_op_record(op, result))

        ok = (
            not snapshot_errors
            and delete_failed == 0
            and create_failed == 0
            and not plan.blocked
        )
        summary: dict[str, Any] = {
            "batch": self._batch,
            "trigger": trigger,
            "mode": self._gateway.mode,
            "ok": ok,
            "desiredCrosses": len(desired),
            "currentRelated": current_related,
            "deletePlanned": len(deletes),
            "deleteOk": delete_ok,
            "deleteFailed": delete_failed,
            "createPlanned": len(creates),
            "createOk": create_ok,
            "createFailed": create_failed,
            "failedOps": failed_ops,
            "errors": snapshot_errors,
            "blocked": list(plan.blocked),
            "issues": plan.issues,
        }
        if not ok:
            parts = list(snapshot_errors)
            if failed_ops:
                parts.append(f"{len(failed_ops)} 条交叉操作失败")
            if plan.blocked:
                parts.append(
                    f"计划被阻断 {len(plan.blocked)} 项（数据冲突/不完整或端口冻结）"
                )
            summary["error"] = "；".join(parts)

        self._last_summary = summary
        audit_fields = {
            key: value
            for key, value in summary.items()
            if key not in ("issues", "failedOps")
        }
        self._audit.emit(
            "reconcile", **audit_fields, issues=len(plan.issues)
        )
        return summary

    def _delete_op(self, key: CrossKey, plan: Plan) -> ExecOp:
        """为现有交叉补全审计/下发日志元数据（下联端口、平面、原目标等）。"""
        assert self._topology is not None
        topology = self._topology
        backup_pod_id = "unknown"
        plane = "unknown"
        work_pod_id = "unknown"
        index = 0
        count = 0
        down_port, up_port = key.port_a, key.port_b

        found = None
        for pod_id in sorted(topology.backup_pods):
            pod = topology.backup_pods[pod_id]
            links = pod.ocs.get(key.ocs_ip)
            if links is None:
                continue
            for token in sorted(links.downlinks, key=natural_key):
                ports = links.downlinks[token]
                for position, port in enumerate(ports):
                    if port == key.port_a or port == key.port_b:
                        found = (pod_id, links, token, port, position, ports)
                        break
                if found is not None:
                    break
            if found is not None:
                break

        if found is not None:
            backup_pod_id, links, token, down_port, position, ports = found
            up_port = key.port_b if down_port == key.port_a else key.port_a
            index = position + 1
            count = len(ports)
            # 另一端若是某条上行链路，可推断原工作节点与平面展示名
            for (candidate_pod, candidate_plane), uports in sorted(
                links.uplinks.items()
            ):
                if up_port in uports:
                    work_pod_id = candidate_pod
                    work_pod = topology.work_pods.get(candidate_pod)
                    plane = (
                        work_pod.planes.get(candidate_plane, candidate_plane)
                        if work_pod is not None
                        else candidate_plane
                    )
                    break
            if plane == "unknown":
                plane = token

        desired = plan.pods.get(backup_pod_id) if backup_pod_id != "unknown" else None
        if desired is not None and desired.work_pod_id is None:
            reason = "protection-removed"
        elif (
            desired is not None
            and desired.work_pod_id is not None
            and work_pod_id not in ("unknown", desired.work_pod_id)
        ):
            reason = f"target-changed {work_pod_id}->{desired.work_pod_id}"
        else:
            reason = "not-in-desired"

        return ExecOp(
            action="DELETE",
            key=key,
            plane=plane,
            index=index,
            count=count,
            backup_pod_id=backup_pod_id,
            work_pod_id=work_pod_id,
            reason=reason,
            down_port=down_port,
            up_port=up_port,
        )

    @staticmethod
    def _failed_op_record(op: ExecOp, result: OpResult) -> dict[str, Any]:
        record: dict[str, Any] = {
            "action": op.action,
            "ocsIp": op.key.ocs_ip,
            "backupSuperPod": op.backup_pod_id,
            "workSuperPod": op.work_pod_id,
            "plane": op.plane,
            "pair": f"{op.index}/{op.count}",
            "downPort": op.down_port,
            "upPort": op.up_port,
            "error": result.error,
        }
        if result.error_code:
            record["errorCode"] = result.error_code
        return record

    @staticmethod
    def _sort_key(op: ExecOp) -> tuple:
        return (
            natural_key(op.key.ocs_ip),
            natural_key(op.key.port_a),
            natural_key(op.key.port_b),
            op.backup_pod_id,
        )

    @staticmethod
    def _key_sort(key: CrossKey) -> tuple:
        return (
            natural_key(key.ocs_ip),
            natural_key(key.port_a),
            natural_key(key.port_b),
        )

    # ------------------------------------------------------------------ 执行
    def _apply(self, action: str, ops: list[ExecOp]) -> list[OpResult]:
        try:
            results = self._gateway.apply(action, ops)
        except Exception as exc:  # noqa: BLE001 - 执行通道异常按整批失败
            self._audit.emit(
                "issue",
                batch=self._batch,
                source="gateway",
                message=f"{action} 执行通道异常，按整批失败处理：{exc}",
            )
            return [OpResult(ok=False, error=f"执行通道异常：{exc}") for _ in ops]
        if len(results) == len(ops):
            return list(results)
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

    # ------------------------------------------------------------------ 查询
    def _skipped(self, trigger: str, reason: str) -> dict:
        summary: dict[str, Any] = {
            "batch": self._batch,
            "trigger": trigger,
            "mode": self._gateway.mode,
            "ok": True,
            "skipped": reason,
            "desiredCrosses": 0,
            "currentRelated": 0,
            "deletePlanned": 0,
            "deleteOk": 0,
            "deleteFailed": 0,
            "createPlanned": 0,
            "createOk": 0,
            "createFailed": 0,
            "failedOps": [],
            "errors": [],
            "blocked": [],
            "issues": [],
        }
        self._last_summary = summary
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
            return {
                "mode": self._gateway.mode,
                "batch": self._batch,
                "topologySeen": self._topology is not None,
                "relationsSeen": self._relations_seen,
                "relations": len(self._relations),
                "lastReconcile": self._last_summary,
            }
