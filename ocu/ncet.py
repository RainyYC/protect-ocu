"""NCE-T 适配：契约上不存在网元清单（network-elements）。

设备标识与端口 UUID 全部来自：
- ``query-oxclinks``：交叉清单里的 aOxcPort/zOxcPort 自带 devUuid/devIpv4/devName/devType/devLogicId；
- ``query-portlinks``：端口清单（实测形态是 ``portLinks[].oxcPort``，兼容 ``portInfoList`` 与单条 oxcPort）。

约定：
- ``query-portlinks`` 的 ``input.devUuid`` 必须为 ``null``，按 IP/UUID 在本地过滤；
- 必须绕过系统代理（内网常被强制代理拦截）；
- 下发后必须回查 ``query-oxclinks`` 判定生效：HTTP 200 与 ``errors: null`` 不携带成功语义。
"""

from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .gateway import ExecOp, OpResult
from .model import CrossKey

OXCLINKS_PATH = "/restconf/v1/data/huawei-nce-dcoxc:query-oxclinks"
PORTLINKS_PATH = "/restconf/v1/data/huawei-nce-dcoxc:query-portlinks"
CONFIG_PATH = "/restconf/v1/data/huawei-nce-dcoxc:config-oxclinks"

PAGE_LIMIT = 1000

# 实测错误码字典（来自 NCE-T 真机）
ERROR_CODES = {
    "30010318": "RESTCONF 侧端口对不可用（重试无效）",
    "30010323": "GUI 预检：插损过大（物理光路不可用）",
}


def format_error(code: str, desc: str) -> str:
    """统一错误文案；errorDesc 常为空，用字典补语义。"""
    text = f"errorCode={code}".strip()
    if desc:
        text += f" {desc}"
    meaning = ERROR_CODES.get(code)
    if meaning:
        text += f"（{meaning}）"
    return text


class NceTError(RuntimeError):
    """NCE-T 接口不通、报文非法或下发未生效。"""


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    dev_uuid: str
    dev_name: str
    dev_type: str
    dev_logic_id: str


@dataclass(frozen=True, slots=True)
class PortInfo:
    dev_uuid: str
    dev_ipv4: str
    dev_ipv6: str
    dev_logic_id: str
    dev_name: str
    dev_type: str
    dev_role: str
    port_uuid: str
    port_name: str

    def as_object(self) -> dict[str, str]:
        """config-oxclinks 要求的 9 字段；真实值优先，缺省才回落 OXC。"""
        return {
            "devUuid": self.dev_uuid,
            "devIpv4": self.dev_ipv4,
            "devIpv6": self.dev_ipv6,
            "devLogicId": self.dev_logic_id,
            "devName": self.dev_name,
            "devType": self.dev_type or "OXC",
            "devRole": self.dev_role or "OXC",
            "portUuid": self.port_uuid,
            "portName": self.port_name,
        }


Transport = Callable[[str, str, Any], Any]


class NceTClient:
    """最小 RESTCONF 客户端；transport 可注入（测试用），默认强制绕过系统代理。"""

    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        timeout: float = 40.0,
        transport: Transport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        self._auth = f"Basic {token}"

        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # 自签证书，对齐 curl -k
        # ProxyHandler({}) 是关键：内网常带强制代理，默认 opener 会走系统代理。
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
        )

    def post(self, path: str, body: Any) -> Any:
        return self._request("POST", path, body)

    def _request(self, method: str, path: str, body: Any) -> Any:
        if self._transport is not None:
            return self._transport(method, path, body)

        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": self._auth,
            },
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise NceTError(f"NCE-T HTTP {exc.code} {path} {detail}") from exc
        except Exception as exc:  # noqa: BLE001 - 统一转成 NceTError
            raise NceTError(f"NCE-T 连接失败 {path}: {exc}") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise NceTError(f"NCE-T 响应不是合法 JSON：{path}") from exc


