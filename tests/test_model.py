import copy
import unittest

from ocu.model import PayloadError, Topology, natural_key
from ocu.samples import topology as sample_topology

OCS_IP = "192.0.2.10"


class ModelTest(unittest.TestCase):
    def test_parse_indexes_planes_and_ports(self):
        topology = Topology.parse(sample_topology())
        pod = topology.backup_pods["backup-sn-01"]
        self.assertEqual(pod.ocs.mgmt_ip, OCS_IP)
        self.assertEqual(sorted(pod.downlinks), [f"p{i}" for i in range(1, 8)])
        for plane, ports in pod.downlinks.items():
            self.assertEqual(len(ports), 8, plane)
        self.assertEqual(len(pod.uplinks[("work-sn-01", "p1")]), 8)
        self.assertEqual(len(pod.uplinks[("work-sn-02", "p7")]), 8)

    def test_server_and_switch_indexes(self):
        topology = Topology.parse(sample_topology())
        self.assertEqual(topology.server_to_pod["192.0.2.21"], "backup-sn-01")
        self.assertEqual(topology.server_to_pod["192.0.2.22"], "backup-sn-01")
        self.assertEqual(topology.work_switch["203.0.113.3"], ("work-sn-02", "p3"))

    def test_natural_sort(self):
        ports = ["1-10(ODU)", "1-2(ODU)", "1-1(ODU)"]
        self.assertEqual(sorted(ports, key=natural_key), ["1-1(ODU)", "1-2(ODU)", "1-10(ODU)"])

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
