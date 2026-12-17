import copy
import io
import json
import unittest

from ocu.audit import Audit
from ocu.gateway import LogGateway, OpResult
from ocu.model import CrossKey, Topology, parse_relations
from ocu.planner import build_plan
from ocu.samples import load, relations as sample_relations
from ocu.samples import relations_multi_oxc, topology as sample_topology
from ocu.samples import topology_multi_oxc, topology_npu_8x7
from ocu.service import OcuService

OXC1 = "192.0.2.11"
OXC2 = "192.0.2.12"


class StatefulGateway:
    """测试用：内存模拟各 OXC 设备当前的交叉集合（不持久化，重启清空）。"""

    mode = "fake"

    def __init__(self, initial=None):
        self.crosses = {ip: set(keys) for ip, keys in (initial or {}).items()}
        self.calls = []
        self.fail_keys = set()
        self.fail_snapshot = set()
        self.raising_snapshot = False
        self.raising_apply = False

    def snapshot(self, ocs_ip):
        if self.raising_snapshot or ocs_ip in self.fail_snapshot:
            raise RuntimeError("snapshot boom")
        return set(self.crosses.get(ocs_ip, set()))

    def apply(self, action, ops):
        self.calls.append((action, [op.key for op in ops]))
        if self.raising_apply:
            raise RuntimeError("apply boom")
        results = []
        for op in ops:
            if (action, op.key) in self.fail_keys:
                results.append(
                    OpResult(ok=False, error="forced failure", error_code="E_FORCED")
                )
                continue
            store = self.crosses.setdefault(op.key.ocs_ip, set())
            if action == "CREATE":
                store.add(op.key)
            else:
                store.discard(op.key)
            results.append(OpResult(ok=True, verified=True))
        return results


def planned_keys(payload, relations_payload):
    plan = build_plan(
        Topology.parse(payload), parse_relations(relations_payload)
    )
    return list(plan.pods["backup-sn-01"].crosses)


def desired_crosses(payload, relations_payload):
    plan = build_plan(
        Topology.parse(payload), parse_relations(relations_payload)
    )
    return plan.pods["backup-sn-01"].crosses


def two_backup_pods_payload():
    """在固定多 OXC 拓扑上复制出第二个保护超节点（不同 OXC / NPU server IP）。"""
    payload = copy.deepcopy(topology_multi_oxc())
    pod2 = copy.deepcopy(payload["backupSuperPods"][0])
    pod2["superNodeId"] = "backup-sn-02"
    remap = {
        "192.0.2.10": "192.0.2.20",
        "192.0.2.11": "192.0.2.21",
        "192.0.2.12": "192.0.2.22",
    }
    for device in pod2["devices"]:
        device["mgmtIp"] = remap.get(device["mgmtIp"], device["mgmtIp"])
    for link in pod2["interDeviceLinks"]:
        link["srcDeviceIp"] = remap[link["srcDeviceIp"]]
        link["dstDeviceIp"] = remap[link["dstDeviceIp"]]
        prefix, suffix = link["srcPortName"].rsplit("-", 1)
        link["srcPortName"] = f"NPU{int(prefix[3:]) + 16}-{suffix}"
    for link in pod2["crossSuperPodLinks"]:
        link["backupOcsIp"] = remap[link["backupOcsIp"]]
    payload["backupSuperPods"].append(pod2)
    return payload


def conflicting_server_payload():
    """两个保护超节点使用同一个 AI_SERVER IP（OXC IP 区分）。"""
    payload = copy.deepcopy(topology_multi_oxc())
    pod2 = copy.deepcopy(payload["backupSuperPods"][0])
    pod2["superNodeId"] = "backup-sn-02"
    remap = {"192.0.2.11": "192.0.2.21", "192.0.2.12": "192.0.2.22"}
    for device in pod2["devices"]:
        device["mgmtIp"] = remap.get(device["mgmtIp"], device["mgmtIp"])
    for link in pod2["interDeviceLinks"]:
        link["dstDeviceIp"] = remap[link["dstDeviceIp"]]
    for link in pod2["crossSuperPodLinks"]:
        link["backupOcsIp"] = remap[link["backupOcsIp"]]
    payload["backupSuperPods"].append(pod2)
    return payload


