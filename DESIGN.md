# OCU 保护交叉收敛 —— 设计方案（多 OXC 并行）

> 状态：**2026-12-17 多 OXC 口径定稿**，配套可运行实现见本目录。
> 「保护超节点」＝北向接口 `backupSuperPods`（备份超节点）；「OCS」＝文档中部分位置的 OXC。

---

## 0. 一句话

> 对每个保护超节点保护的工作超节点：在**该保护超节点的所有 OXC** 上，按**平面严格匹配**
> 建立交叉；删除范围是**所有保护超节点有连纤端口上的现有交叉且不在全局期望中**的交叉，
> 与保护节点无关端口的交叉永不触碰；**只使用空闲上联**（工作超节点自身占用的既有交叉
> 保留不动，见 `intraDeviceLinks`）；**无账本、无持久化**；先删后建；
> 任何快照读取/增删失败、或数据冲突/缺失导致计划被阻断，由北向接口按失败返回。

---

## 1. 输入与输出

### 1.1 输入（仅两个北向接口）

| 接口 | 内容 | 到达约定 |
|---|---|---|
| 接口一 | 全量逻辑拓扑：`backupSuperPods[]`、`workSuperPods[]`，含 devices、intra/inter/cross 链路 | **保证先到**；每次重调度/回切重发 |
| 接口二 | 全量保护关系：`backupRelations[]` = `backupServerIP → physicalSuperPodId` | 接口一之后到达；每次重调度/回切重发 |

### 1.2 输出

对每个保护超节点的每台 OXC，将交叉集合收敛到「当前保护关系」要求的集合；失败可被调用方感知。

### 1.3 不做什么

- 不做重调度决策、不改物理链路；
- **不持久化**：不维护 applied 账本，不落库/落盘状态；当前交叉只来自设备快照；
- 不做可靠性重试队列/主备；
- 不做鉴权、限流（内网演示）。

---

## 2. 多 OXC 拓扑模型

### 2.1 节点与链路

```
保护超节点 A (backupSuperPods[].superNodeId)
  ├─ AI_SERVER ×M（NPU server；例如 16 张 NPU 卡，每卡 7 个上行端口 NPU<n>-<p>）
  ├─ OCS/OXC ×N（多台，并行；deviceType=OCS）
  └─ 工作超节点 W (workSuperPods[].physicalSuperPodId)
       └─ L2_SWITCH ×P（顶层交换机 L*，带 planeId，如 p1..p7）
```

| 链路 | 出处 | 语义 |
|---|---|---|
| 保护侧下联：NPU server 端口 ↔ OXC 端口 | `interDeviceLinks` | 两端设备类型从 `devices[]` 按 IP 查得；**不依赖 `linkType`** |
| 保护侧下联（旧格式）：电交换机端口 ↔ OXC 端口 | `interDeviceLinks` | 兼容旧样例；平面号取电交换机 `planeId` |
| 工作侧上行：OXC 端口 ↔ 工作交换机端口 | `crossSuperPodLinks` | `backupOcsIp` 定位 OXC，`backupOcsPortName` 是 OXC 上行端口，`workSwitchIp` 定位工作交换机 |
| 既有业务交叉 | 拓扑 `intraDeviceLinks` | 工作超节点自身占用 OXC 的既有交叉，保护侧**保留不动**并避开其占用的上联 |
| OXC 内交叉 | NCE-T `query-oxclinks`（或日志模式模拟状态） | 本次要建/删的对象 |

`intraDeviceLinks` 解析为各 OXC 的 `existing_crosses`；其中与保护端口无关的交叉占用端口记为
`occupied_ports`，保护配对不选这些端口。当前设备实况仍来自快照（真实模式）或进程内模拟状态。

### 2.2 设备类型识别（不看 linkType）

`interDeviceLinks` 每条先用 `srcDeviceIp`/`dstDeviceIp` 到本保护超节点的 `devices[]` 查类型：

