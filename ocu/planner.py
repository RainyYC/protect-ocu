"""保护关系 → 期望交叉集合（多 OXC 并行 + 平面严格匹配）。

规则（最终口径）：
- 一个保护超节点任一时刻服务 0 或 1 个工作超节点；
- 保护超节点内每台 OXC 都要建立交叉；同一平面（NPU 端口 ``-/_`` 后编号 ↔
  工作 L 设备的 ``planeId``，按规范化平面号一一对应）下，保护侧下联端口与
  通往该平面工作交换机的**空闲**上行端口一一配对（排除 intraDeviceLinks
  既有业务交叉占用的端口）；同平面内任意双射等价，取自然序；
- 不同平面、不同 OXC 之间绝不交叉配对；
- 平面集合不同时：只有两侧都是连续数字编号且数量相同（如 0..6 ↔ 1..7）才允许
  按自然序一一对应；其它情况不猜映射，未匹配平面的保护端口冻结；
- 数据冲突/缺失（AI_SERVER 归属冲突、无效目标关系、某平面缺链路/无空闲上联/
  条数不等、算不出交叉）时冻结受影响保护端口（跳过整节点则冻结全部），避免误删既有交叉；
  被冻结/跳过的计划记录到 ``Plan.blocked``，服务层据此按失败上报。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import CrossKey, Relation, Topology, natural_key


@dataclass(frozen=True, slots=True)
class DesiredCross:
    key: CrossKey
    plane: str  # 展示用平面名（工作交换机的 planeId，如 p1）
    index: int
    count: int
    down_port: str
    up_port: str
    work_pod_id: str


@dataclass
class DesiredPod:
    work_pod_id: str | None
    crosses: dict[CrossKey, DesiredCross]


@dataclass
class Plan:
    # None 表示本批「跳过该保护超节点」，冻结其保护端口，不做任何增删
    pods: dict[str, DesiredPod | None]
    issues: list[str]
    # 所有保护超节点相关的 OXC 端口并集：ocs_ip -> 端口集合（删除范围依据）
    protection_ports: dict[str, set[str]] = field(default_factory=dict)
    # 被冻结的保护端口：即使落在保护范围内也不参与删除，避免误删
    frozen_ports: dict[str, set[str]] = field(default_factory=dict)
    # 计划被阻断（数据冲突/不完整/无法映射）的原因；非空时接口按失败上报
    blocked: list[str] = field(default_factory=list)


def _freeze_ports(
    frozen: dict[str, set[str]], ocs_ip: str, ports: list[str] | set[str]
) -> None:
    if ports:
        frozen.setdefault(ocs_ip, set()).update(ports)


def _freeze_plane(frozen: dict[str, set[str]], pod, plane_key: str) -> None:
    for ocs_ip, links in pod.ocs.items():
        _freeze_ports(frozen, ocs_ip, links.downlinks.get(plane_key, []))


def _freeze_pod(frozen: dict[str, set[str]], pod) -> None:
    for ocs_ip, links in pod.ocs.items():
        _freeze_ports(frozen, ocs_ip, links.downlink_ports())


def _is_contiguous_numbers(keys: list[str]) -> bool:
    if not keys or not all(key.isdigit() for key in keys):
        return False
    nums = sorted(int(key) for key in keys)
    return all(b == a + 1 for a, b in zip(nums, nums[1:]))


def _plane_mapping(
    pod_plane_keys: set[str],
    work_plane_keys: set[str],
    issues: list[str],
    pod_id: str,
    work_pod_id: str,
) -> tuple[dict[str, str], list[str]]:
    """返回 (保护侧平面键 -> 工作侧平面键, 未匹配的保护侧平面键)。

    只有同集合直接对应，或两侧都是连续数字编号且数量相同（按自然序一一对应，
    兼容 0/1 起始等起点差异）才自动映射；其它集合只映射同号平面，其余冻结。
    """
    pod_keys = sorted(pod_plane_keys, key=natural_key)
    work_keys = sorted(work_plane_keys, key=natural_key)
    if set(pod_keys) == set(work_keys):
        return {key: key for key in pod_keys}, []
    if (
        len(pod_keys) == len(work_keys)
        and _is_contiguous_numbers(pod_keys)
        and _is_contiguous_numbers(work_keys)
    ):
        issues.append(
            f"保护超节点 {pod_id} 的连续平面编号 {pod_keys} 与工作超节点 "
            f"{work_pod_id} 的 {work_keys} 起点不同，按自然序一一对应"
        )
        return dict(zip(pod_keys, work_keys)), []
    work_set = set(work_keys)
    mapping = {key: key for key in pod_keys if key in work_set}
    unmatched = [key for key in pod_keys if key not in mapping]
    if unmatched:
        issues.append(
            f"保护超节点 {pod_id} 的平面 {unmatched} 在工作超节点 {work_pod_id} "
            f"的平面 {work_keys} 中没有同号平面，不配对并冻结相关保护端口"
        )
    return mapping, unmatched


def build_plan(topology: Topology, relations: list[Relation]) -> Plan:
    issues = list(topology.issues)
    protection_ports = topology.protection_ports()
    occupied_ports = topology.occupied_ports()
    frozen_ports: dict[str, set[str]] = {}
    blocked: list[str] = []

    tainted: dict[str, str] = {}
    for pod_id in sorted(topology.conflict_pods):
        message = (
            f"保护超节点 {pod_id} 存在数据冲突（服务器/设备归属不唯一或重复），"
            "本批跳过并冻结其保护端口"
        )
        if message not in issues:
            issues.append(message)
        tainted[pod_id] = message

    targets: dict[str, set[str]] = {}
    for relation in relations:
        pod_id = topology.server_to_pod.get(relation.server_ip)
        if pod_id is None:
            issues.append(f"备份节点 {relation.server_ip} 不在任何保护超节点，忽略该关系")
            continue
        if relation.work_pod_id not in topology.work_pods:
            message = (
                f"关系 {relation.server_ip}→{relation.work_pod_id} "
                f"指向未下发的工作超节点，保护超节点 {pod_id} 本批跳过并冻结其保护端口"
            )
            issues.append(message)
            tainted.setdefault(pod_id, message)
            continue
        targets.setdefault(pod_id, set()).add(relation.work_pod_id)

    pods: dict[str, DesiredPod | None] = {}
    for pod_id in sorted(topology.backup_pods):
        pod = topology.backup_pods[pod_id]
        wanted = targets.get(pod_id, set())

        if pod_id in tainted:
            blocked.append(tainted[pod_id])
            pods[pod_id] = None
            _freeze_pod(frozen_ports, pod)
            continue

        if len(wanted) > 1:
            message = f"保护超节点 {pod_id} 同时绑定 {sorted(wanted)}，违反 0/1，本批跳过并冻结"
            issues.append(message)
            blocked.append(message)
            pods[pod_id] = None
            _freeze_pod(frozen_ports, pod)
            continue

        work_pod_id = next(iter(wanted), None)
        if work_pod_id is None:
            # 无保护关系：期望为空，但本保护节点的保护相关端口仍参与全局删除范围
            pods[pod_id] = DesiredPod(work_pod_id=None, crosses={})
            continue

        work_pod = topology.work_pods[work_pod_id]
        pod_plane_keys = {
            token for links in pod.ocs.values() for token in links.downlinks
        }
        if not pod.ocs or not pod_plane_keys:
            message = f"保护超节点 {pod_id} 没有可用的保护侧端口，本批跳过并冻结"
            issues.append(message)
            blocked.append(message)
            pods[pod_id] = None
            _freeze_pod(frozen_ports, pod)
            continue

        mapping, unmatched = _plane_mapping(
            pod_plane_keys, set(work_pod.planes), issues, pod_id, work_pod_id
        )
        for token in unmatched:
            _freeze_plane(frozen_ports, pod, token)
        if unmatched:
            blocked.append(
                f"保护超节点 {pod_id} 的平面 {unmatched} 在工作超节点 {work_pod_id} "
                "中没有同号平面，相关保护端口已冻结"
            )
        if not mapping:
            message = (
                f"保护超节点 {pod_id} 与工作超节点 {work_pod_id} 没有可对应的平面，"
                "本批跳过并冻结"
            )
            issues.append(message)
            blocked.append(message)
            pods[pod_id] = None
            _freeze_pod(frozen_ports, pod)
            continue

        crosses: dict[CrossKey, DesiredCross] = {}
        for pod_plane in sorted(mapping, key=natural_key):
            work_plane = mapping[pod_plane]
            plane = work_pod.planes.get(work_plane, work_plane)
            for ocs_ip in sorted(pod.ocs, key=natural_key):
                ocs = pod.ocs[ocs_ip]
                downs = ocs.downlinks.get(pod_plane, [])
                all_ups = ocs.uplinks.get((work_pod_id, work_plane), [])
                busy = occupied_ports.get(ocs_ip, set())
                ups = [port for port in all_ups if port not in busy]
                if not downs and not all_ups:
                    continue
                if not all_ups:
                    message = (
                        f"{pod_id}/{ocs_ip}/平面 {plane}：没有通往 {work_pod_id} "
                        "的上联端口，冻结该平面保护端口"
                    )
                    issues.append(message)
                    blocked.append(message)
                    _freeze_ports(frozen_ports, ocs_ip, downs)
                    continue
                if not downs:
                    message = (
                        f"{pod_id}/{ocs_ip}/平面 {plane}：没有保护侧下联端口，"
                        "跳过该平面"
                    )
                    issues.append(message)
                    blocked.append(message)
                    continue
                if not ups:
                    message = (
                        f"{pod_id}/{ocs_ip}/平面 {plane}：上联 {len(all_ups)} 条均被"
                        "既有业务交叉占用，没有空闲上联，冻结该平面保护端口"
                    )
                    issues.append(message)
                    blocked.append(message)
                    _freeze_ports(frozen_ports, ocs_ip, downs)
                    continue
                if len(downs) != len(ups):
                    message = (
                        f"{pod_id}/{ocs_ip}/平面 {plane}：下联 {len(downs)} 条、"
                        f"空闲上联 {len(ups)} 条（总上联 {len(all_ups)} 条）不等，"
                        "冻结该平面保护端口，不配对"
                    )
                    issues.append(message)
                    blocked.append(message)
                    _freeze_ports(frozen_ports, ocs_ip, downs)
                    continue
                count = len(downs)
                for index in range(count):
                    down_port = downs[index]
                    up_port = ups[index]
                    if down_port == up_port:
                        message = (
                            f"{pod_id}/{ocs_ip}/平面 {plane}：端口 {down_port} "
                            "与自己成对，冻结该保护端口"
                        )
                        issues.append(message)
                        blocked.append(message)
                        _freeze_ports(frozen_ports, ocs_ip, [down_port])
                        continue
                    key = CrossKey.of(ocs_ip, down_port, up_port)
                    crosses[key] = DesiredCross(
                        key=key,
                        plane=plane,
                        index=index + 1,
                        count=count,
                        down_port=down_port,
                        up_port=up_port,
                        work_pod_id=work_pod_id,
                    )

        if not crosses:
            message = (
                f"{pod_id}：目标 {work_pod_id} 下算不出任何交叉，"
                "本批跳过并冻结保护端口"
            )
            issues.append(message)
            blocked.append(message)
            pods[pod_id] = None
            _freeze_pod(frozen_ports, pod)
            continue

        pods[pod_id] = DesiredPod(work_pod_id=work_pod_id, crosses=crosses)

    return Plan(
        pods=pods,
        issues=issues,
        protection_ports=protection_ports,
        frozen_ports=frozen_ports,
        blocked=blocked,
    )