class ServiceTest(unittest.TestCase):
    """旧版单 OXC 样例（保持兼容）+ 通用服务语义。"""

    def setUp(self):
        self.stream = io.StringIO()
        self.audit = Audit(stream=self.stream)
        self.gateway = StatefulGateway()
        self.service = OcuService(self.gateway, self.audit)

    def bind(self, work_pod):
        return self.service.handle_relations(sample_relations(work_pod))

    def test_topology_alone_does_not_act(self):
        summary = self.service.handle_topology(sample_topology())
        self.assertEqual(summary["skipped"], "relations-not-seen")
        self.assertTrue(summary["ok"])
        self.assertEqual(self.gateway.calls, [])

    def test_bind_creates_56(self):
        self.service.handle_topology(sample_topology())
        summary = self.bind("work-sn-01")
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 56)
        self.assertEqual(summary["currentRelated"], 0)
        self.assertEqual(summary["createPlanned"], 56)
        self.assertEqual(summary["createOk"], 56)
        self.assertEqual(len(self.gateway.calls), 1)
        action, keys = self.gateway.calls[0]
        self.assertEqual(action, "CREATE")
        self.assertEqual(len(keys), 56)
        self.assertEqual(summary["failedOps"], [])
        self.assertEqual(
            self.service.snapshot()["lastReconcile"]["desiredCrosses"], 56
        )

    def test_switch_deletes_before_creates(self):
        self.service.handle_topology(sample_topology())
        self.bind("work-sn-01")
        self.gateway.calls.clear()

        summary = self.bind("work-sn-02")
        self.assertTrue(summary["ok"])
        self.assertEqual(
            [action for action, _ in self.gateway.calls], ["DELETE", "CREATE"]
        )
        self.assertEqual(summary["deletePlanned"], 56)
        self.assertEqual(summary["createPlanned"], 56)
        self.assertEqual(summary["desiredCrosses"], 56)
        self.assertEqual(summary["currentRelated"], 56)

        delete_keys = self.gateway.calls[0][1]
        create_keys = self.gateway.calls[1][1]
        self.assertTrue(all(key.port_b.startswith("2-") for key in delete_keys))
        self.assertTrue(all(key.port_b.startswith("3-") for key in create_keys))
        self.assertEqual(len(self.gateway.crosses["192.0.2.10"]), 56)
        self.assertTrue(
            all(key.port_b.startswith("3-") for key in self.gateway.crosses["192.0.2.10"])
        )

    def test_same_input_again_is_noop(self):
        self.service.handle_topology(sample_topology())
        self.bind("work-sn-02")
        self.gateway.calls.clear()
        summary = self.bind("work-sn-02")
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(self.gateway.calls, [])

    def test_topology_resend_is_noop(self):
        self.service.handle_topology(sample_topology())
        self.bind("work-sn-01")
        self.gateway.calls.clear()
        summary = self.service.handle_topology(sample_topology())
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(self.gateway.calls, [])

    def test_release_deletes_all(self):
        self.service.handle_topology(sample_topology())
        self.bind("work-sn-01")
        self.gateway.calls.clear()
        summary = self.bind(None)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["deletePlanned"], 56)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(summary["desiredCrosses"], 0)
        self.assertEqual(self.gateway.crosses["192.0.2.10"], set())
        self.assertEqual(self.gateway.calls[0][0], "DELETE")

    def test_partial_create_failure_is_retried(self):
        self.service.handle_topology(sample_topology())
        failing = planned_keys(sample_topology(), sample_relations("work-sn-01"))[:2]
        self.gateway.fail_keys = {("CREATE", key) for key in failing}

        summary = self.bind("work-sn-01")
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["createOk"], 54)
        self.assertEqual(summary["createFailed"], 2)
        self.assertEqual(len(summary["failedOps"]), 2)
        self.assertTrue(summary["error"])
        self.assertEqual(len(self.gateway.crosses["192.0.2.10"]), 54)

        self.gateway.calls.clear()
        self.gateway.fail_keys = set()
        summary = self.bind("work-sn-01")
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["createPlanned"], 2)
        self.assertEqual(summary["createOk"], 2)
        self.assertEqual(len(self.gateway.crosses["192.0.2.10"]), 56)

    def test_partial_delete_failure_is_retried_from_snapshot(self):
        self.service.handle_topology(sample_topology())
        w1_keys = planned_keys(sample_topology(), sample_relations("work-sn-01"))
        self.bind("work-sn-01")
        self.gateway.fail_keys = {("DELETE", key) for key in w1_keys[:2]}

        summary = self.bind("work-sn-02")
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["deletePlanned"], 56)
        self.assertEqual(summary["deleteOk"], 54)
        self.assertEqual(summary["deleteFailed"], 2)
        self.assertEqual(summary["createPlanned"], 56)
        self.assertEqual(summary["createOk"], 56)
        self.assertEqual(len(summary["failedOps"]), 2)
        self.assertEqual(len(self.gateway.crosses["192.0.2.10"]), 58)

        self.gateway.calls.clear()
        self.gateway.fail_keys = set()
        summary = self.bind("work-sn-02")
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["deletePlanned"], 2)
        self.assertEqual(summary["deleteOk"], 2)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(len(self.gateway.crosses["192.0.2.10"]), 56)

    def test_no_persistence_across_service_restart(self):
        self.service.handle_topology(sample_topology())
        self.bind("work-sn-01")
        self.gateway.calls.clear()

        restarted = OcuService(self.gateway, Audit(stream=io.StringIO()))
        first = restarted.handle_topology(sample_topology())
        self.assertEqual(first["skipped"], "relations-not-seen")
        summary = restarted.handle_relations(sample_relations("work-sn-01"))
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(self.gateway.calls, [])

        summary = restarted.handle_relations(sample_relations(None))
        self.assertEqual(summary["deletePlanned"], 56)
        self.assertEqual(self.gateway.crosses["192.0.2.10"], set())

    def test_snapshot_failure_reports_failure_without_actions(self):
        self.gateway.raising_snapshot = True
        self.service.handle_topology(sample_topology())
        summary = self.bind("work-sn-01")
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 56)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(summary["createFailed"], 0)
        self.assertEqual(summary["failedOps"], [])
        self.assertEqual(len(summary["errors"]), 1)
        self.assertIn("snapshot boom", summary["errors"][0])
        self.assertTrue(summary["error"])
        self.assertEqual(self.gateway.calls, [])

    def test_gateway_apply_exception_is_a_failed_batch(self):
        self.gateway.raising_apply = True
        service = OcuService(self.gateway, Audit(stream=io.StringIO()))
        service.handle_topology(sample_topology())
        summary = service.handle_relations(sample_relations("work-sn-01"))
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["createPlanned"], 56)
        self.assertEqual(summary["createOk"], 0)
        self.assertEqual(summary["createFailed"], 56)
        self.assertEqual(len(summary["failedOps"]), 56)
        self.assertEqual(self.gateway.crosses.get("192.0.2.10", set()), set())
        self.assertTrue(summary["error"])

    def test_log_has_verified_and_error_code(self):
        class FailingGateway(StatefulGateway):
            def apply(self, action, ops):
                self.calls.append((action, [op.key for op in ops]))
                return [
                    OpResult(
                        ok=False,
                        error="errorCode=30010323（插损过大）",
                        verified=False,
                        error_code="30010323",
                    )
                    for _ in ops
                ]

        stream = io.StringIO()
        gateway = FailingGateway()
        service = OcuService(gateway, Audit(stream=stream))
        service.handle_topology(sample_topology())
        summary = service.handle_relations(sample_relations("work-sn-01"))
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["failedOps"][0]["errorCode"], "30010323")
        records = [
            json.loads(line)
            for line in stream.getvalue().splitlines()
            if '"cross_op"' in line
        ]
        self.assertTrue(records)
        record = records[0]
        self.assertIn("verified", record)
        self.assertFalse(record["verified"])
        self.assertEqual(record["errorCode"], "30010323")
        self.assertEqual(record["status"], "failed")

    def test_log_contract(self):
        self.service.handle_topology(sample_topology())
        self.bind("work-sn-01")
        records = [json.loads(line) for line in self.stream.getvalue().splitlines()]
        ops = [record for record in records if record["event"] == "cross_op"]
        self.assertEqual(len(ops), 56)
        required = {
            "batch",
            "mode",
            "action",
            "status",
            "ocsIp",
            "backupSuperPod",
            "workSuperPod",
            "plane",
            "pair",
            "downPort",
            "upPort",
            "reason",
        }
        for record in ops:
            self.assertTrue(required.issubset(record), record)
            self.assertEqual(record["action"], "CREATE")
            self.assertEqual(record["status"], "ok")
        summary = [r for r in records if r["event"] == "reconcile"][-1]
        self.assertEqual(summary["ok"], True)
        self.assertEqual(summary["createOk"], 56)
        self.assertEqual(summary["desiredCrosses"], 56)
        self.assertNotIn("failedOps", summary)