class Inventory:
    """设备发现、端口解析与交叉快照（全部基于两个 POST 查询接口）。"""

    def __init__(self, client: NceTClient) -> None:
        self._client = client
        self._devices: dict[str, DeviceInfo] | None = None
        self._ports: list[PortInfo] | None = None
        self.warnings: list[str] = []

    # ------------------------------------------------------------------ 设备
    def devices(self) -> dict[str, DeviceInfo]:
        if self._devices is not None:
            return self._devices
        data = self._client.post(OXCLINKS_PATH, {})
        found: dict[str, DeviceInfo] = {}
        for device in data.get("objList") or []:
            if not isinstance(device, dict):
                continue
            for link in device.get("oxcLinks") or []:
                if not isinstance(link, dict):
                    continue
                for side in ("aOxcPort", "zOxcPort"):
                    port = link.get(side)
                    if not isinstance(port, dict):
                        continue
                    ip = str(port.get("devIpv4", "")).strip()
                    uuid = str(port.get("devUuid", "")).strip()
                    if ip and uuid and ip not in found:
                        found[ip] = DeviceInfo(
                            dev_uuid=uuid,
                            dev_name=str(port.get("devName", "")),
                            dev_type=str(port.get("devType", "")),
                            dev_logic_id=str(port.get("devLogicId", "")),
                        )
        self._devices = found
        return found

    def device(self, ocs_ip: str) -> DeviceInfo | None:
        info = self.devices().get(ocs_ip)
        if info is not None:
            return info
        # 交叉为空的环境（裸设备）只能从端口清单补设备标识。
        for port in self.ports():
            if port.dev_ipv4 == ocs_ip:
                info = DeviceInfo(
                    dev_uuid=port.dev_uuid,
                    dev_name=port.dev_name,
                    dev_type=port.dev_type,
                    dev_logic_id=port.dev_logic_id,
                )
                assert self._devices is not None
                self._devices[ocs_ip] = info
                return info
        return None

    # ------------------------------------------------------------------ 端口
    def ports(self) -> list[PortInfo]:
        if self._ports is None:
            parsed = list(self._iter_ports())
            if not parsed:
                raise NceTError(
                    "query-portlinks 解析出 0 个端口（检查 portLinks/portInfoList 结构与翻页）"
                )
            self._ports = parsed
        return self._ports

    def port(self, ocs_ip: str, port_name: str) -> PortInfo | None:
        target = port_name.strip()
        for port in self.ports():
            if port.dev_ipv4 == ocs_ip and port.port_name.strip() == target:
                return port
        return None

    def _iter_ports(self) -> Iterator[PortInfo]:
        marker = ""
        seen: set[str] = set()
        while True:
            body = {
                "limit": PAGE_LIMIT,
                "marker": marker,
                "huawei-nce-dcoxc:input": {"devUuid": None},
            }
            data = self._client.post(PORTLINKS_PATH, body)
            for device in data.get("objList") or []:
                if not isinstance(device, dict):
                    continue
                dev_uuid = str(device.get("devUuid", "")).strip()
                top_ipv4 = str(device.get("devIpv4", "")).strip()
                top_name = str(device.get("devName", ""))
                top_type = str(device.get("devType", ""))

                # 形态一：文档形态 portInfoList（保留兼容，但不依赖其带 IP）
                for port in device.get("portInfoList") or []:
                    if not isinstance(port, dict):
                        continue
                    yield PortInfo(
                        dev_uuid=dev_uuid,
                        dev_ipv4=top_ipv4,
                        dev_ipv6="",
                        dev_logic_id="",
                        dev_name=top_name,
                        dev_type=top_type,
                        dev_role="",
                        port_uuid=str(port.get("portUuid", "")),
                        port_name=str(port.get("portName", "")),
                    )

                # 形态二/三：实测形态 portLinks[] 或单条 oxcPort
                records = (
                    device.get("portLinks")
                    if isinstance(device.get("portLinks"), list)
                    else [device]
                )
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    port = record.get("oxcPort")
                    if not isinstance(port, dict):
                        continue
                    if str(port.get("devUuid", "")).strip() != dev_uuid:
                        continue
                    yield PortInfo(
                        dev_uuid=dev_uuid,
                        dev_ipv4=str(port.get("devIpv4", "")).strip() or top_ipv4,
                        dev_ipv6=str(port.get("devIpv6", "")),
                        dev_logic_id=str(port.get("devLogicId", "")),
                        dev_name=str(port.get("devName", "")) or top_name,
                        dev_type=str(port.get("devType", "")) or top_type,
                        dev_role=str(port.get("devRole", "")),
                        port_uuid=str(port.get("portUuid", "")),
                        port_name=str(port.get("portName", "")),
                    )

            if not data.get("isTruncated"):
                break
            nxt = str(data.get("marker") or "")
            if not nxt or nxt in seen:
                self.warnings.append(
                    "query-portlinks 分页异常：isTruncated=true 但 marker 为空或重复，已停止翻页"
                )
                break
            seen.add(nxt)
            marker = nxt

    # ------------------------------------------------------------------ 交叉
    def crosses(self, ocs_ip: str) -> dict[frozenset[str], str]:
        """无向端口对 -> linkState；每次调用都实时查询，供下发后回查。"""
        device = self.device(ocs_ip)
        if device is None:
            raise NceTError(f"交叉与端口清单中都没有 OXC：{ocs_ip}")
        data = self._client.post(OXCLINKS_PATH, {})
        for item in data.get("objList") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("devUuid", "")) != device.dev_uuid:
                continue
            snapshot: dict[frozenset[str], str] = {}
            for link in item.get("oxcLinks") or []:
                if not isinstance(link, dict):
                    continue
                a = str((link.get("aOxcPort") or {}).get("portName", "")).strip()
                z = str((link.get("zOxcPort") or {}).get("portName", "")).strip()
                if a and z:
                    snapshot[frozenset((a, z))] = str(link.get("linkState") or "")
            return snapshot
        return {}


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
            message = str(item.get("errorMessage", "") or "")
            desc = str(info.get("errorDesc", "") or "") or message
            results.append((str(info.get("errorCode", "")), desc))
        elif isinstance(item, dict):
            message = str(item.get("errorMessage", "") or "")
            desc = str(item.get("errorDesc", "") or "") or message
            results.append((str(item.get("errorCode", "")), desc))
        else:
            results.append(("", ""))
    return results


