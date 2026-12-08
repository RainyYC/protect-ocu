"""NCE-T 适配：网元/端口清单（UUID 解析）与 config-oxclinks 下发。

注意：清单只用于拼装 NCE-T 报文所需的 UUID，不参与「期望状态」计算；
状态仍只来自拓扑接口与本地 applied 账本。
"""

from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .gateway import ExecOp, OpResult

ELEMENTS_PATH = (
    "/restconf/v2/data/ietf-network-hardware-inventory:"
    "network-hardware-inventory/network-elements"
)
PORTLINKS_PATH = "/restconf/v1/data/huawei-nce-dcoxc:query-portlinks"
CONFIG_PATH = "/restconf/v1/data/huawei-nce-dcoxc:config-oxclinks"


class NceTError(RuntimeError):
    """NCE-T 调用失败（网络、认证、报文、响应格式）。"""


@dataclass(frozen=True, slots=True)
class Element:
    uuid: str
    name: str
    ipv4: str


@dataclass(frozen=True, slots=True)
class PortRef:
    dev_uuid: str
    dev_name: str
    dev_ipv4: str
    port_uuid: str
    port_name: str


Transport = Callable[[str, str, Any], Any]


class NceTClient:
    """最小 RESTCONF 客户端；transport 可注入（测试用）。"""

    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        timeout: float = 10.0,
        transport: Transport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        self._auth = f"Basic {token}"

    def get(self, path: str) -> Any:
        return self._request("GET", path, None)

    def post(self, path: str, body: Any) -> Any:
        return self._request("POST", path, body)

    def _request(self, method: str, path: str, body: Any) -> Any:
        if self._transport is not None:
            return self._transport(method, path, body)

        url = self.base_url + path
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": self._auth,
            },
        )
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # 与接口文档中的 curl -k 对齐
        try:
            with urllib.request.urlopen(
                request, timeout=self._timeout, context=context
            ) as response:
                payload = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise NceTError(f"NCE-T HTTP {exc.code}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise NceTError(f"NCE-T 连接失败: {exc.reason}") from exc
        try:
            return json.loads(payload)
        except json.JSONDecodeError as exc:
            raise NceTError("NCE-T 响应不是合法 JSON") from exc


class Inventory:
    """网元与端口清单缓存。"""

    def __init__(self, client: NceTClient) -> None:
        self._client = client
        self._elements: list[Element] | None = None
        self._ports: dict[str, list[PortRef]] = {}

    def elements(self) -> list[Element]:
        if self._elements is None:
            data = self._client.get(ELEMENTS_PATH)
            container = data.get("ietf-network-hardware-inventory:network-elements")
            items = (container or {}).get("network-element") or []
            elements: list[Element] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                elements.append(
                    Element(
                        uuid=str(item.get("uuid", "")),
                        name=str(item.get("name", "")),
                        ipv4=str(item.get("ipv4-address", "")),
                    )
                )
            self._elements = elements
        return self._elements

    def element_by_ip(self, ip: str) -> Element | None:
        for element in self.elements():
            if element.ipv4 == ip:
                return element
        return None

    def ports(self, dev_uuid: str) -> list[PortRef]:
        if dev_uuid in self._ports:
            return self._ports[dev_uuid]

        collected: list[PortRef] = []
        marker = ""
        seen_markers: set[str] = set()
        while True:
            body = {
                "limit": 1000,
                "marker": marker,
                "huawei-nce-dcoxc:input": {"devUuid": dev_uuid},
            }
            data = self._client.post(PORTLINKS_PATH, body)
            for device in data.get("objList") or []:
                if not isinstance(device, dict):
                    continue
                if str(device.get("devUuid", "")) != dev_uuid:
                    continue
                for port in device.get("portInfoList") or []:
                    if not isinstance(port, dict):
                        continue
                    collected.append(
                        PortRef(
                            dev_uuid=dev_uuid,
                            dev_name=str(device.get("devName", "")),
                            dev_ipv4=str(device.get("devIpv4", "")),
                            port_uuid=str(port.get("portUuid", "")),
                            port_name=str(port.get("portName", "")),
                        )
                    )
            truncated = bool(data.get("isTruncated"))
            next_marker = str(data.get("marker") or "")
            if not truncated or not next_marker or next_marker in seen_markers:
                break
            seen_markers.add(next_marker)
            marker = next_marker

        self._ports[dev_uuid] = collected
        return collected

    def port(self, ocs_ip: str, port_name: str) -> PortRef | None:
        element = self.element_by_ip(ocs_ip)
        if element is None:
            return None
        target = port_name.strip()
        for port in self.ports(element.uuid):
            if port.port_name.strip() == target:
                return port
        return None


def _port_object(ref: PortRef) -> dict[str, str]:
    """NCE-T 要求的 9 字段端口对象。"""
    return {
        "devUuid": ref.dev_uuid,
        "devIpv4": ref.dev_ipv4,
        "devIpv6": "",
        "devLogicId": "",
        "devName": ref.dev_name,
        "devType": "OXC",
        "devRole": "",
        "portUuid": ref.port_uuid,
        "portName": ref.port_name,
    }


def _extract_errors(data: Any) -> list[tuple[str, str]]:
    container = data.get("errors") if isinstance(data, dict) else None
    if not isinstance(container, dict):
        return []
    raw = container.get("error")
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    results: list[tuple[str, str]] = []
    for item in raw:
        info = item.get("errorInfo") if isinstance(item, dict) else None
        if isinstance(info, dict):
            results.append(
                (str(info.get("errorCode", "")), str(info.get("errorDesc", "")))
            )
        elif isinstance(item, dict):
            results.append(
                (str(item.get("errorCode", "")), str(item.get("errorDesc", "")))
            )
        else:
            results.append(("", ""))
    return results


class NceTGateway:
    """真实下发：按 OCS 分组批量 CREATE/DELETE，逐条映射返回结果。"""

    mode = "ncet"

    def __init__(self, client: NceTClient, inventory: Inventory) -> None:
        self._client = client
        self._inventory = inventory

    def apply(self, action: str, ops: list[ExecOp]) -> list[OpResult]:
        results = [OpResult(ok=False, error="未执行") for _ in ops]
        groups: dict[str, list[int]] = {}
        for index, op in enumerate(ops):
            groups.setdefault(op.key.ocs_ip, []).append(index)

        for ocs_ip, indexes in groups.items():
            element = self._inventory.element_by_ip(ocs_ip)
            if element is None:
                for index in indexes:
                    results[index] = OpResult(
                        ok=False, error=f"NCE-T 网元清单中找不到 OCS {ocs_ip}"
                    )
                continue

            links: list[dict] = []
            valid_indexes: list[int] = []
            for index in indexes:
                op = ops[index]
                port_a = self._inventory.port(ocs_ip, op.key.port_a)
                port_b = self._inventory.port(ocs_ip, op.key.port_b)
                missing = [
                    name
                    for name, ref in ((op.key.port_a, port_a), (op.key.port_b, port_b))
                    if ref is None
                ]
                if missing:
                    results[index] = OpResult(
                        ok=False,
                        error=f"NCE-T 端口清单中找不到：{','.join(missing)}",
                    )
                    continue
                links.append(
                    {
                        "aOxcPort": _port_object(port_a),  # type: ignore[arg-type]
                        "zOxcPort": _port_object(port_b),  # type: ignore[arg-type]
                    }
                )
                valid_indexes.append(index)

            if not links:
                continue

            body = {
                "huawei-nce-dcoxc:input": {
                    "action": action,
                    "deviceLinks": [{"devUuid": element.uuid, "oxcLinks": links}],
                }
            }
            try:
                data = self._client.post(CONFIG_PATH, body)
            except NceTError as exc:
                for index in valid_indexes:
                    results[index] = OpResult(ok=False, error=str(exc))
                continue

            errors = _extract_errors(data)
            if not errors:
                for index in valid_indexes:
                    results[index] = OpResult(
                        ok=False, error="NCE-T 响应缺少 errors.error，按失败处理"
                    )
                continue
            for position, index in enumerate(valid_indexes):
                if position >= len(errors):
                    results[index] = OpResult(
                        ok=False, error="NCE-T 返回结果条数少于下发条数，按失败处理"
                    )
                    continue
                code, desc = errors[position]
                if code == "0":
                    results[index] = OpResult(ok=True)
                else:
                    results[index] = OpResult(
                        ok=False, error=f"errorCode={code} {desc}".strip()
                    )

        return results