class MultiOxcServiceTest(unittest.TestCase):
    def setUp(self):
        self.stream = io.StringIO()
        self.audit = Audit(stream=self.stream)
        self.payload = topology_multi_oxc()
        self.relations = relations_multi_oxc()
        self.desired_map = desired_crosses(self.payload, self.relations)
        self.desired = list(self.desired_map)
        self.gateway = StatefulGateway()
        self.service = OcuService(self.gateway, self.audit)

    def bind(self, relations_payload=None):
        return self.service.handle_relations(relations_payload or self.relations)

    def test_bind_creates_112_across_both_oxcs(self):
        first = self.service.handle_topology(self.payload)
        self.assertEqual(first["skipped"], "relations-not-seen")
        summary = self.bind()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 112)
        self.assertEqual(summary["createPlanned"], 112)
        self.assertEqual(summary["createOk"], 112)
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(len(self.gateway.calls), 1)
        action, keys = self.gateway.calls[0]
        self.assertEqual(action, "CREATE")
        self.assertEqual(len(keys), 112)
        by_ocs = {}
        for key in keys:
            by_ocs[key.ocs_ip] = by_ocs.get(key.ocs_ip, 0) + 1
        self.assertEqual(by_ocs, {OXC1: 56, OXC2: 56})
        self.assertEqual(set(self.gateway.crosses[OXC1]) | set(self.gateway.crosses[OXC2]), set(self.desired))
        self.assertEqual(len(self.gateway.crosses[OXC1]), 56)
        self.assertEqual(len(self.gateway.crosses[OXC2]), 56)
        self.assertEqual(summary["failedOps"], [])

        self.gateway.calls.clear()
        again = self.bind()
        self.assertTrue(again["ok"])
        self.assertEqual(again["createPlanned"], 0)
        self.assertEqual(again["deletePlanned"], 0)
        self.assertEqual(self.gateway.calls, [])

        release = self.bind(load("relations-empty.json"))
        self.assertTrue(release["ok"])
        self.assertEqual(release["deletePlanned"], 112)
        self.assertEqual(release["deleteOk"], 112)
        self.assertEqual(release["createPlanned"], 0)
        self.assertEqual(release["desiredCrosses"], 0)
        self.assertEqual(self.gateway.crosses[OXC1], set())
        self.assertEqual(self.gateway.crosses[OXC2], set())

    def test_port_boundary_unrelated_cross_untouched_preexisting_desired_kept(self):
        present_key = self.desired[0]
        present = self.desired_map[present_key]
        stale = CrossKey.of(present.key.ocs_ip, present.down_port, "999")
        unrelated = CrossKey.of(present.key.ocs_ip, "900", "901")
        self.assertNotEqual(stale, present_key)
        self.gateway.crosses = {
            present.key.ocs_ip: {present_key, stale, unrelated}
        }

        self.service.handle_topology(self.payload)
        summary = self.bind()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 112)
        self.assertEqual(summary["currentRelated"], 2)  # present + stale
        self.assertEqual(summary["deletePlanned"], 1)
        self.assertEqual(summary["deleteOk"], 1)
        self.assertEqual(summary["createPlanned"], 111)
        self.assertEqual(summary["createOk"], 111)
        self.assertEqual(
            [action for action, _ in self.gateway.calls], ["DELETE", "CREATE"]
        )
        self.assertIn(unrelated, self.gateway.crosses[present.key.ocs_ip])
        self.assertNotIn(stale, self.gateway.crosses[present.key.ocs_ip])
        self.assertIn(present_key, self.gateway.crosses[present.key.ocs_ip])
        for key in self.desired:
            self.assertIn(key, self.gateway.crosses[key.ocs_ip])
        self.assertEqual(
            set(self.gateway.crosses[present.key.ocs_ip])
            - {unrelated},
            {key for key in self.desired if key.ocs_ip == present.key.ocs_ip},
        )

        self.gateway.calls.clear()
        release = self.bind(load("relations-empty.json"))
        self.assertTrue(release["ok"])
        self.assertEqual(release["deletePlanned"], 112)
        self.assertEqual(release["createPlanned"], 0)
        self.assertEqual(
            self.gateway.crosses[present.key.ocs_ip], {unrelated}
        )
        self.assertEqual(self.gateway.crosses[OXC2], set())

    def test_deletion_scope_covers_all_protection_pods_not_only_a(self):
        payload = two_backup_pods_payload()
        topology = Topology.parse(payload)
        self.assertEqual(topology.issues, [])
        pod2 = topology.backup_pods["backup-sn-02"]
        stale_port = pod2.ocs["192.0.2.21"].downlinks["1"][0]
        stale = CrossKey.of("192.0.2.21", stale_port, "999")
        unrelated = CrossKey.of("192.0.2.21", "900", "901")
        gateway = StatefulGateway({"192.0.2.21": {stale, unrelated}})
        service = OcuService(gateway, Audit(stream=io.StringIO()))

        service.handle_topology(payload)
        # 只给 A（backup-sn-01）下发关系；B 无关系，期望为空
        summary = service.handle_relations(self.relations)
        self.assertTrue(summary["ok"], summary.get("issues"))
        self.assertEqual(summary["desiredCrosses"], 112)
        self.assertEqual(summary["currentRelated"], 1)  # B 的 protection 端口交叉
        self.assertEqual(summary["deletePlanned"], 1)
        self.assertEqual(summary["deleteOk"], 1)
        self.assertEqual(summary["createPlanned"], 112)
        self.assertEqual(summary["createOk"], 112)
        self.assertNotIn(stale, gateway.crosses["192.0.2.21"])
        self.assertIn(unrelated, gateway.crosses["192.0.2.21"])
        self.assertEqual(len(gateway.crosses[OXC1]), 56)
        self.assertEqual(len(gateway.crosses[OXC2]), 56)

    def test_one_oxc_snapshot_failure_reports_failure_others_continue(self):
        self.gateway.fail_snapshot = {OXC2}
        self.service.handle_topology(self.payload)
        summary = self.bind()
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 112)
        self.assertEqual(summary["createPlanned"], 56)
        self.assertEqual(summary["createOk"], 56)
        self.assertEqual(summary["createFailed"], 0)
        self.assertEqual(len(summary["errors"]), 1)
        self.assertIn(OXC2, summary["errors"][0])
        self.assertEqual(len(self.gateway.crosses[OXC1]), 56)
        self.assertEqual(self.gateway.crosses.get(OXC2, set()), set())
        actions = [(action, len(keys)) for action, keys in self.gateway.calls]
        self.assertEqual(actions, [("CREATE", 56)])
        self.assertTrue(
            all(key.ocs_ip == OXC1 for key in self.gateway.calls[0][1])
        )

        self.gateway.fail_snapshot = set()
        self.gateway.calls.clear()
        summary = self.bind()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["createPlanned"], 56)  # OXC2 缺失的 56 条
        self.assertEqual(summary["createOk"], 56)
        self.assertEqual(summary["deletePlanned"], 0)

    def test_failed_create_reported_in_failed_ops_and_retried(self):
        failed_key = self.desired[0]
        self.gateway.fail_keys = {("CREATE", failed_key)}
        self.service.handle_topology(self.payload)
        summary = self.bind()
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["createPlanned"], 112)
        self.assertEqual(summary["createOk"], 111)
        self.assertEqual(summary["createFailed"], 1)
        self.assertEqual(len(summary["failedOps"]), 1)
        record = summary["failedOps"][0]
        self.assertEqual(record["action"], "CREATE")
        self.assertEqual(record["ocsIp"], failed_key.ocs_ip)
        self.assertEqual(record["downPort"], self.desired_map[failed_key].down_port)
        self.assertEqual(record["upPort"], self.desired_map[failed_key].up_port)
        self.assertEqual(record["error"], "forced failure")
        self.assertEqual(record["errorCode"], "E_FORCED")
        self.assertTrue(summary["error"])

        self.gateway.fail_keys = set()
        self.gateway.calls.clear()
        summary = self.bind()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["createPlanned"], 1)
        self.assertEqual(summary["createOk"], 1)
        for key in self.desired:
            self.assertIn(key, self.gateway.crosses[key.ocs_ip])

    def test_log_records_both_oxcs_for_multi_topology(self):
        self.service.handle_topology(self.payload)
        self.bind()
        records = [json.loads(line) for line in self.stream.getvalue().splitlines()]
        ops = [record for record in records if record["event"] == "cross_op"]
        self.assertEqual(len(ops), 112)
        self.assertEqual({record["ocsIp"] for record in ops}, {OXC1, OXC2})
        self.assertEqual({record["plane"] for record in ops}, {f"p{i}" for i in range(1, 8)})
        for record in ops:
            self.assertEqual(record["action"], "CREATE")
            self.assertEqual(record["status"], "ok")
            self.assertIn("workSuperPod", record)
            self.assertEqual(record["workSuperPod"], "work-sn-01")

    def test_invalid_work_pod_relation_freezes_pod_and_keeps_112(self):
        """H2：已知 server 指向未下发 work pod 不能当成释放，应冻结并报失败。"""
        self.service.handle_topology(self.payload)
        self.bind()  # 先建好 112 条
        before = {
            ip: set(self.gateway.crosses[ip]) for ip in (OXC1, OXC2)
        }
        self.gateway.calls.clear()
        bad = {
            "backupRelations": [
                {
                    "backupServerIP": "192.0.2.10",
                    "physicalSuperPodId": "missing-work-pod",
                }
            ]
        }
        summary = self.service.handle_relations(bad)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 0)
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertTrue(summary["blocked"])
        self.assertTrue(summary["error"])
        self.assertTrue(any("missing-work-pod" in issue for issue in summary["issues"]))
        self.assertEqual(self.gateway.calls, [])
        self.assertEqual(self.gateway.crosses[OXC1], before[OXC1])
        self.assertEqual(self.gateway.crosses[OXC2], before[OXC2])

    def test_duplicate_ai_server_ip_freezes_both_pods_and_keeps_existing(self):
        """H3：重复 AI_SERVER IP 时两个保护节点均冻结，不删除其相关交叉。"""
        payload = conflicting_server_payload()
        topology = Topology.parse(payload)
        pod2 = topology.backup_pods["backup-sn-02"]
        stale_port = pod2.ocs["192.0.2.21"].downlinks["1"][0]
        stale = CrossKey.of("192.0.2.21", stale_port, "999")
        unrelated = CrossKey.of("192.0.2.21", "900", "901")
        gateway = StatefulGateway({"192.0.2.21": {stale, unrelated}})
        service = OcuService(gateway, Audit(stream=io.StringIO()))
        service.handle_topology(payload)
        summary = service.handle_relations(self.relations)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertTrue(summary["blocked"])
        self.assertIn(stale, gateway.crosses["192.0.2.21"])
        self.assertIn(unrelated, gateway.crosses["192.0.2.21"])
        self.assertEqual(gateway.calls, [])

    def test_partial_missing_uplinks_freezes_affected_plane_only(self):
        """H4：拓扑只缺 OXC2 到 L1 的 8 条上联，不能删除该平面已有交叉。"""
        self.service.handle_topology(self.payload)
        self.bind()  # 112 条
        before_c1 = set(self.gateway.crosses[OXC1])
        before_c2 = set(self.gateway.crosses[OXC2])
        self.assertEqual(len(before_c2), 56)
        self.gateway.calls.clear()

        payload = copy.deepcopy(self.payload)
        payload["backupSuperPods"][0]["crossSuperPodLinks"] = [
            link
            for link in payload["backupSuperPods"][0]["crossSuperPodLinks"]
            if not (link["backupOcsIp"] == OXC2 and link["workSwitchIp"] == "L1")
        ]
        summary = self.service.handle_topology(payload)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 104)
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertTrue(summary["blocked"])
        self.assertTrue(summary["error"])
        self.assertEqual(self.gateway.calls, [])
        self.assertEqual(self.gateway.crosses[OXC1], before_c1)
        self.assertEqual(self.gateway.crosses[OXC2], before_c2)