- 一端 `OCS`、另一端 `AI_SERVER`：AI_SERVER 侧端口名必须为严格的 `NPU<n>-<p>`（兼容 `_`）；
  **平面号 = 分隔符后的纯数字编号 `p`**（AI_SERVER 端口没有 planeId，只能解析；
  `NPU0-ethernet7`、`eth0-1` 等非法形状判为 issue 并忽略）；
  OCS 侧端口即保护相关端口（下联）。
- 一端 `OCS`、另一端 `ELECTRIC_SWITCH`：旧格式兼容；平面号取电交换机 `planeId`，
  OCS 侧端口为保护相关端口。
- 其它（如 AI_SERVER ↔ ELECTRIC_SWITCH、非 OCS 链路）：忽略。
- 不假设 NPU 数量/前缀，也不假设端口条数；`NPU0..NPU15` 或更多均可；
  **只解析 `-` 后的数字（端口号 = 平面号）**。

### 2.3 平面号规范化与 L 设备

- 工作超节点 `L2_SWITCH` 必须提供 `planeId`（统一 1-indexed，如 `p1..p7`）；每台工作交换机一个平面。
- 内部匹配键 `plane_key`：取末尾数字去前导零（`p1`→`1`、`1`→`1`）。
  NPU 端口后缀同样规范化（`NPU1-1`→`1`、`NPU1_1`→`1`）。展示/日志用工作 L 的原始 `planeId`。
- 保护侧平面键集合与目标工作超节点平面键集合一致时直接匹配；两侧编号起点不同时，
  **只有两侧都是连续数字编号且数量相同**（如 `1..7` ↔ `0..6`）才按自然序一一对应；
  非连续/稀疏集合（如 `{1..6,8}` vs `{1..7}`）绝不按排序 zip，只认同号平面，其余冻结并阻断。
- `crossSuperPodLinks.workSwitchIp` → `workSuperPods[].devices` 中的 L2_SWITCH →
  `(work_pod_id, 平面键)`；无对应交换机或缺少 planeId 的链路告警并忽略。

### 2.4 每台 OXC 的数据结构

`BackupPod.ocs[ocs_ip] -> OcsLinks`：

- `downlinks: 平面键 -> 保护相关 OXC 端口列表`（下联，来自保护侧链路）
- `uplinks: (work_pod_id, 平面键) -> 上行 OXC 端口列表`（来自 crossSuperPodLinks）
- `existing_crosses: 既有交叉集合`（来自 intraDeviceLinks；与保护端口无关者占用上联）

所有端口列表去重后按自然序排序。

---

## 3. 期望集合

### 3.1 服务关系（0/1）

对接口二，按 `backupServerIP → topology.server_to_pod` 反查保护超节点：

- 一个保护超节点的所有在用备份节点必须指向同一个工作超节点 W；
- 出现两个不同 W ⇒ 违约，**本批跳过该保护超节点**（其端口冻结，见 §4）；
- 没有在用节点 ⇒ 目标为空，期望集合为空；
- 关系指向未知服务器 ⇒ 告警并忽略该条；
- **已知 server 的关系指向未知工作超节点** ⇒ 该保护超节点本批跳过并冻结全部保护端口
  （不得当成“无关系”去释放）；同一保护节点的其它有效关系也一并作废；
- 跨保护超节点重复 AI_SERVER IP、或同一超节点设备 IP 重复 ⇒ 相关节点进 `conflict_pods`，
  归属不确定，全部跳过并冻结。

### 3.2 同平面配对（不跨平面、不跨 OXC）

对每个保护超节点 A、目标 W：

```
for 每台属于 A 的 OXC:
  for 每个平面 p (保护侧平面键 -> 工作平面键):
    D = sort_natural(A.ocs[oxc].downlinks[p_npu])              # 保护侧下联端口
    all_U = A.ocs[oxc].uplinks[(W, p_work)]                    # 通往该平面 L 的上行端口
    U = sort_natural([u for u in all_U if u not in occupied])  # 排除既有业务占用的空闲上联
    for i in 1..|D|:   # 要求 |D| == |U|，否则冻结该平面保护端口并阻断
        cross(oxc, D[i], U[i])
```

