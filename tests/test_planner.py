import copy
import unittest

from ocu.model import Topology, parse_relations, plane_key
from ocu.planner import build_plan
from ocu.samples import relations as sample_relations
from ocu.samples import relations_multi_oxc, topology as sample_topology
from ocu.samples import topology_multi_oxc
from ocu.samples import topology_npu_8x7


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


def _multi_plane_maps(payload):
    """从原始多 OXC 样例构造 (ocsIp, port) -> 平面号 的两张映射，用于校验不跨平面。"""
    backup = payload["backupSuperPods"][0]
    dev_type = {d["mgmtIp"]: d["deviceType"] for d in backup["devices"]}
    down_plane = {}
    for link in backup["interDeviceLinks"]:
        src, dst = link["srcDeviceIp"], link["dstDeviceIp"]
        if dev_type.get(dst) == "OCS":
            ocs_ip, npu_port, ocs_port = dst, link["srcPortName"], link["dstPortName"]
        elif dev_type.get(src) == "OCS":
            ocs_ip, npu_port, ocs_port = src, link["dstPortName"], link["srcPortName"]
        else:
            continue
        down_plane[(ocs_ip, ocs_port)] = npu_port.rsplit("-", 1)[1]
    switch_plane = {
        device["mgmtIp"]: plane_key(device["planeId"])
        for work_pod in payload["workSuperPods"]
        for device in work_pod["devices"]
    }
    up_plane = {
        (link["backupOcsIp"], link["backupOcsPortName"]): switch_plane[
            link["workSwitchIp"]
        ]
        for link in backup["crossSuperPodLinks"]
    }
    return down_plane, up_plane


def _conflicting_server_payload():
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
        self.assertEqual(len(plan.protection_ports["192.0.2.10"]), 56)

    def test_conflicting_targets_skip_pod_and_freeze_ports(self):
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
        self.assertTrue(plan.blocked)
        self.assertEqual(len(plan.frozen_ports["192.0.2.10"]), 56)
        self.assertEqual(len(plan.protection_ports["192.0.2.10"]), 56)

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

    def test_mismatched_counts_freezes_plane_and_blocks(self):
        payload = _single_plane_payload()
        links = payload["backupSuperPods"][0]["crossSuperPodLinks"]
        first_w1 = next(
            link for link in links if link["backupOcsPortName"].startswith("2-")
        )
        links.remove(first_w1)
        topology = Topology.parse(payload)
        plan = build_plan(topology, parse_relations(sample_relations("work-sn-01")))
        self.assertIsNone(plan.pods["backup-sn-01"])
        self.assertTrue(any("不等" in issue for issue in plan.issues))
        self.assertTrue(plan.blocked)
        self.assertEqual(len(plan.frozen_ports["192.0.2.10"]), 8)

    def test_no_uplink_for_target_skips_pod(self):
        payload = _single_plane_payload()
        payload["backupSuperPods"][0]["crossSuperPodLinks"] = []
        topology = Topology.parse(payload)
        plan = build_plan(topology, parse_relations(sample_relations("work-sn-01")))
        self.assertIsNone(plan.pods["backup-sn-01"])
        self.assertTrue(plan.blocked)
        self.assertTrue(any("没有通往" in issue for issue in plan.issues))
        self.assertEqual(len(plan.frozen_ports["192.0.2.10"]), 8)

    def test_sparse_plane_sets_are_not_zipped_across_planes(self):
        """H1：两侧平面数量相同但集合不连续对应时，不按排序 zip（不跨平面）。"""
        payload = copy.deepcopy(sample_topology())
        for device in payload["backupSuperPods"][0]["devices"]:
            if device.get("planeId") == "p7":
                device["planeId"] = "p8"
        topology = Topology.parse(payload)
        plan = build_plan(topology, parse_relations(sample_relations("work-sn-01")))
        desired = plan.pods["backup-sn-01"]
        self.assertIsNotNone(desired)
        # 平面 1..6 同号匹配（8×6=48），平面 8 没有工作侧同号平面 → 冻结
        self.assertEqual(len(desired.crosses), 48)
        self.assertEqual(
            {cross.plane for cross in desired.crosses.values()},
            {f"p{i}" for i in range(1, 7)},
        )
        self.assertTrue(plan.blocked)
        self.assertTrue(any("没有同号平面" in issue for issue in plan.issues))
        self.assertEqual(len(plan.frozen_ports["192.0.2.10"]), 8)
        # 原始平面 8 的 8 个下联端口没有出现在任何期望交叉里
        links = topology.backup_pods["backup-sn-01"].ocs["192.0.2.10"].downlinks["8"]
        self.assertEqual(len(links), 8)
        for cross in desired.crosses.values():
            self.assertNotIn(cross.down_port, links)

    def test_invalid_work_pod_relation_freezes_pod(self):
        relations = parse_relations(
            {
                "backupRelations": [
                    {"backupServerIP": "192.0.2.21", "physicalSuperPodId": "missing-work"}
                ]
            }
        )
        plan = build_plan(self.topology, relations)
        self.assertIsNone(plan.pods["backup-sn-01"])
        self.assertTrue(plan.blocked)
        self.assertTrue(any("missing-work" in issue for issue in plan.issues))
        self.assertEqual(len(plan.frozen_ports["192.0.2.10"]), 56)

    def test_mixed_valid_and_invalid_relation_for_same_pod_freezes_pod(self):
        relations = parse_relations(
            {
                "backupRelations": [
                    {"backupServerIP": "192.0.2.10", "physicalSuperPodId": "work-sn-01"},
                    {"backupServerIP": "192.0.2.21", "physicalSuperPodId": "missing-work"},
                ]
            }
        )
        plan = build_plan(self.topology, relations)
        self.assertIsNone(plan.pods["backup-sn-01"])
        self.assertTrue(plan.blocked)
        self.assertEqual(len(plan.frozen_ports["192.0.2.10"]), 56)


