import copy
import unittest

from ocu.model import Topology, parse_relations
from ocu.planner import build_plan
from ocu.samples import relations as sample_relations
from ocu.samples import topology as sample_topology


def _single_plane_payload():
    """从固定样例裁剪出只有 p1 的拓扑，用于不等条数/缺上联的边界测试。"""
    payload = copy.deepcopy(sample_topology())
    backup = payload["backupSuperPods"][0]
    backup["devices"] = [
        device for device in backup["devices"] if device.get("planeId") in (None, "p1")
    ]
    backup["interDeviceLinks"] = [
        link for link in backup["interDeviceLinks"] if link["srcDeviceIp"] == "192.0.2.11"
    ]
    backup["crossSuperPodLinks"] = [
        link for link in backup["crossSuperPodLinks"] if link["workSwitchIp"].endswith(".1")
    ]
    for work_pod in payload["workSuperPods"]:
        work_pod["devices"] = [
            device for device in work_pod["devices"] if device.get("planeId") == "p1"
        ]
    return payload


class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.topology = Topology.parse(sample_topology())

    def test_bind_work_pod_one_gives_56_crosses(self):
        plan = build_plan(self.topology, parse_relations(sample_relations("work-sn-01")))
        desired = plan.pods["backup-sn-01"]
        self.assertIsNotNone(desired)
        self.assertEqual(desired.work_pod_id, "work-sn-01")
        self.assertEqual(len(desired.crosses), 56)
        self.assertEqual(len({c.plane for c in desired.crosses.values()}), 7)

    def test_pairing_is_sorted_and_deterministic(self):
        plan = build_plan(self.topology, parse_relations(sample_relations("work-sn-01")))
        crosses = {
            (c.plane, c.index): c for c in plan.pods["backup-sn-01"].crosses.values()
        }
        first = crosses[("p1", 1)]
        self.assertEqual(first.down_port, "1-1(ODU)")
        self.assertEqual(first.up_port, "2-1(ODU)")
        self.assertEqual(first.key.port_a, "1-1(ODU)")
        self.assertEqual(first.key.port_b, "2-1(ODU)")
        second_plane = crosses[("p2", 1)]
        self.assertEqual(second_plane.down_port, "1-9(ODU)")
        self.assertEqual(second_plane.up_port, "2-9(ODU)")

    def test_switch_target_changes_uplink_side(self):
        plan = build_plan(self.topology, parse_relations(sample_relations("work-sn-02")))
        ports = {c.key.port_b for c in plan.pods["backup-sn-01"].crosses.values()}
        self.assertTrue(all(port.startswith("3-") for port in ports), sorted(ports)[:3])

    def test_empty_relations_means_zero(self):
        plan = build_plan(self.topology, parse_relations(sample_relations(None)))
        desired = plan.pods["backup-sn-01"]
        self.assertIsNotNone(desired)
        self.assertIsNone(desired.work_pod_id)
        self.assertEqual(desired.crosses, {})

    def test_conflicting_targets_skip_pod(self):
        relations = parse_relations(
            {
                "backupRelations": [
                    {"backupServerIP": "192.0.2.21", "physicalSuperPodId": "work-sn-01"},
                    {"backupServerIP": "192.0.2.22", "physicalSuperPodId": "work-sn-02"},
                ]
            }
        )
        plan = build_plan(self.topology, relations)
        self.assertIsNone(plan.pods["backup-sn-01"])
        self.assertTrue(any("违反 0/1" in issue for issue in plan.issues))

    def test_unknown_server_is_reported_and_ignored(self):
        relations = parse_relations(
            {
                "backupRelations": [
                    {"backupServerIP": "10.9.9.9", "physicalSuperPodId": "work-sn-01"}
                ]
            }
        )
        plan = build_plan(self.topology, relations)
        self.assertEqual(plan.pods["backup-sn-01"].crosses, {})
        self.assertTrue(any("10.9.9.9" in issue for issue in plan.issues))

    def test_mismatched_counts_pair_by_smaller_side(self):
        payload = _single_plane_payload()
        links = payload["backupSuperPods"][0]["crossSuperPodLinks"]
        first_w1 = next(
            link for link in links if link["backupOcsPortName"].startswith("2-")
        )
        links.remove(first_w1)
        topology = Topology.parse(payload)
        plan = build_plan(topology, parse_relations(sample_relations("work-sn-01")))
        self.assertEqual(len(plan.pods["backup-sn-01"].crosses), 7)
        self.assertTrue(any("不等" in issue for issue in plan.issues))

    def test_no_uplink_for_target_skips_pod(self):
        payload = _single_plane_payload()
        payload["backupSuperPods"][0]["crossSuperPodLinks"] = []
        topology = Topology.parse(payload)
        plan = build_plan(topology, parse_relations(sample_relations("work-sn-01")))
        self.assertIsNone(plan.pods["backup-sn-01"])


if __name__ == "__main__":
    unittest.main()
