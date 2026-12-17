import copy
import unittest

from ocu.model import (
    PayloadError,
    Topology,
    natural_key,
    npu_port_plane,
    plane_key,
)
from ocu.samples import topology as sample_topology
from ocu.samples import topology_multi_oxc
from ocu.samples import topology_npu_8x7

OCS_IP = "192.0.2.10"
OXC1 = "192.0.2.11"
OXC2 = "192.0.2.12"


class ModelTest(unittest.TestCase):
    def test_parse_indexes_planes_and_ports(self):
        topology = Topology.parse(sample_topology())
        pod = topology.backup_pods["backup-sn-01"]
        self.assertEqual(sorted(pod.ocs), [OCS_IP])
        links = pod.ocs[OCS_IP]
        self.assertEqual(
            sorted(links.downlinks, key=natural_key),
            [str(i) for i in range(1, 8)],
        )
        for ports in links.downlinks.values():
            self.assertEqual(len(ports), 8)
        self.assertEqual(len(links.uplinks[("work-sn-01", "1")]), 8)
        self.assertEqual(len(links.uplinks[("work-sn-02", "7")]), 8)
        self.assertEqual(topology.issues, [])

    def test_server_and_switch_indexes(self):
        topology = Topology.parse(sample_topology())
        self.assertEqual(topology.server_to_pod["192.0.2.21"], "backup-sn-01")
        self.assertEqual(topology.server_to_pod["192.0.2.22"], "backup-sn-01")
        self.assertEqual(topology.work_switch["198.51.100.1"], ("work-sn-01", "1"))
        self.assertEqual(topology.work_switch["203.0.113.3"], ("work-sn-02", "3"))
        self.assertEqual(topology.work_pods["work-sn-02"].planes["3"], "p3")

    def test_multi_oxc_topology(self):
        topology = Topology.parse(topology_multi_oxc())
        self.assertEqual(topology.issues, [])
        pod = topology.backup_pods["backup-sn-01"]
        self.assertEqual(sorted(pod.ocs), [OXC1, OXC2])
        for ocs_ip in (OXC1, OXC2):
            links = pod.ocs[ocs_ip]
            self.assertEqual(
                sorted(links.downlinks, key=natural_key),
                [str(i) for i in range(1, 8)],
            )
            self.assertEqual(
                links.downlinks["1"], ["1", "8", "15", "22", "29", "36", "43", "50"]
            )
            self.assertEqual(len(links.downlink_ports()), 56)
            self.assertEqual(
                links.uplinks[("work-sn-01", "1")],
                ["57", "58", "59", "60", "61", "62", "63", "64"],
            )
            self.assertEqual(len(links.uplinks), 7)
            self.assertTrue(
                all(len(ports) == 8 for ports in links.uplinks.values())
            )

        self.assertEqual(topology.server_to_pod["192.0.2.10"], "backup-sn-01")
        self.assertEqual(
            topology.work_pods["work-sn-01"].planes,
            {str(i): f"p{i}" for i in range(1, 8)},
        )
        for i in range(1, 8):
            self.assertEqual(topology.work_switch[f"L{i}"], ("work-sn-01", str(i)))
        self.assertEqual(
            {k: len(v) for k, v in topology.protection_ports().items()},
            {OXC1: 56, OXC2: 56},
        )

    def test_inter_device_links_identified_by_device_type_not_link_type(self):
        payload = copy.deepcopy(topology_multi_oxc())
        for link in payload["backupSuperPods"][0]["interDeviceLinks"]:
            link["linkType"] = "ELECTRIC_SWITCH_TO_OCS_DOWNLINK"
        topology = Topology.parse(payload)
        self.assertEqual(topology.issues, [])
        self.assertEqual(len(topology.backup_pods["backup-sn-01"].ocs[OXC1].downlinks), 7)
        self.assertEqual(
            topology.backup_pods["backup-sn-01"].ocs[OXC2].downlinks["7"],
            ["7", "14", "21", "28", "35", "42", "49", "56"],
        )

    def test_npu8x7_topology_parses_existing_crosses_and_aliases(self):
        payload = topology_npu_8x7()
        topology = Topology.parse(payload)
        self.assertEqual(topology.issues, [])
        pod = topology.backup_pods["backup-sn-01"]
        for ocs_ip in (OXC1, OXC2):
            links = pod.ocs[ocs_ip]
            self.assertEqual(len(links.existing_crosses), 56)
            self.assertEqual(
                {plane: len(ports) for plane, ports in links.downlinks.items()},
                {str(i): 4 for i in range(1, 8)},
            )
            self.assertTrue(
                all(len(ports) == 12 for ports in links.uplinks.values())
            )
            self.assertEqual(len(links.downlink_ports()), 28)
        self.assertEqual(
            {ip: len(ports) for ip, ports in topology.occupied_ports().items()},
            {OXC1: 112, OXC2: 112},
        )
        # 既有交叉的 8 条/平面/OXC 占用端口，恰好剩 4 条空闲上联
        links = pod.ocs[OXC1]
        for plane, ups in links.uplinks.items():
            used = {
                cross.port_a
                for cross in links.existing_crosses
                if cross.port_b in ups or cross.port_a in ups
            }
            used |= {
                cross.port_b
                for cross in links.existing_crosses
                if cross.port_b in ups or cross.port_a in ups
            }
            occupied = topology.occupied_ports()[OXC1]
            free = [port for port in ups if port not in occupied]
            self.assertEqual(len(free), 4, (plane, sorted(ups), sorted(used)))

    def test_reversed_ai_server_link_is_still_identified(self):
        payload = copy.deepcopy(topology_multi_oxc())
        link = payload["backupSuperPods"][0]["interDeviceLinks"][0]
        # 原：AI_SERVER NPU0-1 -> OXC1 port 1；反转方向后端点类型仍能识别
        link["srcDeviceIp"], link["dstDeviceIp"] = (
            link["dstDeviceIp"],
            link["srcDeviceIp"],
        )
        link["srcPortName"], link["dstPortName"] = (
            link["dstPortName"],
            link["srcPortName"],
        )
        topology = Topology.parse(payload)
        self.assertEqual(topology.issues, [])
        self.assertIn(
            "1", topology.backup_pods["backup-sn-01"].ocs[OXC1].downlinks["1"]
        )

    def test_npu_plane_parsed_from_port_suffix(self):
        self.assertEqual(npu_port_plane("NPU0-0"), "0")
        self.assertEqual(npu_port_plane("NPU0_1"), "1")
        self.assertEqual(npu_port_plane("NPU12-07"), "7")
        for malformed in ("eth0", "NPU0-ethernet7", "eth0-1", "NPU0-p1", "NPUX-1"):
            self.assertIsNone(npu_port_plane(malformed), malformed)
        self.assertEqual(plane_key("p1"), "1")
        self.assertEqual(plane_key("P01"), "1")
        self.assertEqual(plane_key("7"), "7")
        self.assertEqual(plane_key("  p2 "), "2")

    def test_duplicate_ai_server_across_pods_marks_both_pods_conflicted(self):
        payload = {
            "backupSuperPods": [
                {
                    "superNodeId": "backup-sn-01",
                    "devices": [
                        {"mgmtIp": "192.0.2.10", "deviceType": "AI_SERVER"},
                        {"mgmtIp": "192.0.2.11", "deviceType": "OCS"},
                    ],
                },
                {
                    "superNodeId": "backup-sn-02",
                    "devices": [
                        {"mgmtIp": "192.0.2.10", "deviceType": "AI_SERVER"},
                        {"mgmtIp": "192.0.2.12", "deviceType": "OCS"},
                    ],
                },
            ],
            "workSuperPods": [],
        }
        topology = Topology.parse(payload)
        self.assertNotIn("192.0.2.10", topology.server_to_pod)
        self.assertEqual(
            topology.conflict_pods, {"backup-sn-01", "backup-sn-02"}
        )
        self.assertTrue(any("归属冲突" in issue for issue in topology.issues))

    def test_duplicate_device_ip_within_pod_marks_conflict(self):
        payload = copy.deepcopy(sample_topology())
        devices = payload["backupSuperPods"][0]["devices"]
        devices.append({"mgmtIp": devices[0]["mgmtIp"], "deviceType": "AI_SERVER"})
        topology = Topology.parse(payload)
        self.assertIn("backup-sn-01", topology.conflict_pods)
        self.assertTrue(any("设备 IP 重复" in issue for issue in topology.issues))

    def test_npu_port_without_plane_suffix_is_reported(self):
        payload = copy.deepcopy(topology_multi_oxc())
        payload["backupSuperPods"][0]["interDeviceLinks"][0]["srcPortName"] = "eth0"
        topology = Topology.parse(payload)
        self.assertTrue(
            any("无法解析平面号" in issue for issue in topology.issues),
            topology.issues,
        )
        self.assertEqual(
            len(topology.backup_pods["backup-sn-01"].ocs[OXC1].downlinks["1"]), 7
        )

    def test_work_switch_without_plane_id_is_reported_and_ignored(self):
        payload = copy.deepcopy(sample_topology())
        payload["workSuperPods"][0]["devices"][0].pop("planeId")
        topology = Topology.parse(payload)
        self.assertTrue(any("缺少 planeId" in issue for issue in topology.issues))
        self.assertNotIn(
            payload["workSuperPods"][0]["devices"][0]["mgmtIp"], topology.work_switch
        )

    def test_natural_sort(self):
        ports = ["1-10(ODU)", "1-2(ODU)", "1-1(ODU)"]
        self.assertEqual(
            sorted(ports, key=natural_key), ["1-1(ODU)", "1-2(ODU)", "1-10(ODU)"]
        )

    def test_missing_devices_is_payload_error(self):
        payload = copy.deepcopy(sample_topology())
        payload["backupSuperPods"][0].pop("devices")
        with self.assertRaises(PayloadError):
            Topology.parse(payload)

    def test_wrong_device_type_is_payload_error(self):
        payload = copy.deepcopy(sample_topology())
        payload["workSuperPods"][0]["devices"][0]["deviceType"] = "NOT_A_TYPE"
        with self.assertRaises(PayloadError):
            Topology.parse(payload)


if __name__ == "__main__":
    unittest.main()
