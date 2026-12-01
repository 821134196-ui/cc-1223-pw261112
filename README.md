# retplan — 日志保留计划工具

对日志在 **index / hot / archive** 三层存储上的保留、跨地区迁移、抽检与
账单进行按日模拟，用同一情景对比两种配额策略：

- `per_region`：每个地区独立的容量上限与分层日预算，删除只在本地区内排序；
- `global`：各地区配额池化，删除在全局排序（迁移双占副本优先），地区物理
  上限被穿透时只记录硬超限、不强删。

纯 Python 标准库实现，无第三方依赖。

## 快速开始

```bash
# 内置 90 天双地区确定性演示场景，同时跑两种策略
python3 -m retplan run --demo --outdir out/
# 产出 out/report.md（人读）与 out/report.json（完整机器可读结果）

# 导出演示场景的 JSON 定义作为自定义模板
python3 -m retplan dump-demo --out my_plan.json
python3 -m retplan run --scenario my_plan.json --outdir out/

# 测试
python3 -m unittest discover -s tests -v
```

## 建模语义

### 1. 分层与每日预算
批次按「日龄」自动降级：`index < index_days ≤ hot <
index_days+hot_days ≤ archive`。每个地区的每一层有独立日预算（价格按
GB·天计），超支按地区×层（全局策略下为 `*`×层）逐条记录，并按费用构成
归因：常规副本 / 迁移双占副本 / 受保护对照记录 / 持久样本目录。

### 2. 地区迁移与双占空间
迁移在窗口期内**源区与目标区各持一份可查询副本**，两份同时计入当日容量
和分层预算（双占 GB·天在迁移报告中单列）。窗口正常关闭后源副本离开；
若源批次在窗口开启前/窗口内已被删除，迁移标记为 `aborted`。容量挤压时
双占副本排在删除队列最前面——即优先中止迁移、保住源数据。

### 3. 对照记录保护与持久样本目录
- `control: true` 的对照批次在**抽检之前受保护**：到期删除和容量挤压都
  不能删，每次拦截都进删除台账（`protected: true`）；若因此穿透容量上限，
  记录为硬超限事件并注明阻塞原因。这样一类故障始终有对照样本可追查。
- 抽检（sampling 规则）通过后，在该批次所在地区的**持久样本目录**留下
  永久归档副本（大小 = 批次大小 × `sample_fraction`），独立于原批次生命
  周期，任何删除流程都不会触碰它；原批次之后可按正常保留期到期删除。
- 抽检冻结期（演示中第 27–55 天不安排抽检）会让跨过保留期的对照记录被
  强制保留，其占用单独计入「受保护对照记录」费用。

### 4. 延迟账单与对账
模拟中的费用是**当日预估**。真实账单按 `cycle_days` 周期出账、延迟
`delay_days` 天到达，并带每地区修正系数与固定费：
`actual = estimated × correction + fixed_fee`。到达日超出模拟区间的账单
标记 `pending`（在途，不可对账）。对账输出已结算账单的预估/实际差额、
带符号与绝对误差百分比、最差账单。

### 5. 可回查区间
每个地区输出仍有在线（非永久样本）副本的摄入日：连续可回查起点、完整
存活区间列表、覆盖天数与缺口天数。缺口即被到期删除或容量挤压覆盖、
无法再回查的日期。

## 输出

- `report.md`：7 节中文报告——策略对比总表、可回查区间、延迟账单对账、
  超支原因聚合、迁移双占、抽检与对照保护、每周检查点。
- `report.json`：完整逐日记账（分层/构成的 GB 与费用、删除、超支、
  硬超限）、末态台账与对账明细，可直接喂给下游分析。

## 场景 JSON schema

```json
{
  "name": "my-plan",
  "horizon_days": 90,
  "start_date": "2026-09-01",
  "regions": ["r-a", "r-b"],
  "tier_rule": {"index_days": 3, "hot_days": 12},
  "retention_days": 45,
  "sample_fraction": 0.25,
  "pricing": {
    "r-a": {"index": 0.08, "hot": 0.04, "archive": 0.012},
    "r-b": {"index": 0.06, "hot": 0.03, "archive": 0.009}
  },
  "ingest": [
    {"day": 0, "region": "r-a", "size_gb": 600.0,
     "control": false, "batch_id": null}
  ],
  "migrations": [
    {"batch_id": "r-a-d020-00", "src_region": "r-a",
     "dst_region": "r-b", "start_day": 20, "duration_days": 12}
  ],
  "quota_changes": [
    {"day": 0, "region": "r-a", "capacity_gb": 42000.0,
     "tier_budgets": {"index": 170.0, "hot": 330.0, "archive": 260.0}},
    {"day": 50, "region": "r-b", "capacity_gb": 28000.0,
     "tier_budgets": {"index": 90.0, "hot": 165.0, "archive": 120.0}}
  ],
  "sampling": [
    {"day": 5, "region": "*", "max_age_days": 14, "rate": 0.5}
  ],
  "billing": {
    "cycle_days": 30, "delay_days": 10,
    "correction": {"r-a": 1.08, "r-b": 0.96},
    "fixed_fee": {"r-a": 5.0, "r-b": 3.0}
  }
}
```

每个地区必须有一条 `day: 0` 的 `quota_changes`；后续条目即为配额变化
（容量与分层预算同时生效，取不晚于当日的最后一条）。加载时会校验区间、
地区引用、价格完整性与账单参数。

## 代码结构

| 文件 | 职责 |
|---|---|
| `retplan/models.py` | 输入数据结构与分层规则 |
| `retplan/engine.py` | 按日模拟：摄入、抽检、迁移、到期/容量删除、预算核算、回查区间 |
| `retplan/billing.py` | 延迟账单合成与预估/实际对账 |
| `retplan/scenario.py` | 内置演示场景、JSON 加载与校验 |
| `retplan/report.py` | Markdown 渲染与 JSON 序列化 |
| `retplan/cli.py` | 命令行入口 |
| `tests/test_engine.py` | 12 个单元测试（保护不变量、迁移双占、策略差异、账单、往返） |
