# OCU 保护交叉收敛 —— 设计方案

> 状态：**已按 2026-12-08 确认口径定稿**，配套可运行实现见本目录。
> 文档里的「保护超节点」＝北向接口文档里的 `backupSuperPods`（备份超节点）；「OCS」＝文档中部分位置的 OXC。
> 二者是同一对象的不同叫法，代码统一用 `backup` / `OCS`。

---

## 0. 一句话

> **链路是预设的，OCU 只负责让 OCS 内的交叉与「全量保护关系」一致**：
> 每个保护超节点在任一时刻服务 0 或 1 个工作超节点；服务关系变化时，
> **先删旧交叉、再建新交叉**；物理链路不因换绑而改变，断开只能靠删交叉。

---

## 1. 需求与范围

### 1.1 输入（仅两个北向接口）

| 接口 | 内容 | 到达约定 |
|---|---|---|
| 接口一 | 全量逻辑拓扑：`backupSuperPods[]`、`workSuperPods[]`，含设备、设备间链路、跨超节点链路、设备内交叉 | **保证先到**；每次重调度/回切重发 |
| 接口二 | 全量保护关系：`backupRelations[]` = `backupServerIP → physicalSuperPodId` | 接口一之后到达；每次重调度/回切重发 |

**唯一数据源**：拓扑接口。期望集合只由拓扑 + 关系推导；NCE-T 的交叉/端口查询
只用于**拼装报文与下发后回查**，不作为期望状态来源。

### 1.2 输出

对每个保护超节点 B 的 OCS，把交叉集合收敛到「B 当前服务的工作超节点 W」所要求的集合：

- 建立：每平面 8 对（下行端口 ↔ 上联端口）；
- 删除：只删 **OCU 自己建过、且已不在期望集合中** 的那些（精确到具体端口对）。

### 1.3 明确不做

- 不做重调度决策、不改物理链路、不配交换机；
- 不做可靠性工程：不持久化跨重启、不做重试队列/主备/幂等去重（本期明确不要求）；
- 不做鉴权、限流（内网演示）。

> 唯一的「可靠性」要求来自接口语义：每次都是全量，OCU 自己算增量。

---

## 2. 术语与拓扑

### 2.1 上下联是「归属」，不是「跨不跨超节点」

- 保护超节点内的**电交换机 → OCS** 这条链路，是**交换机的上联**；
- 在 OCS 这一侧，同一个端口叫 **OCS 下行端口**（归属保护侧交换机）；
- OCS 面向工作超节点顶层交换机的端口叫 **OCS 上行端口**（归属工作侧交换机）。

因此「下联端口集合 D」和「上联端口集合 U」都是 **OCS 端口**，只是归属不同。
跨不跨超节点由工作侧交换机属于哪个 `workSuperPod` 决定，与上下联命名无关。

### 2.2 三类链路（每平面）

| 链路 | 两端 | 数量 | 数据出处 |
|---|---|---|---|
| 下联 | 保护平面电交换机端口 ↔ **OCS 下行端口** | 每平面 8 条 | `interDeviceLinks` / `ELECTRIC_SWITCH_TO_OCS_DOWNLINK`，取 `dstPortName` |
| 上联 | **OCS 上行端口** ↔ 工作超节点同平面顶层交换机端口 | 每平面 8 条 | `crossSuperPodLinks`，取 `backupOcsPortName` |
| 交叉 | OCS 下行端口 ↔ OCS 上行端口 | 每平面 8 对 | **本方案要建/删的对象**（NCE-T `config-oxclinks`） |

平面数 7 只是当前规格：**按数据里的平面集合迭代**，不硬编码；每平面的条数也按实际链路，
不等时告警并按较小值配对（数据可信，正常应相等）。

### 2.3 实体与归属

```
保护超节点 B (superNodeId)
  ├─ OCS ×1                         deviceType=OCS，mgmtIp 作为该 OCS 的键
  ├─ 平面电交换机 ×N                 deviceType=ELECTRIC_SWITCH，planeId=p1..pN
  ├─ AI_SERVER ×M                    mgmtIp 用于把 backupServerIP 反查回 B
  ├─ 下联：交换机 p → OCS 下行端口
  └─ 上联：OCS 上行端口 → 各工作超节点 W 的顶层交换机（同平面）
工作超节点 W (physicalSuperPodId)
  └─ 顶层交换机 ×N                  deviceType=L2_SWITCH，planeId=p1..pN
```

关系解析链：`backupServerIP → B.devices(AI_SERVER).mgmtIp → B → B.ocs`；
`crossSuperPodLinks.workSwitchIp → workSuperPods[].devices.mgmtIp → (W, plane)`。

---

## 3. 期望集合

### 3.1 服务关系（0/1）

对接口二，按 `backupServerIP` 反查保护超节点，得到：