class MultiOxcPlannerTest(unittest.TestCase):
    def setUp(self):
        self.payload = topology_multi_oxc()
        self.topology = Topology.parse(self.payload)
        self.relations = parse_relations(relations_multi_oxc())

    def test_both_oxc_get_56_crosses_each(self):
        plan = build_plan(self.topology, self.relations)
        self.assertEqual(plan.issues, [])
        desired = plan.pods["backup-sn-01"]
        self.assertIsNotNone(desired)
        self.assertEqual(desired.work_pod_id, "work-sn-01")
        self.assertEqual(len(desired.crosses), 112)
        per_ocs: dict[str, int] = {}
        for key in desired.crosses:
            per_ocs[key.ocs_ip] = per_ocs.get(key.ocs_ip, 0) + 1
        self.assertEqual(per_ocs, {"192.0.2.11": 56, "192.0.2.12": 56})
        self.assertEqual(
            {c.plane for c in desired.crosses.values()},
            {f"p{i}" for i in range(1, 8)},
        )
        self.assertEqual(
            {k for k, v in plan.protection_ports.items() if v},
            {"192.0.2.11", "192.0.2.12"},
        )
        self.assertEqual(plan.blocked, [])

    def test_every_cross_pairs_same_plane(self):
        plan = build_plan(self.topology, self.relations)
        down_plane, up_plane = _multi_plane_maps(self.payload)
        desired = plan.pods["backup-sn-01"]
        for cross in desired.crosses.values():
            ocs_ip = cross.key.ocs_ip
            self.assertEqual(
                down_plane[(ocs_ip, cross.down_port)],
                up_plane[(ocs_ip, cross.up_port)],
                cross,
            )
            self.assertEqual(
                cross.down_port in self.topology.backup_pods["backup-sn-01"]
                .ocs[ocs_ip]
                .downlinks[str(int(cross.plane[1:]))],
                True,
            )

    def test_partial_missing_uplinks_freezes_only_affected_plane(self):
        """H4：只移除 OXC2 到 L1 的 8 条上联，其它平面仍可收敛，受影响端口冻结。"""
        payload = copy.deepcopy(self.payload)
        links = payload["backupSuperPods"][0]["crossSuperPodLinks"]
        payload["backupSuperPods"][0]["crossSuperPodLinks"] = [
            link
            for link in links
            if not (link["backupOcsIp"] == "192.0.2.12" and link["workSwitchIp"] == "L1")
        ]
        topology = Topology.parse(payload)
        plan = build_plan(topology, self.relations)
        desired = plan.pods["backup-sn-01"]
        self.assertIsNotNone(desired)
        self.assertEqual(len(desired.crosses), 104)
        self.assertEqual(
            sum(1 for key in desired.crosses if key.ocs_ip == "192.0.2.12"), 48
        )
        self.assertTrue(plan.blocked)
        self.assertTrue(any("没有通往" in issue for issue in plan.issues))
        frozen = plan.frozen_ports["192.0.2.12"]
        self.assertEqual(len(frozen), 8)
        self.assertEqual(
            frozen,
            set(topology.backup_pods["backup-sn-01"].ocs["192.0.2.12"].downlinks["1"]),
        )

    def test_duplicate_ai_server_ip_freezes_both_pods(self):
        payload = _conflicting_server_payload()
        topology = Topology.parse(payload)
        self.assertEqual(
            topology.conflict_pods, {"backup-sn-01", "backup-sn-02"}
        )
        plan = build_plan(topology, self.relations)
        self.assertIsNone(plan.pods["backup-sn-01"])
        self.assertIsNone(plan.pods["backup-sn-02"])
        self.assertTrue(plan.blocked)

    def test_zero_based_plane_numbering_is_supported(self):
        payload = copy.deepcopy(self.payload)
        backup = payload["backupSuperPods"][0]
        for link in backup["interDeviceLinks"]:
            prefix, suffix = link["srcPortName"].rsplit("-", 1)
            link["srcPortName"] = f"{prefix}-{int(suffix) - 1}"
        for work_pod in payload["workSuperPods"]:
            for device in work_pod["devices"]:
                device["planeId"] = f"p{int(device['planeId'][1:]) - 1}"
        topology = Topology.parse(payload)
        plan = build_plan(topology, self.relations)
        self.assertEqual(plan.issues, [])
        desired = plan.pods["backup-sn-01"]
        self.assertEqual(len(desired.crosses), 112)
        self.assertEqual(
            {c.plane for c in desired.crosses.values()},
            {f"p{i}" for i in range(0, 7)},
        )
        down_plane, up_plane = _multi_plane_maps(payload)
        for cross in desired.crosses.values():
            ocs_ip = cross.key.ocs_ip
            self.assertEqual(
                down_plane[(ocs_ip, cross.down_port)],
                up_plane[(ocs_ip, cross.up_port)],
            )