- 同一 OXC、同一平面内，任意双射在业务上等价；实现取自然序，保证确定性、可审计；
- **不同平面、不同 OXC 之间绝不配对**；平面 p 的下联只能接到通往平面 p 的 L 的上行；
- 平面数、每平面端口数、NPU 卡数均按数据，不写死；
- 某平面没有上联、没有空闲上联、`|D| != |U|`、端口与自己成对、或平面映射不上时：
  该平面保护下联端口全部加入 `frozen_ports`，不删除其上既有交叉；其它完整平面仍可收敛，
  但整批记录 `blocked` 并按失败上报。端口与自己成对时冻结该保护端口并阻断。
- 若目标 W 存在却一条交叉都算不出 ⇒ 整个保护节点跳过并冻结；

样例：
- `topology-multi-oxc.json`（无既有占用）：2 OXC × 7 平面 × 8 条 = **112 条**（每 OXC 56 条）。
- `topology-npu8x7.json`（真实形态）：8 个 NPU ×7 端口，每 OXC 每平面 4 条 NPU 下联；
  每 OXC×每 L 有 12 条物理上联，其中 8 条已被工作业务既有交叉占用、剩 4 条空闲
  → 2 OXC × 7 平面 × 4 条 = **56 条**（每 OXC 28 条）；既有 112 条交叉保留不动。

### 3.3 保护相关端口与全局删除范围

```
protection_ports[ocs_ip] = ⋃_{所有保护超节点 A} A 的相关 OXC 端口（即 downlinks 的端口）
```

- 范围是**所有保护超节点**的并集，不只当前正在处理的 A；
- 端口范围包含旧版电交换机下联和当前 NPU server 下联；
- 与任何保护端口都无连纤的 OXC 端口不在范围内。

---

## 4. 收敛：无账本、按快照做差集

### 4.1 读取现有交叉

每次收敛（收到关系或拓扑且关系已在）时：

- 对 `protection_ports` 中的每台 OXC 调用 `Gateway.snapshot(ocs_ip)`；
- real 模式 = `query-oxclinks` 实时查询；`off` 模式 = 进程内模拟设备状态（不落盘，重启清空）；
- 读某台 OXC 失败 ⇒ 记录错误、**不对该 OXC 执行任何增删**，其余 OXC 继续；本次 `ok=false`。

### 4.2 差集

对每台快照成功的 OXC：

```
相关现有 = { cross ∈ current | cross 任一端 ∈ protection_ports[ocs_ip]
                                且 cross 任一端 ∉ frozen_ports[ocs_ip] }
delete = 相关现有 − desired
create = desired − current    # 注意用全量 current：已恰好存在的期望交叉不重发
```

- **删除**：删所有保护超节点相关端口上的现有交叉且不在全局期望中的（不分属于哪个保护节点、
  是否本进程创建、是否历史遗留）；
- **新建**：期望中设备上还不存在的交叉；
- **不碰**：两端均不在任何保护端口的交叉永远不删；若某条这类交叉占用了期望要用的上行端口，
  CREATE 会失败并上报，不删它；
- **冻结**：保护超节点被跳过（0/1 冲突、AI_SERVER 归属冲突、无效目标关系、算不出交叉、
  无保护侧端口），或某个平面数据缺失/条数不等/映射不上时，其 downlinks 端口加入
  `frozen_ports`；任何碰到冻结端口的现有交叉不参与删除；
- 每次收敛都重新查快照，所以部分失败、换绑、释放、重启后都由同一套差集逻辑自然收敛；
- 操作顺序：**先发完全部 DELETE，再发完全部 CREATE**（同 OXC 端口换绑复用要求）。

### 4.3 无持久化 / 重启

- 不维护 applied 账本；服务重启后，拓扑/关系重新到达即可按设备快照重算；
- `--ncet off` 的模拟设备状态只存在于测试/演示进程内，不是持久化状态。

---

## 5. 失败与接口语义