class NceTGateway:
    """真实下发：按 OCS 分组批量 CREATE/DELETE，并强制回查判定生效。"""

    mode = "ncet"

    def __init__(self, client: NceTClient, inventory: Inventory) -> None:
        self._client = client
        self._inventory = inventory

    def snapshot(self, ocs_ip: str) -> set[CrossKey]:
        """当前设备实况（下发前后回查用）。"""
        return {
            CrossKey.of(ocs_ip, *pair) for pair in self._inventory.crosses(ocs_ip)
        }

    def apply(self, action: str, ops: list[ExecOp]) -> list[OpResult]:
        results = [OpResult(ok=False, error="未执行") for _ in ops]
        groups: dict[str, list[int]] = {}
        for index, op in enumerate(ops):
            groups.setdefault(op.key.ocs_ip, []).append(index)

        for ocs_ip, indexes in groups.items():
            try:
                self._apply_group(action, ops, ocs_ip, indexes, results)
            except Exception as exc:  # noqa: BLE001 - 单组失败不能拖垮其它 OCS
                for index in indexes:
                    if results[index].error == "未执行":
                        results[index] = OpResult(
                            ok=False, error=f"NCE-T 调用失败：{exc}"
                        )
        return results

    def _apply_group(
        self,
        action: str,
        ops: list[ExecOp],
        ocs_ip: str,
        indexes: list[int],
        results: list[OpResult],
    ) -> None:
        device = self._inventory.device(ocs_ip)
        if device is None:
            for index in indexes:
                if results[index].error == "未执行":
                    results[index] = OpResult(
                        ok=False,
                        error=f"交叉与端口清单中都没有 OXC {ocs_ip}，无法解析 devUuid",
                    )
            return

        pending: list[int] = []
        links: list[dict] = []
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
                    ok=False, error=f"端口清单中找不到：{','.join(missing)}"
                )
                continue
            assert port_a is not None and port_b is not None
            links.append(
                {
                    "aOxcPort": port_a.as_object(),
                    "zOxcPort": port_b.as_object(),
                    "direction": "DUAL_FIBER_BIDIRECTIONAL",
                }
            )
            pending.append(index)

        if not pending:
            return

        # 回查基线：没有它就无法把「HTTP 200」与「真的生效」区分开。
        before = set(self.snapshot(ocs_ip))
        body = {
            "huawei-nce-dcoxc:oxclink": [
                {"devUuid": device.dev_uuid, "oxcLinks": links}
            ],
            "action": "ADD" if action.upper() == "CREATE" else "DELETE",
        }
        response = self._client.post(CONFIG_PATH, body)
        errors = _extract_errors(response)
        after = set(self.snapshot(ocs_ip))

        # 响应语义（实测）：整批只返回 1 条聚合结果——errorCode=0 整批成功，
        # 非 0 整批失败；只有当返回条数与下发条数相等时才按位置逐条映射。
        per_op: list[tuple[str, str]] = [("", "") for _ in pending]
        if len(errors) == 1:
            code, desc = errors[0]
            if code and code != "0":
                detail = format_error(code, desc)
                for index in pending:
                    results[index] = OpResult(
                        ok=False, error=detail, error_code=code
                    )
                return
            # code == "0" 聚合成功：下面仍用快照逐对确认是否真生效
        elif errors:
            bad = [(code, desc) for code, desc in errors if code and code != "0"]
            if bad and len(errors) != len(pending):
                detail = format_error(bad[0][0], bad[0][1])
                for index in pending:
                    results[index] = OpResult(
                        ok=False, error=detail, error_code=bad[0][0]
                    )
                return
            if len(errors) == len(pending):
                per_op = list(errors)

        planned = {
            CrossKey.of(ocs_ip, ops[index].key.port_a, ops[index].key.port_b)
            for index in pending
        }
        changed = {key for key in before | after if (key in before) != (key in after)}
        unexpected = changed - planned
        if unexpected:
            sample = ", ".join(
                f"{key.port_a}<->{key.port_b}" for key in sorted(unexpected, key=str)[:3]
            )
            for index in pending:
                results[index] = OpResult(
                    ok=False,
                    error=f"越界变更（非本批端口对）：{sample}，已停止并保持设备现状",
                    verified=True,
                )
            return

        for position, index in enumerate(pending):
            op = ops[index]
            key = CrossKey.of(ocs_ip, op.key.port_a, op.key.port_b)
            code, desc = per_op[position]
            if code and code != "0":
                results[index] = OpResult(
                    ok=False, error=format_error(code, desc), error_code=code
                )
                continue
            present = key in after
            ok = present if action == "CREATE" else not present
            if ok:
                results[index] = OpResult(
                    ok=True,
                    verified=True,
                    preexisting=action == "CREATE" and key in before,
                )
            else:
                results[index] = OpResult(
                    ok=False,
                    verified=True,
                    error=(
                        "下发后回查未生效（HTTP 200 / errors:null 不代表成功；"
                        f"设备上该端口对仍{'不存在' if action == 'CREATE' else '存在'}）"
                    ),
                )
