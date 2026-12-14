import io
import json
import unittest

from ocu.audit import Audit
from ocu.samples import relations as sample_relations
from ocu.samples import topology as sample_topology
from ocu.gateway import OpResult
from ocu.model import Topology, parse_relations
from ocu.planner import build_plan
from ocu.service import OcuService


class FakeGateway:
    mode = "fake"

    def __init__(self):
        self.calls = []
        self.fail_keys = set()

    def apply(self, action, ops):
        self.calls.append((action, [op.key for op in ops]))
        results = []
        for op in ops:
            if (action, op.key) in self.fail_keys:
                results.append(OpResult(ok=False, error="forced failure"))
            else:
                results.append(OpResult(ok=True))
        return results


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.stream = io.StringIO()
        self.audit = Audit(stream=self.stream)
        self.gateway = FakeGateway()
        self.service = OcuService(self.gateway, self.audit)

    def bind(self, work_pod):
        return self.service.handle_relations(sample_relations(work_pod))

    def plan_keys(self, work_pod):
        plan = build_plan(
            Topology.parse(sample_topology()), parse_relations(sample_relations(work_pod))
        )
        return list(plan.pods["backup-sn-01"].crosses)

    def test_topology_alone_does_not_act(self):
        summary = self.service.handle_topology(sample_topology())
        self.assertEqual(summary["skipped"], "relations-not-seen")
        self.assertEqual(self.gateway.calls, [])

    def test_bind_creates_56(self):
        self.service.handle_topology(sample_topology())
        summary = self.bind("work-sn-01")
        self.assertEqual(summary["createPlanned"], 56)
        self.assertEqual(summary["createOk"], 56)
        self.assertEqual(len(self.gateway.calls), 1)
        action, keys = self.gateway.calls[0]
        self.assertEqual(action, "CREATE")
        self.assertEqual(len(keys), 56)
        self.assertEqual(self.service.snapshot()["appliedCrosses"], 56)

    def test_switch_deletes_before_creates(self):
        self.service.handle_topology(sample_topology())
        self.bind("work-sn-01")
        self.gateway.calls.clear()

        summary = self.bind("work-sn-02")
        self.assertEqual(
            [action for action, _ in self.gateway.calls], ["DELETE", "CREATE"]
        )
        self.assertEqual(summary["deletePlanned"], 56)
        self.assertEqual(summary["createPlanned"], 56)
        self.assertEqual(summary["appliedCrosses"], 56)

        delete_keys = self.gateway.calls[0][1]
        create_keys = self.gateway.calls[1][1]
        self.assertTrue(all(key.port_b.startswith("2-") for key in delete_keys))
        self.assertTrue(all(key.port_b.startswith("3-") for key in create_keys))
        self.assertEqual(
            self.service.snapshot()["backupSuperPods"][0]["workSuperPod"],
            ["work-sn-02"],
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
        self.assertEqual(summary["deletePlanned"], 56)
        self.assertEqual(summary["appliedCrosses"], 0)
        self.assertEqual(self.gateway.calls[0][0], "DELETE")

    def test_partial_create_failure_is_retried(self):
        self.service.handle_topology(sample_topology())
        failing = self.plan_keys("work-sn-01")[:2]
        self.gateway.fail_keys = {("CREATE", key) for key in failing}

        summary = self.bind("work-sn-01")
        self.assertEqual(summary["createOk"], 54)
        self.assertEqual(summary["createFailed"], 2)
        self.assertEqual(self.service.snapshot()["appliedCrosses"], 54)

        self.gateway.calls.clear()
        self.gateway.fail_keys = set()
        summary = self.bind("work-sn-01")
        self.assertEqual(summary["createPlanned"], 2)
        self.assertEqual(summary["createOk"], 2)
        self.assertEqual(self.service.snapshot()["appliedCrosses"], 56)

    def test_partial_delete_failure_stays_in_ledger(self):
        self.service.handle_topology(sample_topology())
        failing = self.plan_keys("work-sn-01")[:2]
        self.gateway.fail_keys = {("DELETE", key) for key in failing}
        self.bind("work-sn-01")

        summary = self.bind("work-sn-02")
        self.assertEqual(summary["deleteOk"], 54)
        self.assertEqual(summary["deleteFailed"], 2)
        self.assertEqual(self.service.snapshot()["appliedCrosses"], 58)

        self.gateway.calls.clear()
        self.gateway.fail_keys = set()
        summary = self.bind("work-sn-02")
        self.assertEqual(summary["deletePlanned"], 2)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(self.service.snapshot()["appliedCrosses"], 56)

    def test_preexisting_crosses_are_never_deleted(self):
        class PreexistingGateway(FakeGateway):
            def apply(self, action, ops):
                self.calls.append((action, [op.key for op in ops]))
                results = []
                for op in ops:
                    if action == "CREATE":
                        results.append(OpResult(ok=True, verified=True, preexisting=True))
                    else:
                        results.append(OpResult(ok=True, verified=True))
                return results

        gateway = PreexistingGateway()
        service = OcuService(gateway, Audit(stream=io.StringIO()))
        service.handle_topology(sample_topology())
        first = service.handle_relations(sample_relations("work-sn-01"))
        self.assertEqual(first["createPlanned"], 56)
        self.assertEqual(first["appliedCrosses"], 0)
        gateway.calls.clear()

        # 重复通知：既有交叉已满足期望，不再重复下发
        again = service.handle_relations(sample_relations("work-sn-01"))
        self.assertEqual(again["createPlanned"], 0)
        self.assertEqual(gateway.calls, [])

        # 释放：既有交叉不是本进程建的，绝不删除
        release = service.handle_relations(sample_relations(None))
        self.assertEqual(release["deletePlanned"], 0)
        self.assertEqual(gateway.calls, [])

    def test_gateway_exception_is_a_failed_batch_not_a_crash(self):
        class RaisingGateway:
            mode = "raise"

            def apply(self, action, ops):
                raise RuntimeError("boom")

        service = OcuService(RaisingGateway(), Audit(stream=io.StringIO()))
        service.handle_topology(sample_topology())
        summary = service.handle_relations(sample_relations("work-sn-01"))
        self.assertEqual(summary["createFailed"], 56)
        self.assertEqual(summary["createOk"], 0)
        self.assertEqual(service.snapshot()["appliedCrosses"], 0)

    def test_log_has_verified_and_error_code(self):
        class FailingGateway:
            mode = "fake"

            def apply(self, action, ops):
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
        service = OcuService(FailingGateway(), Audit(stream=stream))
        service.handle_topology(sample_topology())
        service.handle_relations(sample_relations("work-sn-01"))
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
        self.assertEqual(summary["createOk"], 56)


if __name__ == "__main__":
    unittest.main()
