"""北向报文的解析与拓扑索引。

只依赖标准库。所有「不合法报文」抛 PayloadError（HTTP 400），
而「语义上不完整/冲突」的情况记录到 Topology.issues，由上层告警后决定是否动作。

拓扑口径（多 OXC 并行）：
- 保护超节点可有多台 OXC（deviceType=OCS），每台 OXC 独立承载交叉；
- 保护侧下联链路由设备类型识别，不依赖 linkType：
  * AI_SERVER(NPU server) 端口严格形状 ``NPU<n>-<p>``/``NPU<n>_<p>`` ↔ OCS：
    平面号从分隔符后的纯数字解析（AI_SERVER 端口没有 planeId）；
  * 旧格式 ELECTRIC_SWITCH(带 planeId) ↔ OCS：平面号取电交换机的 planeId；
- 工作超节点 L2_SWITCH 必须带 planeId，用它做平面编号；
- 平面号统一规范化为「末尾数字」以便 NPU 端口后缀与 L2 planeId 对齐
  （如 p1 与 1 视为同一平面），日志里展示 L2 的原始 planeId。
- ``intraDeviceLinks`` 解析为各 OXC 的既有交叉（工作超节点自身占用），
  与保护端口无关的交叉占用端口不参与保护配对；
- AI_SERVER IP 跨保护超节点重复（或节点内设备 IP 重复）记入 ``conflict_pods``，
  由 planner 冻结相关保护端口。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

DEVICE_TYPES = {"AI_SERVER", "ELECTRIC_SWITCH", "OCS", "L2_SWITCH"}
NPU_PORT_RE = re.compile(r"^NPU(\d+)[-_](\d+)$")


class PayloadError(ValueError):
    """报文体不合法。"""


def natural_key(value: str) -> tuple:
    """自然序：1-2 排在 1-10 前面。"""
    parts = re.split(r"(\d+)", value or "")
    out: list[tuple[int, Any]] = []
    for part in parts:
        if not part:
            continue
        out.append((1, int(part)) if part.isdigit() else (0, part.lower()))
    return tuple(out)


def normalize_plane(value: Any) -> str:
    """planeId 统一成小写去空白（展示用，如 p1）。"""
    if value is None:
        return ""
    return str(value).strip().lower()


def plane_key(value: Any) -> str:
    """平面匹配键：取末尾数字并去掉前导零；非数字标签退回去空白小写。"""
    text = normalize_plane(value)
    if not text:
        return ""
    match = re.search(r"(\d+)$", text)
    if match:
        return str(int(match.group(1)))
    return text


def npu_port_plane(port_name: str) -> str | None:
    """从 NPU server 端口名（如 NPU12-3 / NPU12_3）解析平面号。

    仅接受严格形状 ``NPU<数字><-或_><纯数字>``；后缀为平面号（端口号）。
    ``eth0``、``NPU0-ethernet7``、``NPU0-p1`` 之类一律判为非法（返回 None）。
    """
    text = (port_name or "").strip()
    match = NPU_PORT_RE.match(text)
    if match is None:
        return None
    token = plane_key(match.group(2))
    return token or None


def _get(raw: Any, key: str, path: str) -> Any:
    if not isinstance(raw, Mapping):
        raise PayloadError(f"{path} 必须是 JSON 对象")
    if key not in raw or raw[key] is None:
        raise PayloadError(f"{path}.{key} 缺失")
    return raw[key]


def _get_str(raw: Any, key: str, path: str) -> str:
    value = _get(raw, key, path)
    if not isinstance(value, str):
        raise PayloadError(f"{path}.{key} 必须是字符串")
    value = value.strip()
    if not value:
        raise PayloadError(f"{path}.{key} 不能为空")
    return value


def _get_list(raw: Any, key: str, path: str, required: bool = True) -> list:
    if not isinstance(raw, Mapping):
        raise PayloadError(f"{path} 必须是 JSON 对象")
    if key not in raw or raw[key] is None:
        if required:
            raise PayloadError(f"{path}.{key} 缺失")
        return []
    value = raw[key]
    if not isinstance(value, list):
        raise PayloadError(f"{path}.{key} 必须是数组")
    return value


@dataclass(frozen=True, slots=True)
class Device:
    mgmt_ip: str
    device_type: str
    plane_id: str | None


@dataclass(frozen=True, slots=True)
class CrossKey:
    """OCS 内的一条交叉：无向边。"""

    ocs_ip: str
    port_a: str
    port_b: str

    @staticmethod
    def of(ocs_ip: str, port_1: str, port_2: str) -> "CrossKey":
        a, b = sorted((port_1.strip(), port_2.strip()), key=natural_key)
        return CrossKey(ocs_ip, a, b)


@dataclass
class OcsLinks:
    """单台 OXC 的链路索引（全局平面键见 plane_key）。"""

    ip: str
    # 平面匹配键 -> 该 OXC 上连接保护侧的端口（下联 / 保护相关端口）
    downlinks: dict[str, list[str]] = field(default_factory=dict)
    # (work_pod_id, 工作平面匹配键) -> 该 OXC 上连接工作交换机的端口（上行）
    uplinks: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    # 拓扑 intraDeviceLinks 给出的既有交叉（工作超节点自身使用 OXC 的连接等）
    existing_crosses: set[CrossKey] = field(default_factory=set)

    def downlink_ports(self) -> set[str]:
        return {port for ports in self.downlinks.values() for port in ports}


@dataclass
class BackupPod:
    pod_id: str
    devices: list[Device]
    ocs: dict[str, OcsLinks] = field(default_factory=dict)


@dataclass
class WorkPod:
    pod_id: str
    devices: list[Device]
    # 平面匹配键 -> 展示用 planeId（如 "p1"）
    planes: dict[str, str] = field(default_factory=dict)


@dataclass
class Topology:
    backup_pods: dict[str, BackupPod]
    work_pods: dict[str, WorkPod]
    server_to_pod: dict[str, str]
    # 工作交换机 IP -> (work_pod_id, 平面匹配键)
    work_switch: dict[str, tuple[str, str]]
    issues: list[str] = field(default_factory=list)
    # 因数据冲突无法判定归属的保护超节点（例如 AI_SERVER IP 重复、设备 IP 重复）
    conflict_pods: set[str] = field(default_factory=set)

    def protection_ports(self) -> dict[str, set[str]]:
        """所有保护超节点相关 OXC 端口并集：ocs_ip -> 端口集合（只含有链路的 OXC）。"""
        ports: dict[str, set[str]] = {}
        for pod in self.backup_pods.values():
            for ocs_ip, links in pod.ocs.items():
                downports = links.downlink_ports()
                if downports:
                    ports.setdefault(ocs_ip, set()).update(downports)
        return ports

    def occupied_ports(self) -> dict[str, set[str]]:
        """与保护端口无关的既有交叉所占用的 OXC 端口（来自 intraDeviceLinks）。

        这些交叉属于其它业务（如工作超节点自身使用 OXC），保护侧配对必须避开它们
        占用的上联端口，既不删除这些交叉，也不在其端口上重复建交叉。
        """
        protection = self.protection_ports()
        occupied: dict[str, set[str]] = {}
        for pod in self.backup_pods.values():
            for ocs_ip, links in pod.ocs.items():
                pset = protection.get(ocs_ip, set())
                for cross in links.existing_crosses:
                    if cross.port_a in pset or cross.port_b in pset:
                        # 保护端口上的既有交叉由保护差集管理，不算“无关占用”
                        continue
                    occupied.setdefault(ocs_ip, set()).update(
                        (cross.port_a, cross.port_b)
                    )
        return occupied

    @staticmethod
    def parse(payload: Any) -> "Topology":
        _get_list(payload, "backupSuperPods", "$")
        work_raw = _get_list(payload, "workSuperPods", "$")
        backup_raw = payload["backupSuperPods"]

        issues: list[str] = []
        work_pods: dict[str, WorkPod] = {}
        work_switch: dict[str, tuple[str, str]] = {}

        for index, raw in enumerate(work_raw):
            path = f"workSuperPods[{index}]"
            pod_id = _get_str(raw, "physicalSuperPodId", path)
            if pod_id in work_pods:
                raise PayloadError(f"{path}.physicalSuperPodId 重复：{pod_id}")
            devices = [
                _parse_device(item, f"{path}.devices[{i}]")
                for i, item in enumerate(_get_list(raw, "devices", path))
            ]
            pod = WorkPod(pod_id=pod_id, devices=devices)
            for device in devices:
                if device.device_type != "L2_SWITCH":
                    issues.append(
                        f"{path}: 工作超节点内出现非 L2_SWITCH 设备 {device.mgmt_ip}"
                    )
                    continue
                if not device.plane_id:
                    issues.append(f"{path}: 交换机 {device.mgmt_ip} 缺少 planeId")
                    continue
                token = plane_key(device.plane_id)
                if not token:
                    issues.append(f"{path}: 交换机 {device.mgmt_ip} 的 planeId 不合法")
                    continue
                if device.mgmt_ip in work_switch:
                    issues.append(f"工作超节点交换机 IP 重复：{device.mgmt_ip}")
                    continue
                if token in pod.planes:
                    issues.append(
                        f"{path}: 交换机 {device.mgmt_ip} 与 {pod.planes[token]} "
                        f"重复使用平面编号 {device.plane_id}"
                    )
                    continue
                pod.planes[token] = device.plane_id
                work_switch[device.mgmt_ip] = (pod_id, token)
            work_pods[pod_id] = pod

        backup_pods: dict[str, BackupPod] = {}
        server_to_pods: dict[str, list[str]] = {}
        conflict_pods: set[str] = set()

        for index, raw in enumerate(backup_raw):
            path = f"backupSuperPods[{index}]"
            pod_id = _get_str(raw, "superNodeId", path)
            if pod_id in backup_pods:
                raise PayloadError(f"{path}.superNodeId 重复：{pod_id}")
            devices = [
                _parse_device(item, f"{path}.devices[{i}]")
                for i, item in enumerate(_get_list(raw, "devices", path))
            ]
            by_ip: dict[str, Device] = {}
            for device in devices:
                if device.mgmt_ip in by_ip:
                    issues.append(f"{path}: 设备 IP 重复：{device.mgmt_ip}")
                    conflict_pods.add(pod_id)
                    continue
                by_ip[device.mgmt_ip] = device

            ocs: dict[str, OcsLinks] = {}
            for device in devices:
                if device.device_type == "OCS" and device.mgmt_ip not in ocs:
                    ocs[device.mgmt_ip] = OcsLinks(ip=device.mgmt_ip)
            if not ocs:
                issues.append(f"{path}: 保护超节点 {pod_id} 没有 OCS/OXC 设备")

            for link_index, link in enumerate(
                _get_list(raw, "intraDeviceLinks", path, required=False)
            ):
                lpath = f"{path}.intraDeviceLinks[{link_index}]"
                device_ip = _get_str(link, "deviceIp", lpath)
                src_port = _get_str(link, "srcPortName", lpath)
                dst_port = _get_str(link, "dstPortName", lpath)
                ocs_links = ocs.get(device_ip)
                if ocs_links is None:
                    issues.append(
                        f"{lpath}: deviceIp {device_ip} 不是本超节点 OCS，忽略"
                    )
                    continue
                if src_port == dst_port:
                    issues.append(
                        f"{lpath}: 端口 {src_port} 与自己成对，忽略这条既有交叉"
                    )
                    continue
                ocs_links.existing_crosses.add(
                    CrossKey.of(device_ip, src_port, dst_port)
                )

            for link_index, link in enumerate(
                _get_list(raw, "interDeviceLinks", path, required=False)
            ):
                lpath = f"{path}.interDeviceLinks[{link_index}]"
                src_ip = _get_str(link, "srcDeviceIp", lpath)
                dst_ip = _get_str(link, "dstDeviceIp", lpath)
                src = by_ip.get(src_ip)
                dst = by_ip.get(dst_ip)
                if src is None or dst is None:
                    issues.append(f"{lpath}: 链路端点不在本超节点设备列表中，忽略")
                    continue
                if src.device_type == "OCS" and dst.device_type == "OCS":
                    issues.append(f"{lpath}: OCS 与 OCS 之间的链路，忽略")
                    continue
                if src.device_type == "OCS":
                    ocs_dev, peer_dev = src, dst
                    ocs_port_field, peer_port_field = "srcPortName", "dstPortName"
                elif dst.device_type == "OCS":
                    ocs_dev, peer_dev = dst, src
                    ocs_port_field, peer_port_field = "dstPortName", "srcPortName"
                else:
                    # 保护侧设备间其它链路（如旧格式 AI_SERVER↔ELECTRIC_SWITCH）无需建模
                    continue

                if peer_dev.device_type == "AI_SERVER":
                    peer_port = _get_str(link, peer_port_field, lpath)
                    token = npu_port_plane(peer_port)
                    if token is None:
                        issues.append(
                            f"{lpath}: AI_SERVER 端口名 {peer_port} 无法解析平面号，忽略"
                        )
                        continue
                elif peer_dev.device_type == "ELECTRIC_SWITCH":
                    if not peer_dev.plane_id:
                        issues.append(
                            f"{lpath}: 电交换机 {peer_dev.mgmt_ip} 缺少 planeId，忽略"
                        )
                        continue
                    token = plane_key(peer_dev.plane_id)
                    if not token:
                        issues.append(
                            f"{lpath}: 电交换机 {peer_dev.mgmt_ip} 的 planeId 不合法，忽略"
                        )
                        continue
                else:
                    issues.append(
                        f"{lpath}: 与 OCS {ocs_dev.mgmt_ip} 相连的对端 "
                        f"{peer_dev.mgmt_ip} 类型 {peer_dev.device_type} 不在预期内，忽略"
                    )
                    continue

                ocs_port = _get_str(link, ocs_port_field, lpath)
                ocs_links = ocs.get(ocs_dev.mgmt_ip)
                if ocs_links is None:  # 重复 IP 导致 OCS 未建索引时
                    continue
                ocs_links.downlinks.setdefault(token, []).append(ocs_port)

            for link_index, link in enumerate(
                _get_list(raw, "crossSuperPodLinks", path, required=False)
            ):
                lpath = f"{path}.crossSuperPodLinks[{link_index}]"
                ocs_ip = _get_str(link, "backupOcsIp", lpath)
                ocs_links = ocs.get(ocs_ip)
                if ocs_links is None:
                    issues.append(
                        f"{lpath}: backupOcsIp {ocs_ip} 不是本超节点 OCS，忽略"
                    )
                    continue
                work_switch_ip = _get_str(link, "workSwitchIp", lpath)
                port = _get_str(link, "backupOcsPortName", lpath)
                info = work_switch.get(work_switch_ip)
                if info is None:
                    issues.append(
                        f"{lpath}: 工作交换机 {work_switch_ip} "
                        "不在 workSuperPods（或缺少 planeId），忽略"
                    )
                    continue
                work_pod_id, plane = info
                ocs_links.uplinks.setdefault((work_pod_id, plane), []).append(port)

            for links in ocs.values():
                links.downlinks = {
                    token: sorted(set(ports), key=natural_key)
                    for token, ports in links.downlinks.items()
                }
                links.uplinks = {
                    key: sorted(set(ports), key=natural_key)
                    for key, ports in links.uplinks.items()
                }
            backup_pods[pod_id] = BackupPod(pod_id=pod_id, devices=devices, ocs=ocs)

            for device in devices:
                if device.device_type != "AI_SERVER":
                    continue
                owners = server_to_pods.setdefault(device.mgmt_ip, [])
                if pod_id not in owners:
                    owners.append(pod_id)

        server_to_pod: dict[str, str] = {}
        for server_ip in sorted(server_to_pods):
            owners = sorted(server_to_pods[server_ip])
            if len(owners) > 1:
                issues.append(
                    f"备份节点 {server_ip} 同时属于 {' 与 '.join(owners)}，"
                    "归属冲突，相关保护超节点冻结"
                )
                conflict_pods.update(owners)
            else:
                server_to_pod[server_ip] = owners[0]

        return Topology(
            backup_pods=backup_pods,
            work_pods=work_pods,
            server_to_pod=server_to_pod,
            work_switch=work_switch,
            issues=issues,
            conflict_pods=conflict_pods,
        )


def _parse_device(raw: Any, path: str) -> Device:
    mgmt_ip = _get_str(raw, "mgmtIp", path)
    device_type = _get_str(raw, "deviceType", path)
    if device_type not in DEVICE_TYPES:
        raise PayloadError(f"{path}.deviceType 未知：{device_type}")
    plane_id = normalize_plane(raw.get("planeId")) if isinstance(raw, Mapping) else ""
    return Device(mgmt_ip, device_type, plane_id or None)


@dataclass(frozen=True, slots=True)
class Relation:
    server_ip: str
    work_pod_id: str


def parse_relations(payload: Any) -> list[Relation]:
    raw_items = _get_list(payload, "backupRelations", "$")
    relations: list[Relation] = []
    for index, raw in enumerate(raw_items):
        path = f"backupRelations[{index}]"
        relations.append(
            Relation(
                server_ip=_get_str(raw, "backupServerIP", path),
                work_pod_id=_get_str(raw, "physicalSuperPodId", path),
            )
        )
    return relations
