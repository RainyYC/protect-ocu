# OCU 保护交叉收敛（多 OXC 并行）

把「全量保护关系」收敛成多台 OXC 上正确的交叉：**每台 OXC 都建，同平面配对、不跨平面，
先删后建；删除范围 = 所有保护超节点有连纤端口上的现有交叉，与保护节点无关的交叉永不触碰；
无账本、无持久化；只使用空闲上联，工作超节点自身占用的既有交叉保留；
任何读快照/增删失败或数据冲突导致计划被阻断，都由接口按失败返回。**
演示模式不连 NCE-T，把每一条增/删交叉按固定字段写进审计日志，供上级审查。

方案与全部假设见 **[DESIGN.md](DESIGN.md)**。

---

## 30 秒演示

```bash
cd protect-ocu
python3 -m ocu demo
```

demo 回放 `examples/scenario-protection-switch.json`（旧版单 OXC 兼容样例：同一保护节点换工作节点）：
拓扑先到（不动作）→ 绑 `work-sn-01`（建 56）→ 换 `work-sn-02`（删 56、建 56）
→ 重发 `work-sn-02`（零动作）→ 回切 `work-sn-01`（删 56、建 56）→ 清空关系（删 56）。
每行都是 JSON，可直接审查；同一份场景文件也被 `tests/test_scenario.py` 使用。

多 OXC 样例：
- `examples/topology-npu8x7.json`（新版真实形态：8 个 NPU ×7 端口、2 OXC、每 OXC–L 12 条上联；
  8 条/平面/OXC 已被 `intraDeviceLinks` 工作业务占用，剩 4 条空闲）：绑
  `examples/relations-multi-w1.json` → 建 **56** 条（每台 OXC 28 条），既有 112 条交叉保留；
  清空关系 → 只删这 56 条。
- `examples/topology-multi-oxc.json`（2 台 OXC × 7 平面 × 8 条、无既有占用）：建 **112** 条。

> 零第三方依赖，Python 3.10+。

---

## 起服务

```bash
cd protect-ocu
python3 -m ocu serve --host 127.0.0.1 --port 8080 --ncet off --audit-log audit.jsonl
```

另开终端，按北向报文原有格式依次投递（新版真实形态样例）：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/v1/topology \
  --data-binary @examples/topology-npu8x7.json

curl -sS -X POST http://127.0.0.1:8080/api/v1/relations \
  --data-binary @examples/relations-multi-w1.json      # 建 56（两台 OXC 各 28；用空闲上联）

curl -sS http://127.0.0.1:8080/api/v1/state

curl -sS -X POST http://127.0.0.1:8080/api/v1/relations \
  --data-binary @examples/relations-empty.json         # 删 56
```

旧版单 OXC 样例仍可直接投递（`examples/topology.json` + `relations-w1.json/w2.json`）。

接口：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/topology` | 接口一（全量逻辑拓扑），**保证先到** |
| POST | `/api/v1/relations` | 接口二（全量保护关系），到达后才开始收敛 |
| GET | `/api/v1/state` | 模式 / 批次 / 最近一次收敛汇总（排障用，不存交叉账本） |
| GET | `/healthz` | 存活 |

返回码：

- `200`：本次收敛全部成功（或接口一尚未收到关系时的跳过）；
- `400`：报文不合法；
- `404`：未知路径；
- `502`：**发生快照读取失败、任一交叉增删失败，或计划被数据冲突/缺失阻断（相关端口冻结）**
  （body 即汇总，带 `ok:false`、`error`、`blocked`、`failedOps` 明细与计数）；不做整批回滚，
  失败项下次全量通知时按设备快照自然重算重试。

---

## 开关：`--ncet off | on`

| 模式 | 行为 |
|---|---|
| `off`（默认，演示） | **不发起任何 NCE-T 调用**，用进程内模拟设备状态计算删/建并写审计日志（不落盘，重启清空） |
| `on` | 读 `query-oxclinks` 快照、解析 UUID 后调用 `config-oxclinks`，**下发后回查**才算成功 |

