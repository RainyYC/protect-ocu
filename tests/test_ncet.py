import unittest

from ocu.gateway import ExecOp
from ocu.model import CrossKey
from ocu.ncet import (
    CONFIG_PATH,
    OXCLINKS_PATH,
    PORTLINKS_PATH,
    Inventory,
    NceTClient,
    NceTGateway,
    NceTError,
)

OCS_IP = "192.0.2.10"
OCS2_IP = "203.0.113.20"
OCS_UUID = "ocs-uuid-0001"
OCS2_UUID = "ocs-uuid-0002"
DEV_TYPE = "OptiXtrans DX808"
DEV_NAME = "DEMO-OCS-01"
LOGIC_ID = "NE=167775070"


def port_name(n: int) -> str:
    return f"Shelf0-1-P1OM256-{100 + n}(R{100 + n}/T{100 + n})"


PORTS = [port_name(i) for i in range(1, 9)]


class FakeNceT:
    """最小 NCE-T 仿真：交叉清单/端口清单/config-oxclinks。"""

    def __init__(self, ips=(OCS_IP,), ports_per_device=8, page_size=1000):
        self.uuid = {OCS_IP: OCS_UUID, OCS2_IP: OCS2_UUID}
        self.uuid_to_ip = {v: k for k, v in self.uuid.items()}
        self.state = {ip: set() for ip in ips}
        self.ports = {
            ip: [port_name(i) for i in range(1, ports_per_device + 1)] for ip in ips
        }
        self.page_size = page_size
        self.port_shape = "portLinks"
        self.blackhole = False
        self.error_codes = {}
        self.error_messages = {}
        # "none"=errors:null；"aggregate"=整批一条聚合结果；
        # "per_op"=逐条；"short"=只回一条（模拟条数不足）
        self.response_style = "none"
        self.fail_ips = set()
        self.tamper_remove = set()
        self.requests = []

    def __call__(self, method, path, body):
        self.requests.append((path, body))
        if method != "POST":
            raise AssertionError(f"unexpected method {method}")
        if path == OXCLINKS_PATH:
            return self._oxclinks()
        if path == PORTLINKS_PATH:
            return self._portlinks(body)
        if path == CONFIG_PATH:
            return self._config(body)
        raise AssertionError(f"unexpected path {path}")

    def _port_obj(self, ip, name):
        return {
            "devUuid": self.uuid[ip],
            "devIpv4": ip,
            "devIpv6": "",
            "devLogicId": LOGIC_ID,
            "devName": DEV_NAME,
            "devType": DEV_TYPE,
            "devRole": "OXC",
            "portUuid": "port-" + name[-8:],
            "portName": name,
        }

    def _oxclinks(self):
        obj_list = []
        for ip, pairs in self.state.items():
            links = []
            for pair in sorted(pairs):
                a, b = sorted(pair)
                links.append(
                    {
                        "aOxcPort": self._port_obj(ip, a),
                        "zOxcPort": self._port_obj(ip, b),
                        "direction": "DUAL_FIBER_BIDIRECTIONAL",
                        "linkState": "NORMAL",
                    }
                )
            if links:
                obj_list.append({"devUuid": self.uuid[ip], "oxcLinks": links})
        return {"objList": obj_list}

    def _portlinks(self, body):
        if body["huawei-nce-dcoxc:input"]["devUuid"] is not None:
            raise AssertionError("query-portlinks 的 input.devUuid 必须是 null")
        marker = body.get("marker", "")
        offset = int(marker) if marker else 0
        flat = [(ip, name) for ip in self.state for name in self.ports[ip]]
        page = flat[offset : offset + self.page_size]
        next_offset = offset + self.page_size
        truncated = next_offset < len(flat)

        by_ip = {}
        for ip, name in page:
            by_ip.setdefault(ip, []).append(name)

        obj_list = []
        for ip, names in by_ip.items():
            if self.port_shape == "portInfoList":
                obj_list.append(
                    {
                        "devUuid": self.uuid[ip],
                        "devIpv4": ip,
                        "devName": DEV_NAME,
                        "devType": DEV_TYPE,
                        "portInfoList": [
                            {"portUuid": "port-" + name[-8:], "portName": name}
                            for name in names
                        ],
                    }
                )
            elif self.port_shape == "single":
                obj_list.extend(
                    {"devUuid": self.uuid[ip], "oxcPort": self._port_obj(ip, name)}
                    for name in names
                )
            else:
                obj_list.append(
                    {
                        "devUuid": self.uuid[ip],
                        "devIpv4": ip,
                        "devName": DEV_NAME,
                        "devType": DEV_TYPE,
                        "portLinks": [
                            {"oxcPort": self._port_obj(ip, name)} for name in names
                        ],
                    }
                )
        return {
            "objList": obj_list,
            "isTruncated": truncated,
            "marker": str(next_offset) if truncated else "",
        }

    def _config(self, body):
        # 真实报文外形：huawei-nce-dcoxc:oxclink + action=ADD/DELETE
        if "huawei-nce-dcoxc:input" in body:
            return {"errors": None}  # 旧外形：静默失效
        if body.get("action") not in ("ADD", "DELETE"):
            return {"errors": None}
        payload = body["huawei-nce-dcoxc:oxclink"][0]
        action = "CREATE" if body["action"] == "ADD" else "DELETE"
        links = payload["oxcLinks"]
        dev_uuid = payload["devUuid"]
        ip = self.uuid_to_ip[dev_uuid]
        if ip in self.fail_ips:
            raise NceTError(f"simulated failure for {ip}")
        if self.blackhole:
            return {"errors": None}

        for pair in self.tamper_remove:
            self.state[ip].discard(pair)

        errors = []
        first_bad = None
        for link in links:
            a = link["aOxcPort"]["portName"]
            b = link["zOxcPort"]["portName"]
            pair = frozenset((a, b))
            code, desc = self.error_codes.get((ip, pair), ("0", ""))
            message = self.error_messages.get(code, "")
            errors.append(
                {
                    "errorInfo": {"errorCode": code, "errorDesc": desc},
                    "errorMessage": message,
                }
            )
            if code == "0":
                if action == "CREATE":
                    self.state[ip].add(pair)
                else:
                    self.state[ip].discard(pair)
            elif first_bad is None:
                first_bad = code

        if self.response_style == "aggregate":
            if first_bad is not None:
                return {
                    "errors": {
                        "error": [
                            {
                                "errorInfo": {"errorCode": first_bad, "errorDesc": ""},
                                "errorMessage": self.error_messages.get(
                                    first_bad, "设备忙"
                                ),
                            }
                        ]
                    }
                }
            return {"errors": {"error": [{"errorInfo": {"errorCode": "0"}}]}}
        if self.response_style == "per_op":
            return {"errors": {"error": errors}}
        if self.response_style == "short":
            return {"errors": {"error": errors[:1]}}
        return {"errors": None}


