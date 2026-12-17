import io
import unittest

from ocu.audit import Audit
from ocu.gateway import OpResult
from ocu.samples import load, scenario
from ocu.service import OcuService


class RecordingGateway:
    mode = "fake"

    def __init__(self):
        self.calls = []
        self.crosses = {}

    def snapshot(self, ocs_ip):
        return set(self.crosses.get(ocs_ip, set()))

    def apply(self, action, ops):
        self.calls.append((action, list(ops)))
        for op in ops:
            store = self.crosses.setdefault(op.key.ocs_ip, set())
            if action == "CREATE":
                store.add(op.key)
            else:
                store.discard(op.key)
        return [OpResult(ok=True) for _ in ops]


class ScenarioTest(unittest.TestCase):
    """按固定场景 JSON 回放「同一保护节点换工作节点」。

    场景文件是唯一事实来源：步骤、载荷、期望条数、期望上联前缀都在 JSON 里；
    本测试只负责执行与断言，不复制任何步骤。
    """

    def setUp(self):
        self.gateway = RecordingGateway()
        self.service = OcuService(
            self.gateway, Audit(stream=io.StringIO())
        )
        self.scenario = scenario()
        self.expected = {item["step"]: item for item in self.scenario["expect"]}

    def test_switch_and_switch_back(self):
        self.assertIn("switch-w2", self.expected)
        self.assertIn("switch-back-w1", self.expected)

        for step in self.scenario["steps"]:
            with self.subTest(step=step["step"]):
                expected = self.expected[step["step"]]
                before = len(self.gateway.calls)
                payload = load(step["payload"])
                if step["interface"] == "topology":
                    summary = self.service.handle_topology(payload)
                else:
                    summary = self.service.handle_relations(payload)

                self._assert_summary(summary, expected)
                new_calls = self.gateway.calls[before:]
                self._assert_calls(new_calls, summary, expected)

    def _assert_summary(self, summary, expected):
        if "skipped" in expected:
            self.assertEqual(summary.get("skipped"), expected["skipped"])
        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["deletePlanned"], expected["delete"])
        self.assertEqual(summary["createPlanned"], expected["create"])
        self.assertEqual(
            summary["desiredCrosses"], expected["desiredCrosses"]
        )

    def _assert_calls(self, calls, summary, expected):
        actions = [action for action, _ in calls]

        if expected["delete"] and expected["create"]:
            # 硬约束：先删后建，且各自独立成批
            self.assertEqual(actions, ["DELETE", "CREATE"])
        elif expected["delete"]:
            self.assertEqual(actions, ["DELETE"])
        elif expected["create"]:
            self.assertEqual(actions, ["CREATE"])
        else:
            self.assertEqual(calls, [])

        deletes = [op for action, ops in calls if action == "DELETE" for op in ops]
        creates = [op for action, ops in calls if action == "CREATE" for op in ops]

        if expected["delete"]:
            self.assertEqual(len(deletes), expected["delete"])
            prefix = expected.get("deleteUpPortPrefix")
            if prefix:
                self.assertTrue(
                    all(op.up_port.startswith(prefix) for op in deletes),
                    f"删除项应指向旧工作节点（{prefix}），实际 "
                    f"{sorted({op.up_port for op in deletes})[:3]}",
                )
        if expected["create"]:
            self.assertEqual(len(creates), expected["create"])
            prefix = expected.get("upPortPrefix")
            if prefix:
                self.assertTrue(
                    all(op.up_port.startswith(prefix) for op in creates),
                    f"创建项应指向新工作节点（{prefix}），实际 "
                    f"{sorted({op.up_port for op in creates})[:3]}",
                )

        if expected["delete"] and expected["create"]:
            # 下行端口复用：删的 56 个下行口与建的 56 个完全一致
            self.assertEqual(
                {op.down_port for op in deletes},
                {op.down_port for op in creates},
            )
            self.assertEqual(
                {op.plane for op in deletes}, {op.plane for op in creates}
            )


if __name__ == "__main__":
    unittest.main()