- Gateway `apply` 可能部分失败；单台快照失败、整批异常、回查未生效、越界变化都归为失败；
- 汇总中的 `failedOps` 逐条给出 `action/ocsIp/backupSuperPod/workSuperPod/plane/pair/downPort/upPort/error`（及 `errorCode`）；
- **不整批回滚、不清空设备现状**：成功的项留在设备上；下次全量通知时以设备快照重算，失败/未完成项自然重试；
- 协议：`ok = 无快照失败 且 deleteFailed==0 且 createFailed==0 且 plan.blocked 为空`；
  返回码：`ok=true` → HTTP 200；`ok=false` → **HTTP 502**（body 为汇总，含 `ok:false`、`error`、
  `blocked`、`errors`、`failedOps`）；
  报文非法 400；未知路径 404。
- 汇总字段：
  `batch/trigger/mode/ok/desiredCrosses/currentRelated/deletePlanned/deleteOk/deleteFailed/createPlanned/createOk/createFailed/failedOps/errors/blocked/issues`；
  失败时增加 `error`（快照错误文本 + "N 条交叉操作失败" + "计划被阻断 N 项"）。
- 审计 `reconcile` 事件省略体积大的 `issues` 文本与 `failedOps` 明细（保留计数/错误概述），细节在 HTTP body 与逐条 `cross_op` 中。

---

## 6. 日志契约

JSONL，一行一个事件，同时写 stdout 与 `--audit-log` 文件。

**每条交叉操作一行 `cross_op`**：

```json
{"ts":"...","event":"cross_op","batch":3,"mode":"log",
 "action":"DELETE","status":"ok","verified":true,
 "ocsIp":"192.0.2.11","backupSuperPod":"backup-sn-01","workSuperPod":"work-sn-01",
 "plane":"p1","pair":"1/8","downPort":"1","upPort":"57","reason":"not-in-desired"}
```

- CREATE 的元数据直接取 DesiredCross（`reason="missing-in-device"`）；
- DELETE 的元数据从拓扑反查：命中的保护侧端口作为 downPort，另一端推断原工作节点/平面；
  推断不到时 `workSuperPod="unknown"`，`plane` 退化用平面键；
- 失败项带 `error` 与可选 `errorCode`；`verified` 表示是否经过设备回查（log 模式视为已确认）。

**汇总 `reconcile`**：字段见 §5。

敏感信息：NCE-T 账号口令只从参数/环境变量读，不进日志。

---

## 7. 北向接口映射（HTTP）

| 方法 | 路径 | 报文体 | 返回 |
|---|---|---|---|
| POST | `/api/v1/topology` | 接口一原样 JSON | `200`（关系未到则 skipped）或 `502` + 汇总 |
| POST | `/api/v1/relations` | 接口二原样 JSON | `200` + 汇总，失败 `502` |
| GET | `/api/v1/state` | — | 模式/批次/最近一次收敛汇总（无账本） |
| GET | `/healthz` | — | `{"ok":true}` |

接口一先到：只登记拓扑；接口二到达后才开始收敛；空关系列表合法（全部断开）。
报文不合法 → `400`；处理异常 → `500`。

---

## 8. NCE-T 适配（real 模式）

> 前提：`network-elements` 已永久下线，不存在兜底分支；设备与端口标识从下面两个查询接口来。

- **设备标识**：`POST .../query-oxclinks`。`objList[].oxcLinks[].aOxcPort/zOxcPort`
  自带 `devUuid/devIpv4/devName/devType/devLogicId`；一个 NCE-T 可纳管多台 OXC，按 IP 精确匹配。
  交叉为空的环境（裸设备）用 `query-portlinks` 的端口对象补设备标识。
- **端口**：`POST .../query-portlinks`，`input.devUuid` 必须为 `null`，本地按 IP 过滤；
  兼容 `portLinks[].oxcPort` / `portInfoList` / 单条 `oxcPort`，按 `isTruncated/marker` 翻页；
  解析出 0 个端口直接报错。
- **传输**：`ProxyHandler({})` 强制绕过系统代理；自签证书 `CERT_NONE`；Basic 认证。
- **下发报文**：`{"huawei-nce-dcoxc:oxclink":[{"devUuid":"…","oxcLinks":[{"aOxcPort":{…},"zOxcPort":{…},"direction":"DUAL_FIBER_BIDIRECTIONAL"}]}],"action":"ADD"|"DELETE"}`；
  端口对象 9 字段用清单真实值。
