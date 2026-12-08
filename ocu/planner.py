"""保护关系 → 期望交叉集合。

规则（已确认口径）：
- 一个保护超节点任一时刻服务 0 或 1 个工作超节点；
- 同平面内，8 条下行端口与 8 条上联端口的任意双射等价，因此取自然序配对；
- 配对只在同一平面内进行。
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import CrossKey, Relation, Topology, natural_key


@dataclass(frozen=True, slots=True)
class DesiredCross:
    key: CrossKey
    plane: str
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
    # None 表示本批「跳过该保护超节点」，保留其旧交叉，不做任何增删
    pods: dict[str, DesiredPod | None]
    issues: list[str]


def build_plan(topology: Topology, relations: list[Relation]) -> Plan:
    issues = list(topology.issues)
    targets: dict[str, set[str]] = {}

    for relation in relations:
        pod_id = topology.server_to_pod.get(relation.server_ip)
        if pod_id is None:
            issues.append(f"备份节点 {relation.server_ip} 不在任何保护超节点，忽略该关系")
            continue
        if relation.work_pod_id not in topology.work_pods:
            issues.append(
                f"关系 {relation.server_ip}→{relation.work_pod_id} "
                "指向未下发的工作超节点，忽略"
            )
            continue
        targets.setdefault(pod_id, set()).add(relation.work_pod_id)

    pods: dict[str, DesiredPod | None] = {}
    for pod_id in sorted(topology.backup_pods):
        pod = topology.backup_pods[pod_id]
        wanted = targets.get(pod_id, set())

        if len(wanted) > 1:
            issues.append(
                f"保护超节点 {pod_id} 同时绑定 {sorted(wanted)}，违反 0/1，本批跳过"
            )
            pods[pod_id] = None
            continue

        work_pod_id = next(iter(wanted), None)
        if work_pod_id is None:
            pods[pod_id] = DesiredPod(work_pod_id=None, crosses={})
            continue

        if pod.ocs is None:
            issues.append(f"保护超节点 {pod_id} 没有可用的 OCS，本批跳过")
            pods[pod_id] = None
            continue
        if not pod.downlinks:
            issues.append(f"保护超节点 {pod_id} 没有任何下联端口，本批跳过")
            pods[pod_id] = None
            continue

        crosses: dict[CrossKey, DesiredCross] = {}
        for plane in sorted(pod.downlinks, key=natural_key):
            downs = pod.downlinks[plane]
            ups = pod.uplinks.get((work_pod_id, plane), [])
            if not ups:
                issues.append(
                    f"{pod_id}/{plane}：没有通往 {work_pod_id} 的上联端口，跳过该平面"
                )
                continue
            if len(downs) != len(ups):
                issues.append(
                    f"{pod_id}/{plane}：下联 {len(downs)} 条、上联 {len(ups)} 条不等，"
                    "按较小值配对"
                )
            count = min(len(downs), len(ups))
            for index in range(count):
                key = CrossKey.of(pod.ocs.mgmt_ip, downs[index], ups[index])
                if key.port_a == key.port_b:
                    issues.append(f"{pod_id}/{plane}：端口 {downs[index]} 与自己成对，跳过")
                    continue
                crosses[key] = DesiredCross(
                    key=key,
                    plane=plane,
                    index=index + 1,
                    count=count,
                    down_port=downs[index],
                    up_port=ups[index],
                    work_pod_id=work_pod_id,
                )

        if not crosses:
            issues.append(
                f"{pod_id}：目标 {work_pod_id} 下算不出任何交叉，本批跳过（保留旧交叉）"
            )
            pods[pod_id] = None
            continue

        pods[pod_id] = DesiredPod(work_pod_id=work_pod_id, crosses=crosses)

    return Plan(pods=pods, issues=issues)