```
active: B → W    （B 的任意在用备份节点所绑定的 physicalSuperPodId）
```

- 一个 B 的多个节点必须指向同一个 W（确认口径：任一时刻 0 或 1 个）；
  出现两个不同 W ⇒ 数据违约，**本批跳过该 B**（保留旧交叉，不误删）；
- B 没有在用节点 ⇒ `active[B] = None`，期望集合为空（要断开）。

### 3.2 每平面的配对

同一平面内，8 条下联与 8 条上联的**任意双射在业务上等价**（确认口径），
因此实现取**确定性**配对，保证可复现、可审计、重发不抖动：

```
for plane p:
    D = sort_natural( B 的下联 OCS 端口，plane=p )     # 8 条
    U = sort_natural( B 通往 W 的上联 OCS 端口，plane=p )  # 8 条
    for i in 1..min(|D|, |U|):
        cross( D[i], U[i] )
```

- 排序用「自然序」（`1-2` 在 `1-10` 前），不是字典序；
- 配对只在**同平面**内进行；`planeId` 按 `p1` 格式、忽略大小写与首尾空白；
- 交叉是**无向边**（一条 cross = 两个同 OCS 端口的一条连接），规范化时端口对按自然序排列。

### 3.3 期望集合

```
Desired(B) = { Cross(B.ocs, d, u) | p ∈ planes(B), i }
Desired     = ⋃_B Desired(B)
```

当前规格：7 平面 × 8 = **56 条/保护超节点**（不是 8 条）。

若 B 有目标 W，但一条可用交叉都算不出来（上联全部缺失/平面全不匹配）：
视为数据不完整，**本批跳过 B**（保留旧交叉），并告警——不执行「删光」这种破坏性动作。

---

## 4. 增量与执行顺序

### 4.1 差集

OCU 维护 `applied`：自己成功下发过的交叉集合（按 B 分组，带平面/序号/目标 W）。

```
delete = applied − desired     # 只可能来自 applied，天然「只删相关交叉」
create = desired − applied
```

- 重复通知、内容不变 ⇒ 差集为空 ⇒ **不产生任何下发**；
- 换绑 W1→W2 ⇒ 56 删 + 56 建；
- 关系清空 ⇒ 56 删；
- 拓扑里存在、但不在 `applied` 里的交叉（别人的业务）⇒ **永远不碰**。

### 4.2 顺序：先删后建（硬约束）

同一 OCS 端口同时只能有一条交叉；换绑时下行端口要被复用，
所以 **必须先执行完全部 DELETE，再执行 CREATE**。不允许按 B 交错。

### 4.3 部分失败与成功判据

NCE-T 批量下发允许部分失败，而且 **HTTP 200 不携带成功语义**。因此：

- 下发前后各取一次 `query-oxclinks` 快照，按端口对逐条判断（见 §8）；
- 回查生效才算成功：成功的删/建才更新 `applied`，未生效的保留原状，下次全量再算；
- 回查发现非本批端口对发生变化 → 判定越界，整批失败、告警、不改账本；
- 汇总里给出 `deleteOk/deleteFailed/createOk/createFailed`，失败逐条带 `error`。

### 4.4 幂等

所有动作都由「当前拓扑 + 当前关系 + applied」推导，不依赖通知次数；
同样的输入重复到达，差集恒为空。

---

## 5. 状态与唯一数据源

| 数据 | 来源 | 用途 |
|---|---|---|
| 设备、平面、上下联端口、工作节点归属 | 拓扑接口（唯一数据源） | 计算期望集合 |
| 当前生效的交叉 | `applied`（OCU 自己的下发账本） | 算差集、精确删除 |
| 端口 UUID / 设备 UUID | NCE-T `query-oxclinks` + `query-portlinks`（仅 real 模式） | 拼下发报文、下发后回查 |

> 为什么当前交叉不用拓扑里的 `intraDeviceLinks`：它是**逻辑拓扑**（下发方的视角），
> 不保证等于 OCS 实况；而「只删自己建过的」要求精确到具体端口对，账本最可靠。
> real 模式只用 `query-oxclinks` 做「下发是否生效」的判据，
> 不拿它反推期望集合，避免引入第二个事实源。

---

## 6. 双通道与日志契约

### 6.1 开关

`--ncet off|on`（默认 `off`）：

| 模式 | 行为 |
|---|---|
| `off`（演示） | **不发起任何 NCE-T 交互**；每条增删交叉按固定字段打印到审计日志，供上级审查 |
| `on` | 解析 UUID 后调用 `config-oxclinks`，**逐条回查**后才算成功 |

两种模式**共用同一套决策与日志**，唯一差别是执行器；`mode` 字段标明。

### 6.2 日志（审查口径）

JSONL，一行一个事件；同时写 stdout 与 `--audit-log` 文件。

