import unittest

OCS_IP = "192.0.2.10"
from ocu.gateway import ExecOp
from ocu.model import CrossKey
from ocu.ncet import (
    CONFIG_PATH,
    ELEMENTS_PATH,
    PORTLINKS_PATH,
    Inventory,
    NceTClient,
    NceTGateway,
)

DEV_UUID = "ocs-uuid-0001"


class FakeTransport:
    def __init__(self):
        self.config_posts = []
        self.port_pages = {
            "": {
                "objList": [
                    {
                        "devUuid": DEV_UUID,
                        "devIpv4": OCS_IP,
                        "devName": "DEMO-OCS-01",
                        "portInfoList": [
                            {"portUuid": "u-1-1", "portName": "1-1(ODU)"},
                            {"portUuid": "u-2-1", "portName": "2-1(ODU)"},
                        ],
                    }
                ],
                "isTruncated": True,
                "marker": "m1",
            },
            "m1": {
                "objList": [
                    {
                        "devUuid": DEV_UUID,
                        "devIpv4": OCS_IP,
                        "devName": "DEMO-OCS-01",
                        "portInfoList": [
                            {"portUuid": "u-3-1", "portName": "3-1(ODU)"}
                        ],
                    }
                ],
                "isTruncated": False,
                "marker": "",
            },
        }
        self.config_response = {
            "errors": {
                "error": [
                    {"errorInfo": {"errorCode": "0", "errorDesc": ""}},
                    {"errorInfo": {"errorCode": "7", "errorDesc": "port busy"}},
                ]
            }
        }

    def __call__(self, method, path, body):
        if path == ELEMENTS_PATH:
            return {
                "ietf-network-hardware-inventory:network-elements": {
                    "network-element": [
                        {
                            "uuid": DEV_UUID,
                            "name": "DEMO-OCS-01",
                            "ipv4-address": OCS_IP,
                            "communication-status": "up",
                        }
                    ]
                }
            }
        if path == PORTLINKS_PATH:
            marker = body.get("marker", "")
            return self.port_pages[marker]
        if path == CONFIG_PATH:
            self.config_posts.append(body)
            return self.config_response
        raise AssertionError(f"unexpected path {path}")


def make_op(action="CREATE", port_a="1-1(ODU)", port_b="2-1(ODU)"):
    return ExecOp(
        action=action,
        key=CrossKey.of(OCS_IP, port_a, port_b),
        plane="p1",
        index=1,
        count=8,
        backup_pod_id="backup-sn-01",
        work_pod_id="work-sn-01",
        reason="target-added work-sn-01",
        down_port=port_a,
        up_port=port_b,
    )


class NceTTest(unittest.TestCase):
    def setUp(self):
        self.transport = FakeTransport()
        self.client = NceTClient(
            "https://127.0.0.1:26335", "user", "pass", transport=self.transport
        )
        self.inventory = Inventory(self.client)
        self.gateway = NceTGateway(self.client, self.inventory)

    def test_inventory_pagination_and_lookup(self):
        element = self.inventory.element_by_ip(OCS_IP)
        self.assertEqual(element.uuid, DEV_UUID)
        ports = self.inventory.ports(DEV_UUID)
        self.assertEqual([p.port_name for p in ports], ["1-1(ODU)", "2-1(ODU)", "3-1(ODU)"])
        port = self.inventory.port(OCS_IP, "2-1(ODU)")
        self.assertEqual(port.port_uuid, "u-2-1")

    def test_create_body_and_per_operation_results(self):
        results = self.gateway.apply("CREATE", [make_op(), make_op(port_b="3-1(ODU)")])
        self.assertEqual(len(self.transport.config_posts), 1)
        body = self.transport.config_posts[0]["huawei-nce-dcoxc:input"]
        self.assertEqual(body["action"], "CREATE")
        self.assertEqual(body["deviceLinks"][0]["devUuid"], DEV_UUID)
        links = body["deviceLinks"][0]["oxcLinks"]
        self.assertEqual(len(links), 2)
        port_object = links[0]["aOxcPort"]
        self.assertEqual(
            set(port_object),
            {
                "devUuid",
                "devIpv4",
                "devIpv6",
                "devLogicId",
                "devName",
                "devType",
                "devRole",
                "portUuid",
                "portName",
            },
        )
        self.assertEqual(port_object["portName"], "1-1(ODU)")
        self.assertTrue(results[0].ok)
        self.assertFalse(results[1].ok)
        self.assertIn("7", results[1].error)

    def test_delete_uses_delete_action(self):
        self.gateway.apply("DELETE", [make_op("DELETE")])
        body = self.transport.config_posts[0]["huawei-nce-dcoxc:input"]
        self.assertEqual(body["action"], "DELETE")

    def test_missing_port_fails_without_config_call(self):
        results = self.gateway.apply("CREATE", [make_op(port_b="9-9(ODU)")])
        self.assertFalse(results[0].ok)
        self.assertIn("9-9(ODU)", results[0].error)
        self.assertEqual(self.transport.config_posts, [])

    def test_missing_element_fails(self):
        results = self.gateway.apply(
            "CREATE", [make_op(), make_op()]
        )
        self.assertTrue(results[0].ok)

        gateway = NceTGateway(
            self.client,
            Inventory(
                NceTClient(
                    "https://127.0.0.1:26335",
                    "user",
                    "pass",
                    transport=_ElementMissingTransport(),
                )
            ),
        )
        results = gateway.apply("CREATE", [make_op()])
        self.assertFalse(results[0].ok)
        self.assertIn("找不到 OCS", results[0].error)

    def test_short_error_list_treated_as_failure(self):
        self.transport.config_response = {
            "errors": {"error": [{"errorInfo": {"errorCode": "0", "errorDesc": ""}}]}
        }
        results = self.gateway.apply("CREATE", [make_op(), make_op(port_b="3-1(ODU)")])
        self.assertTrue(results[0].ok)
        self.assertFalse(results[1].ok)
        self.assertIn("条数", results[1].error)


class _ElementMissingTransport(FakeTransport):
    def __call__(self, method, path, body):
        if path == ELEMENTS_PATH:
            return {
                "ietf-network-hardware-inventory:network-elements": {
                    "network-element": []
                }
            }
        return super().__call__(method, path, body)


if __name__ == "__main__":
    unittest.main()
