import http.client
import io
import json
import threading
import unittest

from ocu.audit import Audit
from ocu.samples import relations as sample_relations
from ocu.samples import topology as sample_topology
from ocu.gateway import LogGateway
from ocu.server import make_server
from ocu.service import OcuService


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
        body = raw if raw is not None else (
            json.dumps(payload).encode("utf-8") if payload is not None else None
        )
        headers = {"Content-Type": "application/json"} if body is not None else {}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read()
            return response.status, json.loads(data) if data else None
        finally:
            connection.close()

    def test_health(self):
        status, payload = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    def test_end_to_end_topology_then_relations(self):
        status, summary = self.request("POST", "/api/v1/topology", sample_topology())
        self.assertEqual(status, 200)
        self.assertEqual(summary["skipped"], "relations-not-seen")

        status, summary = self.request(
            "POST", "/api/v1/relations", sample_relations("work-sn-01")
        )
        self.assertEqual(status, 200)
        self.assertEqual(summary["createOk"], 56)

        status, state = self.request("GET", "/api/v1/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["appliedCrosses"], 56)
        self.assertEqual(state["backupSuperPods"][0]["workSuperPod"], ["work-sn-01"])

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