**每条交叉操作一行**：

```json
{"ts":"2026-12-08T15:02:11.412+08:00","event":"cross_op","batch":3,"mode":"log",
 "action":"DELETE","status":"ok","ocsIp":"192.0.2.10","backupSuperPod":"backup-sn-01",
 "workSuperPod":"work-sn-01","plane":"p1","pair":"1/8",
 "downPort":"1-1(ODU)","upPort":"2-1(ODU)",
 "reason":"target-changed work-sn-01->work-sn-02"}
```

**每次收敛一行汇总**：

```json
{"ts":"...","event":"reconcile","batch":3,"trigger":"relations","mode":"log",
 "desiredCrosses":56,"deletePlanned":56,"deleteOk":56,"deleteFailed":0,
 "createPlanned":56,"createOk":56,"createFailed":0,
 "appliedCrosses":56,"issues":0}
```

审查要点因此可以直接对：**哪些端口对、属于哪个 B/W/平面、第几条、为什么、成功与否**。

### 6.3 审计不落敏感信息

NCE-T 账号口令只从环境变量/参数读，**不进日志**。

---

## 7. 北向接口映射（HTTP）

OCU 自己对外提供（路径为本实现约定，报文体严格按北向文档）：

| 方法 | 路径 | 报文体 | 返回 |
|---|---|---|---|
| POST | `/api/v1/topology` | 接口一原样 JSON | `200` + 本次收敛汇总 |
| POST | `/api/v1/relations` | 接口二原样 JSON | `200` + 本次收敛汇总 |
| GET | `/api/v1/state` | — | 当前 applied / 期望 / 模式（排障用） |
| GET | `/healthz` | — | `{"ok":true}` |

- 接口一先到：只登记拓扑，**不动作**（还没有关系，不能删任何东西）；
- 接口二到达后才开始收敛；空关系列表是合法输入（表示全部断开）。
- 报文不合法 → `400` + `{"error":"..."}`；处理异常 → `500`。

---

## 8. NCE-T 适配（real 模式）

> 前提：`network-elements` 已永久下线，**不存在兜底分支**；设备与端口标识只从下面两个查询接口来。

- **设备标识**：`POST .../query-oxclinks`。`objList[].oxcLinks[].aOxcPort/zOxcPort`
  自带 `devUuid/devIpv4/devName/devType/devLogicId`；一个 NCE-T 可能纳管多台 OXC，按 IP 精确匹配。
  交叉为空的环境（裸设备）再用 `query-portlinks` 的端口对象补设备标识。
- **端口**：`POST .../query-portlinks`，`input.devUuid` 必须为 `null`，本地按 IP 过滤。
  实测形态是 `objList[].portLinks[].oxcPort`，兼容 `portInfoList` 与单条 `oxcPort`；
  按 `isTruncated/marker` 翻页。端口名逐字符取自设备（真实形如
  `Shelf0-1-P1OM256-101(R101/T101)`），不用演示命名。
- **传输**：`ProxyHandler({})` 强制绕过系统/内网代理；自签证书 `CERT_NONE`；Basic 认证。
- **下发报文**：`POST .../config-oxclinks`。实测外形必须是
  `{"huawei-nce-dcoxc:oxclink":[{"devUuid":"…","oxcLinks":[{"aOxcPort":{…},"zOxcPort":{…},"direction":"DUAL_FIBER_BIDIRECTIONAL"}]}],"action":"ADD"|"DELETE"}`；
  旧的 `huawei-nce-dcoxc:input` + `CREATE/DELETE` 外形会 200 但设备零变化。
  端口对象 9 字段全部用清单真实值（`devType=OptiXtrans DX808`、`devRole=OXC`、`devLogicId=NE=…`），不硬编码。
- **响应语义**：整批通常只返回 1 条聚合结果（`errorCode=0` 整批成功、非 0 整批失败）；
  只有返回条数与下发条数相等时才按位置逐条映射。失败原因优先取 `errorMessage`（`errorDesc` 常空）。
- **成功判据**：下发前后各取一次 `query-oxclinks` 快照，逐对判断——
  CREATE 后端口对必须出现，DELETE 后必须消失；HTTP 200 / `errors:null` 不算成功。
  下发前后若出现非本批端口对的变化，判定越界，整批失败并告警。
- **幂等**：CREATE 已存在、DELETE 不存在，按成功处理（以回查为准）。
- **错误码**：`30010318` = RESTCONF 侧端口对不可用（重试无效）；`30010323` = GUI 预检插损过大。
  端口对不可用时该对失败并上报，不静默跳过；配对需要上游给「已连纤验证的端口对」。