- **响应语义**：通常 1 条聚合结果（`errorCode=0` 整批成功）；条数等于下发条数时按位置映射；
  失败原因优先 `errorMessage`。
- **成功判据**：下发前后各取一次 `query-oxclinks` 快照逐对判断；HTTP 200 / `errors:null` 不算成功。
- **越界**：下发前后出现非本批端口对变化 ⇒ 整批失败，告警，保持设备现状。
- **多 OXC**：下发按 OXC 分组，单台异常不拖垮其它；每台 OXC 独立快照。
- **错误码**：`30010318` RESTCONF 端口对不可用；`30010323` 插损过大。
- **幂等/既有交叉**：CREATE 已存在、DELETE 不存在按回查成功处理；通道侧的 `preexisting` 仅作信息，
  不参与删除范围（删除完全由 §4.2 端口范围 + 期望差集决定）。

---

## 9. 边界与异常

| 情况 | 处理 |
|---|---|
| 关系里的 `backupServerIP` 不在任何保护超节点的 AI_SERVER 中 | 告警、忽略该条 |
| 已知 server 的关系指向未下发的工作超节点 | 该保护超节点跳过并冻结全部端口，`blocked`、HTTP 502；其它关系/节点不受影响 |
| 跨保护超节点重复 AI_SERVER IP / 节点内设备 IP 重复 | 相关节点进 `conflict_pods`，全部跳过并冻结，`blocked`、HTTP 502 |
| 同一保护超节点出现两个不同 W | 违约，跳过该保护超节点并冻结其端口 |
| 有目标 W 但算不出交叉 / 无保护侧端口 | 跳过该保护超节点并冻结其端口 |
| 下联条数与空闲上联条数不等（len(D) != len(空闲 U)） | 冻结该平面保护端口、不配对、`blocked` |
| 端口对两端相同 | 冻结该保护端口、`blocked` |
| 某平面只有单侧端口 / 没有空闲上联 | 冻结该平面保护端口、`blocked` |
| 平面编号集合相同 | 直接同号对应 |
| 两侧连续编号但起点不同（如 1..7 vs 0..6） | 告警，按自然序一一对应（连续且数量相同才允许） |
| 平面集合非连续/稀疏且数量相同（如 {1..6,8} vs {1..7}） | 不 zip；只认同号，未匹配平面冻结并 `blocked` |
| AI_SERVER 端口名不符合严格 `NPU<n>[-_]<p>` | 告警，忽略该条链路 |
| 工作交换机缺少 planeId 或重复平面 | 告警，忽略 |
| 某台 OXC 快照失败 | 记入 errors，该 OXC 本次不动作，其余继续；`ok=false` |
| 任一增删失败 | 记入 failedOps；`ok=false`，HTTP 502；不整批回滚，下次按快照重算 |
| 工作业务既有交叉（intraDeviceLinks）占用上联 | 保留不删；保护配对只从空闲上联选，排除这些端口 |
| 设备上仍有其它无关交叉占用期望端口 | 不删无关交叉；CREATE 失败并上报 |
| 设备上遗留的保护相关交叉 | 不在期望中则由全局差集删除（含其它保护超节点的） |
| 拓扑里保护节点已不存在但设备有相关交叉 | 新拓扑未列出其端口则不在保护范围，不碰（数据可信） |

---

## 10. 测试与样例

- `tests/`：88 条 unittest（`python3 -m unittest discover -s tests`）
  - model：旧/新拓扑解析、设备类型识别（无视 linkType、反向链路）、NPU 端口严格格式与平面解析、
    平面规范化、既有交叉解析、重复 AI_SERVER 冲突；
  - planner：同平面配对与自然序、0/1 冲突冻结、稀疏平面不 zip、缺上联/条数不等冻结、
    无效 work pod 关系冻结、多 OXC 无占用 112 条、新版 8×7 空闲上联 56 条、既有交叉不触碰；
  - service：多 OXC 112 条与新版 56 条、换绑先删后建、部分失败按快照重试、
    **全局删除范围（跨保护节点）**、无效关系/重复 server/局部缺上联不误删、无关端口交叉保留、
    既有期望交叉不重发、重启无账本、快照/执行失败/计划阻断、审计字段、失败明细；
  - server：HTTP 端到端（200 / 502 失败 / 400 / 404）；
  - ncet：报文 9 字段、聚合/逐条错误、回查、越界、幂等、多 OCS 隔离、分页等。