class Npu8x7ServiceTest(unittest.TestCase):
    """新版真实形态（8 NPU×7 端口、12 上联/平面/OXC，其中 8 条被既有交叉占用）。"""

    def setUp(self):
        self.payload = topology_npu_8x7()
        self.relations = relations_multi_oxc()
        self.empty_relations = load("relations-empty.json")
        initial = {}
        for link in self.payload["backupSuperPods"][0]["intraDeviceLinks"]:
            initial.setdefault(link["deviceIp"], set()).add(
                CrossKey.of(link["deviceIp"], link["srcPortName"], link["dstPortName"])
            )
        self.initial = initial
        self.gateway = LogGateway(initial)
        self.service = OcuService(self.gateway, Audit(stream=io.StringIO()))

    def test_bind_creates_56_on_free_uplinks_keeping_existing_112(self):
        self.service.handle_topology(self.payload)
        summary = self.service.handle_relations(self.relations)
        self.assertTrue(summary["ok"], summary.get("error"))
        self.assertEqual(summary["desiredCrosses"], 56)
        self.assertEqual(summary["currentRelated"], 0)
        self.assertEqual(summary["createPlanned"], 56)
        self.assertEqual(summary["createOk"], 56)
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(summary["blocked"], [])
        for ocs_ip in (OXC1, OXC2):
            # 56 条既有业务交叉 + 28 条保护交叉
            self.assertEqual(len(self.gateway.snapshot(ocs_ip)), 84)
            self.assertTrue(self.initial[ocs_ip] <= self.gateway.snapshot(ocs_ip))
        # 既有交叉均未被触碰
        self.assertEqual(self.gateway.snapshot(OXC1) & self.initial[OXC1], self.initial[OXC1])
        self.assertEqual(self.gateway.snapshot(OXC2) & self.initial[OXC2], self.initial[OXC2])

        release = self.service.handle_relations(self.empty_relations)
        self.assertTrue(release["ok"], release.get("error"))
        self.assertEqual(release["desiredCrosses"], 0)
        self.assertEqual(release["deletePlanned"], 56)
        self.assertEqual(release["deleteOk"], 56)
        self.assertEqual(release["createPlanned"], 0)
        self.assertEqual(self.gateway.snapshot(OXC1), self.initial[OXC1])
        self.assertEqual(self.gateway.snapshot(OXC2), self.initial[OXC2])

    def test_log_contract_on_new_shape(self):
        audit_stream = io.StringIO()
        service = OcuService(LogGateway(self.initial), Audit(stream=audit_stream))
        service.handle_topology(self.payload)
        service.handle_relations(self.relations)
        ops = [
            json.loads(line)
            for line in audit_stream.getvalue().splitlines()
            if '"cross_op"' in line
        ]
        self.assertEqual(len(ops), 56)
        self.assertEqual({op["ocsIp"] for op in ops}, {OXC1, OXC2})
        self.assertEqual(
            {op["plane"] for op in ops}, {f"p{i}" for i in range(1, 8)}
        )
        self.assertTrue(all(op["action"] == "CREATE" for op in ops))
        self.assertTrue(all(op["status"] == "ok" for op in ops))


if __name__ == "__main__":
    unittest.main()