```bash
export NCET_BASE='https://192.0.2.10:26335'
export NCET_USER='...'
export NCET_PASSWORD='...'
python3 -m ocu serve --ncet on
```

口令只从参数/环境变量读，**不会进日志**。

NCE-T 适配要点（`network-elements` 已永久下线，不存在兜底分支，也没有开关）：

- 设备/UUID 来自 `query-oxclinks` 的端口对象；端口来自 `query-portlinks`（`devUuid:null`，
  兼容 `portInfoList` / `portLinks[].oxcPort` / 单条 `oxcPort`，按 `isTruncated/marker` 翻页，
  解析出 0 个端口直接报错）。
- 端口对象 9 字段用真实 `devType/devRole/devLogicId`；强制绕过系统代理；自签证书跳过校验。
- 下发报文外形：`{"huawei-nce-dcoxc:oxclink":[{"devUuid":"…","oxcLinks":[{"aOxcPort":{…},"zOxcPort":{…},"direction":"DUAL_FIBER_BIDIRECTIONAL"}]}],"action":"ADD"|"DELETE"}`。
  旧的 `huawei-nce-dcoxc:input` + `CREATE` 会 200 但设备零变化。
- 响应语义：整批通常返回 1 条聚合结果（`errorCode=0` 整批成功/非 0 整批失败）；失败原因优先 `errorMessage`。
- 成功判据是 `query-oxclinks` 回查：CREATE 后出现、DELETE 后消失；HTTP 200 与 `errors:null` 不算。
- 越界变化整批失败；每次收敛都重新读设备快照做差集，不维护 applied 账本。
- 错误码：`30010318` RESTCONF 端口对不可用；`30010323` 插损过大（物理不可用）。
- 审计 `cross_op` 带 `verified`，失败时带 `errorCode`。

---

## 怎么审查日志

每行一个 JSON 事件，一行一条交叉：

```json
{"ts":"2026-12-17T15:30:50.317+08:00","event":"cross_op","batch":3,"mode":"log",
 "action":"DELETE","status":"ok","ocsIp":"192.0.2.11","backupSuperPod":"backup-sn-01",
 "workSuperPod":"work-sn-01","plane":"p1","pair":"1/4",
 "downPort":"1","upPort":"209","reason":"not-in-desired"}
```

汇总行（`issues` 仅计数；HTTP 响应里还带 `issues` 文本、`failedOps` 明细）：

```json
{"ts":"...","event":"reconcile","batch":2,"trigger":"relations","mode":"log",
 "ok":true,"desiredCrosses":56,"currentRelated":0,
 "deletePlanned":0,"deleteOk":0,"deleteFailed":0,
 "createPlanned":56,"createOk":56,"createFailed":0,
 "blocked":[],"errors":[],"issues":0}
```

快速核对：

```bash
# 每次收敛的汇总
grep '"event":"reconcile"' audit.jsonl

# 只看到某个平面的删/建
grep '"plane":"p1"' audit.jsonl | grep -E '"action":"(DELETE|CREATE)"'

# 看失败
grep '"status":"failed"' audit.jsonl
```

审查时可以核对：**数量**（新版样例每台 OXC 7 平面 × 4 空闲上联 = 28，两台共 56；
旧多 OXC 样例无既有占用时每台 OXC 56、共 112）、
**平面**（NPU 端口 `-` 后编号 ↔ 工作 L 设备的 `planeId`，同平面内配对、不跨平面）、
**顺序**（换绑时先 DELETE 后 CREATE）、**范围**（只操作保护相关端口上的交叉、保留工作业务既有交叉）。

---

## 测试

```bash
cd protect-ocu
python3 -m unittest discover -s tests -v
```