- 样例（`examples/`）：
  - `topology-npu8x7.json`：新版真实形态——8 个 NPU ×7 端口、2 OXC、7 台 L(p1..p7)、
    每 OXC–L 12 条上联（8 条被 intra 既有交叉占用，4 条空闲）；保护期望 56 条；
  - `topology-multi-oxc.json`：2 OXC、NPU server 16 卡 × 7 端口、7 台 L(p1..p7)、112 上联 + 112 保护侧链路；
  - `relations-multi-w1.json`；
  - `topology.json`（旧单 OXC）、`relations-w1/w2.json`、`relations-empty.json`、`scenario-protection-switch.json`、`demo-audit.jsonl`。
- demo（`python3 -m ocu demo`）仍回放旧单 OXC 换绑场景（0→56→删56建56→…→删56）；
  多 OXC 样例（112 条与新版 56 条）通过测试与直接投递验证。

---

## 11. 假设清单

1. 平面号：L 设备必有 `planeId`，统一 1-indexed（p1..p7）；NPU 端口没有 planeId，只从严格
   端口名 `NPU<n>[-_]<p>` 的尾部纯数字解析；端口后缀与 planeId 数字一一对应。
2. `linkType` 不作为判定依据；接口文档的既有枚举可能被填作占位，链路按端点设备类型识别。
3. 保护超节点可有 ≥1 台 OXC；当前真实形态样例为 2 OXC、8 个 NPU（NPU1..4→OXC1、NPU5..8→OXC2）
   ×7 端口；每条 OXC–L 有 12 条上联（8 条被工作业务既有交叉占用、4 条空闲）；
   另有多 OXC 无占用样例（112 条）。数量全部按数据，不写死。
4. `intraDeviceLinks` 是工作超节点自身占用的既有交叉，保护侧保留不动；其与保护端口无关的
   占用端口用于排除空闲上联。当前设备实况仍来自设备快照（真实模式）或内存模拟状态（演示模式）；
   演示模式不会自动把拓扑 intra 写入模拟设备，需要占用时用 LogGateway(initial=...) 预置。
5. 无持久化：不存 applied；操作失败后靠下次全量通知 + 设备快照自然重试。
6. 同一平面内任意双射等价，实现取自然序；不允许跨平面/跨 OXC。
7. 端口名在拓扑与 NCE-T 两侧逐字符一致，不做名字映射；样例名字仅为示例。
8. 接口一全量且先于接口二；数据可信，不做防御性重试。
9. 接口文档中 `network-elements` 不存在；设备/端口标识来自 `query-oxclinks` / `query-portlinks`。
10. 失败由接口上报（HTTP 502），不做整批回滚，也不在 OCU 内维护待重试队列。

---

## 12. 目录

```
ocu/
├── DESIGN.md            本方案
├── README.md            运行方式 / 日志样例 / 样例步骤
├── ocu/
│   ├── model.py         报文解析、设备与链路索引（多 OXC、平面、NPU 端口解析）
│   ├── planner.py       关系 → 期望交叉集合（平面匹配、同平面配对、冻结端口）
│   ├── gateway.py       执行通道抽象 + Log 执行器（内存模拟设备状态）
│   ├── ncet.py          NCE-T 客户端、清单解析、报文构造（real 模式）
│   ├── service.py       协调器：快照差集、全局删除范围、先删后建、失败汇总
│   ├── audit.py         审计日志（JSONL）
│   ├── server.py        HTTP 两个接口 + 状态查询（失败 502）
│   ├── samples.py       固定样例报文加载（examples/）
│   ├── demo.py          一键演示
│   └── __main__.py      CLI
├── tests/               unittest
└── examples/            固定样例报文
```