class Npu8x7PlannerTest(unittest.TestCase):
    """8 NPU×7 端口、每 OXC–L 12 条上联（8 条被既有交叉占用）的新版样例。"""

    def setUp(self):
        self.payload = topology_npu_8x7()
        self.topology = Topology.parse(self.payload)
        self.relations = parse_relations(relations_multi_oxc())

    def test_desired_56_using_free_uplinks(self):
        plan = build_plan(self.topology, self.relations)
        self.assertEqual(plan.issues, [])
        self.assertEqual(plan.blocked, [])
        desired = plan.pods["backup-sn-01"]
        self.assertIsNotNone(desired)
        self.assertEqual(len(desired.crosses), 56)
        self.assertEqual(
            {c.plane for c in desired.crosses.values()},
            {f"p{i}" for i in range(1, 8)},
        )
        per_ocs: dict[str, int] = {}
        for key in desired.crosses:
            per_ocs[key.ocs_ip] = per_ocs.get(key.ocs_ip, 0) + 1
        self.assertEqual(per_ocs, {"192.0.2.11": 28, "192.0.2.12": 28})
        pod = self.topology.backup_pods["backup-sn-01"]
        for cross in desired.crosses.values():
            ocs_ip = cross.key.ocs_ip
            links = pod.ocs[ocs_ip]
            plane_key = cross.plane[1:]
            self.assertIn(cross.down_port, links.downlinks[plane_key])
            all_ups = links.uplinks[("work-sn-01", plane_key)]
            self.assertIn(cross.up_port, all_ups)
            occupied = self.topology.occupied_ports()[ocs_ip]
            self.assertNotIn(cross.up_port, occupied)
            # 同平面内配对
            self.assertIn(
                cross.down_port,
                {c.down_port for c in desired.crosses.values()
                 if c.plane == cross.plane and c.key.ocs_ip == ocs_ip},
            )
        # 每个平面每 OXC 恰好用掉 4 条空闲上联
        for ocs_ip in ("192.0.2.11", "192.0.2.12"):
            for plane in range(1, 8):
                ups = {
                    c.up_port
                    for c in desired.crosses.values()
                    if c.key.ocs_ip == ocs_ip and c.plane == f"p{plane}"
                }
                all_ups = pod.ocs[ocs_ip].uplinks[("work-sn-01", str(plane))]
                occupied = self.topology.occupied_ports()[ocs_ip]
                self.assertEqual(ups, set(all_ups) - occupied)

    def test_existing_intra_crosses_are_not_planned_or_deleted_scope(self):
        plan = build_plan(self.topology, self.relations)
        desired_keys = set(plan.pods["backup-sn-01"].crosses)
        for ocs_ip, links in self.topology.backup_pods["backup-sn-01"].ocs.items():
            for cross in links.existing_crosses:
                self.assertNotIn(cross, desired_keys)
                # 既有交叉的两端都不在 protection_ports
                scope = plan.protection_ports[ocs_ip]
                self.assertFalse(
                    cross.port_a in scope or cross.port_b in scope, cross
                )


class ZeroBasedPlaneTest(unittest.TestCase):
    def test_zero_based_sample_still_works(self):
        payload = topology_npu_8x7()
        for device in payload["workSuperPods"][0]["devices"]:
            device["planeId"] = f"p{int(device['planeId'][1:]) - 1}"
        topology = Topology.parse(payload)
        plan = build_plan(topology, parse_relations(relations_multi_oxc()))
        self.assertEqual(plan.blocked, [])
        self.assertEqual(len(plan.pods["backup-sn-01"].crosses), 56)
        self.assertEqual(
            {c.plane for c in plan.pods["backup-sn-01"].crosses.values()},
            {f"p{i}" for i in range(0, 7)},
        )
        self.assertTrue(any("起点不同" in issue for issue in plan.issues))


if __name__ == "__main__":
    unittest.main()