def make_op(action="CREATE", a=None, b=None, ip=OCS_IP):
    a = a or PORTS[0]
    b = b or PORTS[1]
    return ExecOp(
        action=action,
        key=CrossKey.of(ip, a, b),
        plane="p1",
        index=1,
        count=1,
        backup_pod_id="backup-sn-01",
        work_pod_id="work-sn-01",
        reason="test",
        down_port=a,
        up_port=b,
    )


class NceTAdapterTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeNceT()
        self.client = NceTClient("https://ncet", "user", "pass", transport=self.fake)
        self.inventory = Inventory(self.client)
        self.gateway = NceTGateway(self.client, self.inventory)

    def test_port_object_uses_real_fields_and_null_dev_uuid(self):
        port = self.inventory.port(OCS_IP, PORTS[0])
        self.assertIsNotNone(port)
        obj = port.as_object()
        self.assertEqual(
            set(obj),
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
        self.assertEqual(obj["devUuid"], OCS_UUID)
        self.assertEqual(obj["devIpv4"], OCS_IP)
        self.assertEqual(obj["devType"], DEV_TYPE)
        self.assertEqual(obj["devRole"], "OXC")
        self.assertEqual(obj["devLogicId"], LOGIC_ID)
        self.assertEqual(obj["portName"], PORTS[0])

        bodies = [b for p, b in self.fake.requests if p == PORTLINKS_PATH]
        self.assertTrue(bodies)
        self.assertIsNone(bodies[0]["huawei-nce-dcoxc:input"]["devUuid"])

    def test_device_falls_back_to_ports_when_crosses_empty(self):
        self.assertEqual(self.fake.state[OCS_IP], set())
        device = self.inventory.device(OCS_IP)
        self.assertIsNotNone(device)
        self.assertEqual(device.dev_uuid, OCS_UUID)
        self.assertEqual(device.dev_type, DEV_TYPE)

    def test_device_discovered_from_oxclinks(self):
        self.fake.state[OCS_IP].add(frozenset((PORTS[0], PORTS[1])))
        inventory = Inventory(NceTClient("https://ncet", "u", "p", transport=self.fake))
        self.assertEqual(inventory.device(OCS_IP).dev_uuid, OCS_UUID)

    def test_portlinks_pagination_and_portinfo_shape(self):
        self.fake.page_size = 3
        self.fake.port_shape = "portInfoList"
        self.fake.state = {OCS_IP: set(), OCS2_IP: set()}
        self.fake.ports = {
            OCS_IP: [port_name(i) for i in range(1, 9)],
            OCS2_IP: [port_name(i) for i in range(1, 9)],
        }
        inventory = Inventory(NceTClient("https://ncet", "u", "p", transport=self.fake))
        ports = inventory.ports()
        self.assertEqual(len(ports), 16)
        self.assertFalse(inventory.warnings)
        self.assertEqual(
            sum(1 for path, _ in self.fake.requests if path == PORTLINKS_PATH), 6
        )

    def test_create_is_verified_by_snapshot(self):
        result = self.gateway.apply("CREATE", [make_op()])
        self.assertTrue(result[0].ok, result[0].error)
        self.assertIn(frozenset((PORTS[0], PORTS[1])), self.fake.state[OCS_IP])

    def test_http_200_without_change_is_failure(self):
        self.fake.blackhole = True
        result = self.gateway.apply("CREATE", [make_op()])
        self.assertFalse(result[0].ok)
        self.assertIn("回查未生效", result[0].error)

    def test_idempotent_create_is_success(self):
        self.fake.state[OCS_IP].add(frozenset((PORTS[0], PORTS[1])))
        self.fake.blackhole = True
        result = self.gateway.apply("CREATE", [make_op()])
        self.assertTrue(result[0].ok, result[0].error)
        self.assertTrue(result[0].preexisting)

    def test_new_create_is_not_preexisting(self):
        result = self.gateway.apply("CREATE", [make_op()])
        self.assertTrue(result[0].ok)
        self.assertFalse(result[0].preexisting)

    def test_delete_is_verified(self):
        self.fake.state[OCS_IP].add(frozenset((PORTS[0], PORTS[1])))
        result = self.gateway.apply("DELETE", [make_op("DELETE")])
        self.assertTrue(result[0].ok, result[0].error)
        self.assertNotIn(frozenset((PORTS[0], PORTS[1])), self.fake.state[OCS_IP])

    def test_delete_blackhole_is_failure(self):
        self.fake.state[OCS_IP].add(frozenset((PORTS[0], PORTS[1])))
        self.fake.blackhole = True
        result = self.gateway.apply("DELETE", [make_op("DELETE")])
        self.assertFalse(result[0].ok)
        self.assertIn("回查未生效", result[0].error)

    def test_out_of_scope_change_fails_batch(self):
        extra = frozenset((PORTS[2], PORTS[3]))
        self.fake.state[OCS_IP].add(extra)
        self.fake.tamper_remove = {extra}
        result = self.gateway.apply("CREATE", [make_op()])
        self.assertFalse(result[0].ok)
        self.assertIn("越界变更", result[0].error)

    def test_30010323_is_reported_per_pair_when_response_is_per_op(self):
        self.fake.response_style = "per_op"
        self.fake.error_codes[(OCS_IP, frozenset((PORTS[0], PORTS[1])))] = (
            "30010323",
            "插损过大",
        )
        result = self.gateway.apply(
            "CREATE",
            [make_op(a=PORTS[0], b=PORTS[1]), make_op(a=PORTS[2], b=PORTS[3])],
        )
        self.assertFalse(result[0].ok)
        self.assertEqual(result[0].error_code, "30010323")
        self.assertIn("30010323", result[0].error)
        self.assertTrue(result[1].ok, result[1].error)

    def test_aggregate_success_applies_to_whole_batch(self):
        self.fake.response_style = "aggregate"
        result = self.gateway.apply(
            "CREATE",
            [make_op(a=PORTS[0], b=PORTS[1]), make_op(a=PORTS[2], b=PORTS[3])],
        )
        self.assertTrue(all(r.ok for r in result), [r.error for r in result])
        self.assertTrue(all(r.verified for r in result))
        self.assertIn(frozenset((PORTS[0], PORTS[1])), self.fake.state[OCS_IP])
        self.assertIn(frozenset((PORTS[2], PORTS[3])), self.fake.state[OCS_IP])

    def test_aggregate_failure_fails_whole_batch_with_error_message(self):
        self.fake.response_style = "aggregate"
        self.fake.error_codes[(OCS_IP, frozenset((PORTS[0], PORTS[1])))] = (
            "30010323",
            "",
        )
        self.fake.error_messages["30010323"] = "设备忙"
        result = self.gateway.apply(
            "CREATE",
            [make_op(a=PORTS[0], b=PORTS[1]), make_op(a=PORTS[2], b=PORTS[3])],
        )
        self.assertFalse(result[0].ok)
        self.assertFalse(result[1].ok)
        self.assertEqual(result[0].error_code, "30010323")
        self.assertIn("设备忙", result[0].error)
        self.assertIn("插损过大", result[0].error)

    def test_short_error_list_fails_all(self):
        self.fake.response_style = "short"
        self.fake.error_codes[(OCS_IP, frozenset((PORTS[0], PORTS[1])))] = (
            "30010323",
            "插损过大",
        )
        result = self.gateway.apply(
            "CREATE",
            [make_op(a=PORTS[0], b=PORTS[1]), make_op(a=PORTS[2], b=PORTS[3])],
        )
        self.assertFalse(result[0].ok)
        self.assertFalse(result[1].ok)
        self.assertIn("30010323", result[1].error)

    def test_body_shape_action_and_direction(self):
        self.gateway.apply("CREATE", [make_op()])
        body = [b for p, b in self.fake.requests if p == CONFIG_PATH][0]
        self.assertEqual(body["action"], "ADD")
        self.assertEqual(
            body["huawei-nce-dcoxc:oxclink"][0]["devUuid"], OCS_UUID
        )
        link = body["huawei-nce-dcoxc:oxclink"][0]["oxcLinks"][0]
        self.assertEqual(link["direction"], "DUAL_FIBER_BIDIRECTIONAL")
        self.assertEqual(link["aOxcPort"]["portName"], PORTS[0])
        self.gateway.apply("DELETE", [make_op("DELETE")])
        body2 = [b for p, b in self.fake.requests if p == CONFIG_PATH][-1]
        self.assertEqual(body2["action"], "DELETE")

    def test_empty_portlist_raises(self):
        self.fake.ports = {OCS_IP: []}
        self.fake.state = {OCS_IP: set()}
        inventory = Inventory(NceTClient("https://ncet", "u", "p", transport=self.fake))
        with self.assertRaises(NceTError):
            inventory.ports()

    def test_error_code_dictionary(self):
        from ocu.ncet import format_error

        self.assertIn("RESTCONF", format_error("30010318", ""))
        self.assertIn("插损过大", format_error("30010323", ""))

    def test_one_ocs_failure_does_not_stop_the_other(self):
        self.fake.state[OCS2_IP] = set()
        self.fake.ports[OCS2_IP] = PORTS[:]
        self.fake.fail_ips = {OCS_IP}
        result = self.gateway.apply(
            "CREATE",
            [make_op(), make_op(a=PORTS[0], b=PORTS[1], ip=OCS2_IP)],
        )
        self.assertFalse(result[0].ok)
        self.assertTrue(result[1].ok, result[1].error)

    def test_snapshot_returns_cross_keys(self):
        self.fake.state[OCS_IP].add(frozenset((PORTS[0], PORTS[1])))
        self.assertEqual(
            self.gateway.snapshot(OCS_IP),
            {CrossKey.of(OCS_IP, PORTS[0], PORTS[1])},
        )

    def test_opener_has_no_system_proxy_handler(self):
        # ProxyHandler({}) 让 build_opener 跳过默认代理处理器；最终 opener 里没有
        # ProxyHandler，意味着不会读取 http_proxy/https_proxy（内网强制代理会 407）。
        handlers = [type(h).__name__ for h in self.client._opener.handlers]
        self.assertNotIn("ProxyHandler", handlers)


if __name__ == "__main__":
    unittest.main()
