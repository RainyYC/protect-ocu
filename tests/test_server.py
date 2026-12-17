import http.client
import io
import json
import threading
import unittest

from ocu.audit import Audit
from ocu.gateway import LogGateway, OpResult
from ocu.samples import load, relations as sample_relations
from ocu.samples import relations_multi_oxc, topology as sample_topology
from ocu.samples import topology_multi_oxc
from ocu.server import make_server
from ocu.service import OcuService


def _request(port, method, path, payload=None, raw=None):
    body = raw if raw is not None else (
        json.dumps(payload).encode("utf-8") if payload is not None else None
    )
    headers = {"Content-Type": "application/json"} if body is not None else {}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        return response.status, json.loads(data) if data else None
    finally:
        connection.close()


class FailingGateway:
    mode = "fake"

    def snapshot(self, ocs_ip):
        return set()

    def apply(self, action, ops):
        return [
            OpResult(ok=False, error="下发失败", error_code="30010318") for _ in ops
        ]


class SnapshotFailureGateway:
    mode = "fake"

    def snapshot(self, ocs_ip):
        raise RuntimeError("query failed")

    def apply(self, action, ops):
        return []


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.audit = Audit(stream=io.StringIO())
        self.service = OcuService(LogGateway(), self.audit)
        self.server = make_server("127.0.0.1", 0, self.service)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, payload=None, raw=None):
        return _request(self.port, method, path, payload, raw)

    def _with_gateway(self, gateway):
        service = OcuService(gateway, Audit(stream=io.StringIO()))
        server = make_server("127.0.0.1", 0, service)
        port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.addCleanup(stop)
        return service, port

    def test_health(self):
        status, payload = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    def test_end_to_end_topology_then_relations(self):
        status, summary = self.request("POST", "/api/v1/topology", sample_topology())
        self.assertEqual(status, 200)
        self.assertEqual(summary["skipped"], "relations-not-seen")
        self.assertTrue(summary["ok"])

        status, summary = self.request(
            "POST", "/api/v1/relations", sample_relations("work-sn-01")
        )
        self.assertEqual(status, 200)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["createOk"], 56)

        status, state = self.request("GET", "/api/v1/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["lastReconcile"]["desiredCrosses"], 56)
        self.assertEqual(state["lastReconcile"]["createOk"], 56)

    def test_multi_oxc_end_to_end(self):
        status, summary = self.request(
            "POST", "/api/v1/topology", topology_multi_oxc()
        )
        self.assertEqual(status, 200)
        self.assertEqual(summary["skipped"], "relations-not-seen")

        status, summary = self.request(
            "POST", "/api/v1/relations", relations_multi_oxc()
        )
        self.assertEqual(status, 200)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 112)
        self.assertEqual(summary["createPlanned"], 112)
        self.assertEqual(summary["createOk"], 112)
        self.assertEqual(summary["deletePlanned"], 0)

        status, state = self.request("GET", "/api/v1/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["lastReconcile"]["desiredCrosses"], 112)
        self.assertEqual(state["lastReconcile"]["createOk"], 112)

        status, summary = self.request(
            "POST", "/api/v1/relations", load("relations-empty.json")
        )
        self.assertEqual(status, 200)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["deletePlanned"], 112)
        self.assertEqual(summary["deleteOk"], 112)
        self.assertEqual(summary["desiredCrosses"], 0)

    def test_cross_operation_failure_returns_502(self):
        service, port = self._with_gateway(FailingGateway())
        status, summary = _request(
            port, "POST", "/api/v1/topology", topology_multi_oxc()
        )
        self.assertEqual(status, 200)
        status, summary = _request(
            port, "POST", "/api/v1/relations", relations_multi_oxc()
        )
        self.assertEqual(status, 502)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["createPlanned"], 112)
        self.assertEqual(summary["createFailed"], 112)
        self.assertIn("error", summary)
        self.assertTrue(summary["failedOps"])
        self.assertEqual(summary["failedOps"][0]["errorCode"], "30010318")
        state = service.snapshot()
        self.assertFalse(state["lastReconcile"]["ok"])

    def test_invalid_work_pod_relation_returns_502_and_keeps_crosses(self):
        status, _summary = self.request(
            "POST", "/api/v1/topology", topology_multi_oxc()
        )
        self.assertEqual(status, 200)
        status, summary = self.request(
            "POST", "/api/v1/relations", relations_multi_oxc()
        )
        self.assertEqual(status, 200)
        self.assertEqual(summary["createOk"], 112)

        bad = {
            "backupRelations": [
                {
                    "backupServerIP": "192.0.2.10",
                    "physicalSuperPodId": "missing-work-pod",
                }
            ]
        }
        status, summary = self.request("POST", "/api/v1/relations", bad)
        self.assertEqual(status, 502)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["deletePlanned"], 0)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertTrue(summary["blocked"])
        self.assertTrue(summary["error"])

        # 无效关系不能清空已有交叉：恢复有效关系时应是零动作
        status, summary = self.request(
            "POST", "/api/v1/relations", relations_multi_oxc()
        )
        self.assertEqual(status, 200)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["desiredCrosses"], 112)
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(summary["deletePlanned"], 0)

    def test_snapshot_failure_returns_502(self):
        _service, port = self._with_gateway(SnapshotFailureGateway())
        _request(port, "POST", "/api/v1/topology", topology_multi_oxc())
        status, summary = _request(
            port, "POST", "/api/v1/relations", relations_multi_oxc()
        )
        self.assertEqual(status, 502)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["createPlanned"], 0)
        self.assertEqual(len(summary["errors"]), 2)
        self.assertTrue(summary["error"])

    def test_bad_json_is_400(self):
        status, payload = self.request("POST", "/api/v1/topology", raw=b"{")
        self.assertEqual(status, 400)
        self.assertIn("JSON", payload["error"])

    def test_missing_field_is_400(self):
        status, payload = self.request("POST", "/api/v1/topology", {"workSuperPods": []})
        self.assertEqual(status, 400)
        self.assertIn("backupSuperPods", payload["error"])

    def test_unknown_path_is_404(self):
        status, payload = self.request("POST", "/api/v1/nope", {})
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
