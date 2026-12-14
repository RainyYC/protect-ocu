# OCU 保护交叉收敛（演示实现）

把「全量保护关系」收敛成 OCS 内正确的交叉：**每平面 8 对，先删后建，只删自己建过的**。
演示模式不连 NCE-T，把每一条增/删交叉按固定字段写进审计日志，供上级审查。

方案与全部假设见 **[DESIGN.md](DESIGN.md)**。

---

## 30 秒演示

```bash
cd protect-ocu
python3 -m ocu demo
```

demo 直接回放 `examples/scenario-protection-switch.json`（同一保护节点换工作节点）：

拓扑先到（不动作）→ 绑 `work-sn-01`（建 56）→ 换 `work-sn-02`（删 56、建 56）
→ 重发 `work-sn-02`（零动作）→ 回切 `work-sn-01`（删 56、建 56）→ 清空关系（删 56）。
每行都是 JSON，可直接审查；同一份场景文件也被 `tests/test_scenario.py` 使用。

> 零第三方依赖，Python 3.10+。

---

## 起服务

```bash
cd protect-ocu
python3 -m ocu serve --host 127.0.0.1 --port 8080 --ncet off --audit-log audit.jsonl
```

另开终端，按北向报文原有格式依次投递：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/v1/topology \
  --data-binary @examples/topology.json

curl -sS -X POST http://127.0.0.1:8080/api/v1/relations \
  --data-binary @examples/relations-w1.json

curl -sS http://127.0.0.1:8080/api/v1/state
```

换绑 / 释放：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/v1/relations \
  --data-binary @examples/relations-w2.json      # 删旧 56、建新 56
curl -sS -X POST http://127.0.0.1:8080/api/v1/relations \
  --data-binary @examples/relations-empty.json   # 删 56
```

接口：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/topology` | 接口一（全量逻辑拓扑），**保证先到** |
| POST | `/api/v1/relations` | 接口二（全量保护关系），到达后才开始收敛 |
| GET | `/api/v1/state` | 当前 applied 账本 / 批次 / 模式 |
| GET | `/healthz` | 存活 |

报文不合法返回 `400`；路径不存在 `404`。

---

## 开关：`--ncet off | on`

| 模式 | 行为 |
|---|---|
| `off`（默认，演示） | **不发起任何 NCE-T 调用**，每条交叉操作只写审计日志 |
| `on` | 解析 UUID 后调用 `config-oxclinks`，**下发后回查**才算成功；重启先把已存在的期望端口对补进账本 |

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
- 越界变化整批失败；重启用快照给已存在的期望端口对补账。
- 错误码：`30010318` RESTCONF 端口对不可用；`30010323` 插损过大（物理不可用）。
- 审计 `cross_op` 带 `verified`，失败时带 `errorCode`。

---

## 怎么审查日志

每行一个 JSON 事件，一行一条交叉：

```json
{"ts":"2026-12-08T14:28:08.333+08:00","event":"cross_op","batch":3,"mode":"log",
 "action":"DELETE","status":"ok","ocsIp":"192.0.2.10","backupSuperPod":"backup-sn-01",
 "workSuperPod":"work-sn-01","plane":"p1","pair":"1/8",
 "downPort":"1-1(ODU)","upPort":"2-1(ODU)",
 "reason":"target-changed work-sn-01->work-sn-02"}
```

汇总行：

```json
{"ts":"...","event":"reconcile","batch":3,"trigger":"relations","mode":"log",
 "desiredCrosses":56,"deletePlanned":56,"deleteOk":56,"deleteFailed":0,
 "createPlanned":56,"createOk":56,"createFailed":0,"adopted":0,
 "appliedCrosses":56,"issues":0}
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

也可用 Python 打印成表（无需 jq）：

```bash
python3 - <<'PY'
import json
for line in open('audit.jsonl'):
    r = json.loads(line)
    if r['event'] == 'cross_op':
        print(r['batch'], r['action'], r['plane'], r['pair'],
              r['downPort'], '<->', r['upPort'], r['reason'])
PY
```

审查时可以核对三件事：**数量**（7 平面 × 8 = 56）、**端口对**（同平面、下行/上联各一端）、
**顺序**（换绑时先 DELETE 后 CREATE）。

---

## 测试

```bash
cd protect-ocu
python3 -m unittest discover -s tests -v
```

覆盖：平面/端口索引与自然序、0/1 关系与冲突、每平面 8 对、换绑顺序、重复通知零动作、
部分失败后的账本、日志字段契约、NCE-T 报文 9 字段与错误归因、HTTP 端到端；
另含：无网元清单的设备发现、端口三形态/分页、回查黑洞、幂等、越界、30010323、
多 OCS 隔离、重启补账。

---

## 样例数据

`examples/` 是**固定样例报文**，随代码一起分发，不提供运行时生成：

| 文件 | 内容 |
|---|---|
| `topology.json` | 1 个保护超节点（1 台 OCS + 7 平面交换机）、2 个工作超节点，每平面 8 条下联 + 8 条上联 |
| `relations-w1.json` | 两个在用备份节点都绑定 `work-sn-01` |
| `relations-w2.json` | 两个在用备份节点都绑定 `work-sn-02`（换绑用） |
| `relations-empty.json` | 空关系（全部释放） |
| `scenario-protection-switch.json` | 换绑/回切用例：步骤、载荷、期望条数、期望上下联前缀 |
| `demo-audit.jsonl` | 按场景回放留下的完整审计日志（时间戳随运行变化） |

端口命名仅作演示（真实环境按实际端口号）。

---

## 本期边界

- applied 账本在内存：**重启即丢**，不做持久化/重试队列/主备（需求明确不做可靠性）；
- 无鉴权、无限流（内网演示）；
- 换绑不切换物理链路：新目标的上联已预铺并在拓扑里，旧目标的上联仍在；断开靠删交叉；
- 端口名按「唯一数据源」直接使用，不做名称映射；
- 物理可用配对需要上游给「已连纤验证的端口对」；当前北向只给端口集合，
  遇到 `30010323` 会逐对失败并上报，不静默跳过、不自行换对。
