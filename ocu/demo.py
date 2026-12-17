"""一键演示：按固定场景文件回放。

场景文件 `examples/scenario-protection-switch.json` 同时被
`tests/test_scenario.py` 使用，demo 与测试不再各写一套步骤。
"""

from __future__ import annotations

import http.client
import json
import threading

from .audit import Audit
from .gateway import LogGateway
from .samples import load, scenario
from .server import make_server
from .service import OcuService

_PATHS = {
    "topology": "/api/v1/topology",
    "relations": "/api/v1/relations",
}


def _post(port: int, path: str, payload: dict) -> tuple[int, dict]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(
            "POST", path, body=body, headers={"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        data = json.loads(response.read().decode("utf-8"))
        return response.status, data
    finally:
        connection.close()


def run_demo() -> int:
    scenario_data = scenario()
    audit = Audit()
    service = OcuService(LogGateway(), audit)
    server = make_server("127.0.0.1", 0, service)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    audit.emit(
        "demo_start",
        host="127.0.0.1",
        port=port,
        mode="log",
        scenario=scenario_data["name"],
    )

    try:
        for step in scenario_data["steps"]:
            path = _PATHS[step["interface"]]
            audit.emit(
                "demo_step",
                step=step["step"],
                interface=step["interface"],
                payload=step["payload"],
            )
            status, summary = _post(port, path, load(step["payload"]))
            audit.emit(
                "demo_result",
                step=step["step"],
                httpStatus=status,
                ok=summary.get("ok"),
                skipped=summary.get("skipped"),
                deletePlanned=summary.get("deletePlanned"),
                createPlanned=summary.get("createPlanned"),
                desiredCrosses=summary.get("desiredCrosses"),
            )
        audit.emit("demo_done", state=service.snapshot())
    finally:
        server.shutdown()
        server.server_close()
    return 0