- **日志**：`cross_op` 增加 `verified`（是否经设备回查/演示确认），失败时带 `errorCode`。
- **端口数校验**：`query-portlinks` 解析出 0 个端口时直接报错，不进入「找不到端口」的静默失败。
- **账本边界**：`applied` 只记「OCU 自己成功下发并经回查生效」的端口对；**不从设备快照反推、
  不采纳设备上既有的交叉**。不存在「补账」：设备上原本就有、但不是本进程建过的交叉一律不碰，
  即使它恰好等于某个期望端口对（CREATE 以回查视为已存在而成功时，也不把它算作自己建过的，
  不进入可删除集合）。重启后账本为空，只按期望下发；绝不删除基线里已有的交叉。

---

## 9. 边界与异常

| 情况 | 处理 |
|---|---|
| 关系里的 `backupServerIP` 不在任何 B 的 AI_SERVER 中 | 告警、忽略该条；其余照常 |
| 关系指向未下发的工作超节点 | 告警、忽略该条 |
| 同一个 B 出现两个不同 W | 违约，跳过该 B（保留旧交叉） |
| 有目标 W 但算不出交叉 | 跳过该 B（保留旧交叉），告警 |
| 下联/上联条数不等 | 按较小值配对，告警 |
| 端口对两端相同 | 跳过该对，告警 |
| 某平面只有单侧链路 | 跳过该平面，告警 |
| 拓扑里 B 消失但 applied 里还有 | 告警；无法定位 OCS，不动（本期不做可靠性） |
| 端口对报 `30010323` / `30010318` | 该对失败并上报错误码，要求上游给可用备选端口对；不跳过、不自行换对 |
| 下发前后出现非本批端口对变化 | 越界，整批失败并告警，不改账本 |

---

## 10. 测试与演示

- 单元测试（`python3 -m unittest discover -s tests`）：
  配对与自然序、0/1 关系、换绑（删 56 → 建 56 的顺序）、重复通知零动作、
  部分失败后账本一致、只在同平面配对、NCE-T 报文 9 字段与错误归因、HTTP 端到端；
  另覆盖：无网元清单的设备发现、端口三形态/分页、回查黑洞判失败、幂等、越界、
  30010323、多 OCS 隔离。
- 一键演示（`python3 -m ocu demo`）：回放 `examples/scenario-protection-switch.json`
  （拓扑 → 绑 W1 建 56 → 换 W2 删 56/建 56 → 重发零动作 → 回切 W1 删 56/建 56 → 释放删 56）。
- 换绑用例（`tests/test_scenario.py`）：同一份场景 JSON 驱动，断言先删后建、下行端口复用、
  删除项指旧工作节点、创建项指新工作节点。
- 固定样例报文在 `examples/`：`topology.json`、`relations-w1.json`、`relations-w2.json`、`relations-empty.json`，另有换绑场景 `scenario-protection-switch.json`，随代码分发。

---

## 11. 假设清单（实现即按此）

1. 平面编号形如 `p1`；`planeId` 属 `DeviceNode` 的正式字段（结构表未同步）。
2. 端口名在拓扑与 NCE-T 两侧逐字符一致（跟随唯一数据源），不需要名字映射；真实名为
   `Shelf0-1-P1OM256-<n>(R<n>/T<n>)`，样例里的 `1-1(ODU)` 仅演示。
3. 交叉无向，`a/z` 顺序无业务含义；但同一平面的配对受物理可用端口对约束
   （无效对会报 `30010318` 或 `30010323`）。
4. 换绑时物理链路不切换：新 W 的上联已预铺并出现在拓扑里；旧 W 的上联仍在。
5. 接口一每次都是全量且先于接口二；数据可信，不做防御性重试。
6. 同一保护超节点只有 1 台 OCS。
7. 演示场景不做鉴权；生产接入需另加。
8. 契约上不存在 `network-elements`；设备/端口标识全部来自 `query-oxclinks` / `query-portlinks`。
9. 物理可用配对应由上游给「已验证端口对」（可选白名单 `allowed_pairs` 尚未实现，
   需需求方确认口径）；当前实现遇到 `30010318` / `30010323` 失败并上报。

---

## 12. 目录

```
ocu/
├── DESIGN.md            本方案
├── README.md            运行方式 / 日志样例 / 演示步骤
├── ocu/
│   ├── model.py         报文解析、设备与链路索引
│   ├── planner.py       服务关系 → 期望交叉集合（含配对）
│   ├── gateway.py       执行通道抽象 + Log 执行器
│   ├── ncet.py          NCE-T 客户端、清单解析、报文构造（real 模式）
│   ├── service.py       协调器：applied 账本、差集、先删后建、汇总
│   ├── audit.py         审计日志（JSONL）
│   ├── server.py        HTTP 两个接口 + 状态查询
│   ├── samples.py       固定样例报文加载（examples/）
│   ├── demo.py          一键演示
│   └── __main__.py      CLI
├── tests/               unittest
└── examples/            固定样例报文
```
