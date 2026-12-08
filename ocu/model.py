"""北向报文的解析与拓扑索引。

只依赖标准库。所有「不合法报文」抛 PayloadError（HTTP 400），
而「语义上不完整/冲突」的情况记录到 Topology.issues，由上层告警后决定是否动作。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

DEVICE_TYPES = {"AI_SERVER", "ELECTRIC_SWITCH", "OCS", "L2_SWITCH"}

DOWNLINK_TYPE = "ELECTRIC_SWITCH_TO_OCS_DOWNLINK"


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
    """planeId 统一成 p1 形式：去空白、小写。"""
    if value is None:
        return ""
    return str(value).strip().lower()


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
class BackupPod:
    pod_id: str
    devices: list[Device]
    ocs: Device | None
    # plane -> 该平面所有 OCS 下行端口（来自交换机上联）
    downlinks: dict[str, list[str]] = field(default_factory=dict)
    # (work_pod_id, plane) -> 该工作超节点同平面的 OCS 上行端口
    uplinks: dict[tuple[str, str], list[str]] = field(default_factory=dict)


@dataclass
class WorkPod:
    pod_id: str
    devices: list[Device]


@dataclass
class Topology:
    backup_pods: dict[str, BackupPod]
    work_pods: dict[str, WorkPod]
    server_to_pod: dict[str, str]
    # 工作超节点交换机 IP -> (work_pod_id, plane)
    work_switch: dict[str, tuple[str, str]]
    issues: list[str] = field(default_factory=list)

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
            work_pods[pod_id] = WorkPod(pod_id, devices)
            for device in devices:
                if device.device_type != "L2_SWITCH":
                    issues.append(f"{path}: 工作超节点内出现非 L2_SWITCH 设备 {device.mgmt_ip}")
                    continue
                if not device.plane_id:
                    issues.append(f"{path}: 交换机 {device.mgmt_ip} 缺少 planeId")
                    continue
                if device.mgmt_ip in work_switch:
                    issues.append(f"工作超节点交换机 IP 重复：{device.mgmt_ip}")
                    continue
                work_switch[device.mgmt_ip] = (pod_id, device.plane_id)

        backup_pods: dict[str, BackupPod] = {}
        server_to_pod: dict[str, str] = {}
        ocs_seen: dict[str, str] = {}

        for index, raw in enumerate(backup_raw):
            path = f"backupSuperPods[{index}]"
            pod_id = _get_str(raw, "superNodeId", path)
            if pod_id in backup_pods:
                raise PayloadError(f"{path}.superNodeId 重复：{pod_id}")
            devices = [
                _parse_device(item, f"{path}.devices[{i}]")
                for i, item in enumerate(_get_list(raw, "devices", path))
            ]
            by_ip = {device.mgmt_ip: device for device in devices}
            ocs_devices = [d for d in devices if d.device_type == "OCS"]
            ocs = ocs_devices[0] if len(ocs_devices) == 1 else None
            if len(ocs_devices) != 1:
                issues.append(f"{path}: 期望恰好 1 台 OCS，实际 {len(ocs_devices)} 台")
            if ocs is not None:
                if ocs.mgmt_ip in ocs_seen:
                    issues.append(
                        f"{path}: OCS {ocs.mgmt_ip} 同时出现在 {ocs_seen[ocs.mgmt_ip]} 与 {pod_id}"
                    )
                ocs_seen[ocs.mgmt_ip] = pod_id

            pod = BackupPod(pod_id=pod_id, devices=devices, ocs=ocs)

            for link_index, link in enumerate(
                _get_list(raw, "interDeviceLinks", path, required=False)
            ):
                lpath = f"{path}.interDeviceLinks[{link_index}]"
                link_type = link.get("linkType") if isinstance(link, Mapping) else None
                if link_type not in (None, DOWNLINK_TYPE):
                    continue
                src_ip = _get_str(link, "srcDeviceIp", lpath)
                dst_ip = _get_str(link, "dstDeviceIp", lpath)
                if ocs is None or dst_ip != ocs.mgmt_ip:
                    issues.append(f"{lpath}: 未指向本超节点 OCS，忽略")
                    continue
                src_device = by_ip.get(src_ip)
                if src_device is None or src_device.device_type != "ELECTRIC_SWITCH":
                    issues.append(f"{lpath}: 源 {src_ip} 不是本超节点的电交换机，忽略")
                    continue
                if not src_device.plane_id:
                    issues.append(f"{lpath}: 交换机 {src_ip} 缺少 planeId，忽略")
                    continue
                port = _get_str(link, "dstPortName", lpath)
                pod.downlinks.setdefault(src_device.plane_id, []).append(port)

            for link_index, link in enumerate(
                _get_list(raw, "crossSuperPodLinks", path, required=False)
            ):
                lpath = f"{path}.crossSuperPodLinks[{link_index}]"
                link_ocs = link.get("backupOcsIp") if isinstance(link, Mapping) else None
                if ocs is not None and link_ocs and str(link_ocs).strip() != ocs.mgmt_ip:
                    issues.append(f"{lpath}: backupOcsIp 不是本超节点 OCS，忽略")
                    continue
                work_switch_ip = _get_str(link, "workSwitchIp", lpath)
                port = _get_str(link, "backupOcsPortName", lpath)
                info = work_switch.get(work_switch_ip)
                if info is None:
                    issues.append(f"{lpath}: 工作交换机 {work_switch_ip} 不在 workSuperPods，忽略")
                    continue
                work_pod_id, plane = info
                pod.uplinks.setdefault((work_pod_id, plane), []).append(port)

            # 去重 + 自然序，保证配对确定性
            pod.downlinks = {
                plane: sorted(set(ports), key=natural_key)
                for plane, ports in pod.downlinks.items()
            }
            pod.uplinks = {
                key: sorted(set(ports), key=natural_key)
                for key, ports in pod.uplinks.items()
            }
            backup_pods[pod_id] = pod

            for device in devices:
                if device.device_type != "AI_SERVER":
                    continue
                if device.mgmt_ip in server_to_pod:
                    issues.append(
                        f"备份节点 {device.mgmt_ip} 同时属于 "
                        f"{server_to_pod[device.mgmt_ip]} 与 {pod_id}"
                    )
                    continue
                server_to_pod[device.mgmt_ip] = pod_id

        return Topology(
            backup_pods=backup_pods,
            work_pods=work_pods,
            server_to_pod=server_to_pod,
            work_switch=work_switch,
            issues=issues,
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