共 **88** 条 unittest。覆盖：多 OXC 解析（按设备类型识别链路、不依赖 linkType；NPU 端口严格
`NPU<n>[-_]<p>` 后缀解析平面号；0/1 起始编号适配）、两 OXC 各建 56 条且不跨平面、
既有业务占用上联（12 条上联中 8 条被 intra 占用 → 只用 4 条空闲建 56 条、既有交叉保留与释放后不丢）、
稀疏/不等平面集合不 zip 且冻结、无效 work pod 关系冻结不误删、重复 AI_SERVER 冻结、
单平面缺上联只冻结该平面、旧版单 OXC 样例兼容、换绑顺序、重复通知零动作、
全局删除范围（含其它保护节点的遗留交叉）、无关端口交叉保留、既有期望交叉不重发、
部分失败后按快照重试、无持久化重启、失败/阻断经 HTTP 502 上报、审计字段契约、
NCE-T 报文 9 字段与错误归因、端口三形态/分页/回查黑洞/越界/多 OCS 隔离。

---

## 样例数据

`examples/` 是**固定样例报文**，随代码一起分发：

| 文件 | 内容 |
|---|---|
| `topology-npu8x7.json` | **新版真实形态样例**：8 个 NPU ×7 端口（NPU1..4→OXC1、NPU5..8→OXC2，端口名 `NPUn-p`）；7 台 L（L1..L7，`planeId` p1..p7）；每 OXC×每 L 12 条上联，其中 8 条被 `intraDeviceLinks` 既有业务交叉占用，剩 4 条空闲 → 保护期望 56 条（每 OXC 28 条） |
| `topology-multi-oxc.json` | **多 OXC 样例**：1 保护超节点（NPU server 16 卡 × 7 端口 + 2 台 OXC）、1 工作超节点（L1..L7，planeId p1..p7）；每台 OXC 到每台 L 8 条平行边，共 112 条上联、112 条保护侧链路 |
| `relations-multi-w1.json` | 多 OXC 样例的关系：NPU server `192.0.2.10` 绑定 `work-sn-01` |
| `topology.json` | 旧版单 OXC 样例（1 台 OCS + 7 平面电交换机）、2 个工作超节点；兼容保留 |
| `relations-w1.json` / `relations-w2.json` | 旧样例的两个工作节点绑定（换绑用） |
| `relations-empty.json` | 空关系（全部释放） |
| `scenario-protection-switch.json` | 旧样例换绑/回切用例（demo 与 `test_scenario` 共用） |
| `demo-audit.jsonl` | 按场景回放留下的完整审计日志（时间戳随运行变化） |

端口名与 `L*` 的 `mgmtIp` 为示例值（真实环境按实际名称/IP）。

---

## 本期边界

- **无持久化数据**：不维护 applied 账本、不写库/文件状态；当前交叉只来自设备快照
  （`query-oxclinks`；`off` 模式为进程内模拟状态，重启清空）。重启后按拓扑+关系+设备快照重新收敛。
- 无鉴权、无限流（内网演示）；不做可靠性队列/主备。
- 删除范围按端口归属：任一端落在「保护超节点相关端口」上的现有交叉且不在全局期望中则删除；
  两端均不在保护相关端口上的交叉永不触碰。数据冲突/缺失（重复 AI_SERVER、设备 IP 重复、
  无效工作节点关系、平面集合不连续对应、缺上联或条数不等）会冻结受影响保护端口并报失败，不误删。
- 期望配对严格按平面：NPU 端口名 `-`（兼容 `_`）后的数字 ↔ 工作交换机 `planeId`
  （1-indexed 统一为 `p1..p7`；连续编号起点差 1 时按自然序一一对应，其它非连续集合只认同号）；
  同平面内任意双射等价，取自然序；跨平面、跨 OXC 绝不配对。
- **既有业务占用**：拓扑 `intraDeviceLinks` 给出的既有交叉（工作超节点自身使用 OXC）若与保护端口
  无关则保留不动，其占用端口不作为保护配对候选；保护配对只用该平面/该 OXC 的空闲上联；
  空闲上联数必须与保护下联数相等，不等则冻结该平面保护端口并报失败。
- 物理可用配对以端口对为单位下发；`30010318` / `30010323` 逐条失败并由接口报告，不静默跳过、不自行换对。
