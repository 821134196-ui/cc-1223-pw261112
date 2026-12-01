"""Report rendering: full JSON payload and a readable Markdown report."""
from __future__ import annotations

from datetime import timedelta

from .billing import reconcile
from .engine import SimResult, TIERS
from .models import COMPONENT_LABELS, Scenario


# --------------------------------------------------------------------------- #
# JSON serialization
# --------------------------------------------------------------------------- #
def _usage_to_dict(u):
    return {
        "stored_gb": round(u.stored_gb, 2),
        "cost": round(u.cost, 4),
        "by_component_gb": {k: round(v, 2)
                            for k, v in u.by_component_gb.items()},
        "by_component_cost": {k: round(v, 2)
                              for k, v in u.by_component_cost.items()},
    }


def result_to_dict(result: SimResult, scenario: Scenario) -> dict:
    days = []
    for d in result.days:
        days.append({
            "day": d.day,
            "date": d.date,
            "ingest_gb": d.ingest_gb,
            "total_cost": d.total_cost,
            "region_capacity_gb": d.region_capacity,
            "region_budgets": d.region_budgets,
            "region_tier_usage": {
                r: {t: _usage_to_dict(d.region_tier_usage[r][t])
                    for t in TIERS}
                for r in scenario.regions},
            "deletions": [e.__dict__ for e in d.deletions],
            "overspends": [o.__dict__ for o in d.overspends],
            "capacity_breaches": d.capacity_breaches,
            "sampled_ids": d.sampled_ids,
        })
    return {
        "strategy": result.strategy,
        "totals": result.totals,
        "lookback": [lb.__dict__ for lb in result.lookback],
        "protected_control": result.protected_control,
        "sample_directory": result.sample_directory,
        "migration_report": result.migration_report,
        "overspends": [o.__dict__ for o in result.overspends],
        "capacity_breaches": result.capacity_breaches,
        "deletions": [e.__dict__ for e in result.deletions],
        "daily": days,
    }


def full_payload(scenario: Scenario, results: dict[str, SimResult]) -> dict:
    recon = {k: reconcile(scenario, r) for k, r in results.items()}
    return {
        "scenario": {
            "name": scenario.name,
            "horizon_days": scenario.horizon_days,
            "start_date": scenario.start_date.isoformat(),
            "regions": scenario.regions,
            "retention_days": scenario.retention_days,
            "tier_rule": scenario.tier_rule.__dict__,
            "sample_fraction": scenario.sample_fraction,
            "quota_changes": [q.__dict__ for q in scenario.quota_changes],
            "billing": scenario.billing.__dict__,
        },
        "strategies": {
            k: result_to_dict(r, scenario) for k, r in results.items()
        },
        "billing_reconciliation": {
            k: _recon_to_dict(v) for k, v in recon.items()
        },
    }


def _recon_to_dict(rec: dict) -> dict:
    out = {k: v for k, v in rec.items() if k != "rows"}
    out["rows"] = [r.__dict__ for r in rec["rows"]]
    return out


# --------------------------------------------------------------------------- #
# Markdown rendering
# --------------------------------------------------------------------------- #
def _d(scenario: Scenario, day) -> str:
    if day is None:
        return "—"
    return (scenario.start_date + timedelta(days=int(day))).isoformat()


def _label(key: str) -> str:
    return COMPONENT_LABELS.get(key, key)


def render_markdown(scenario: Scenario,
                    results: dict[str, SimResult]) -> str:
    recon = {k: reconcile(scenario, r) for k, r in results.items()}
    lines: list[str] = []
    add = lines.append

    add(f"# 日志保留计划报告 — {scenario.name}")
    add("")
    add(f"- 模拟区间：{scenario.start_date} 起 {scenario.horizon_days} 天"
        f"（至 {_d(scenario, scenario.horizon_days - 1)}）")
    add(f"- 地区：{', '.join(scenario.regions)}｜保留期："
        f"{scenario.retention_days} 天")
    add(f"- 分层规则：index < {scenario.tier_rule.index_days} 天 ≤ hot < "
        f"{scenario.tier_rule.index_days + scenario.tier_rule.hot_days} 天 "
        f"≤ archive")
    add(f"- 持久样本比例：{scenario.sample_fraction:.0%}（抽检后永久保留）")
    add("")

    _section_overview(scenario, results, add)
    _section_lookback(scenario, results, add)
    _section_billing(scenario, recon, add)
    _section_overspend(scenario, results, add)
    _section_migration(scenario, results, add)
    _section_sampling(scenario, results, add)
    _section_weekly(scenario, results, add)
    return "\n".join(lines)


def _section_overview(scenario, results, add):
    add("## 1. 策略对比总表（按地区限额 vs 全局调整）")
    add("")
    add("| 指标 | per_region（按地区限额） | global（全局调整） |")
    add("|---|---:|---:|")
    a, b = results["per_region"], results["global"]
    rows = [
        ("预估总成本", a.totals["total_estimated_cost"],
         b.totals["total_estimated_cost"]),
        ("  index 费用", a.totals["tier_cost"]["index"],
         b.totals["tier_cost"]["index"]),
        ("  hot 费用", a.totals["tier_cost"]["hot"],
         b.totals["tier_cost"]["hot"]),
        ("  archive 费用", a.totals["tier_cost"]["archive"],
         b.totals["tier_cost"]["archive"]),
        ("容量挤压删除 (GB)", a.totals["capacity_deleted_gb"],
         b.totals["capacity_deleted_gb"]),
        ("到期删除 (GB)", a.totals["expiry_deleted_gb"],
         b.totals["expiry_deleted_gb"]),
        ("受保护对照记录占用 (GB·天)",
         a.totals["protected_retention_gb_days"],
         b.totals["protected_retention_gb_days"]),
        ("超支天数（地区×层）", a.totals["overspend_days"],
         b.totals["overspend_days"]),
        ("累计超支金额", a.totals["total_excess_cost"],
         b.totals["total_excess_cost"]),
        ("容量硬超限天数", a.totals["breach_days"],
         b.totals["breach_days"]),
    ]
    for name, x, y in rows:
        add(f"| {name} | {x} | {y} |")
    add("")
    add("按费用构成（两种策略输入相同，差异来自删除时点）：")
    add("")
    add("| 构成 | per_region | global |")
    add("|---|---:|---:|")
    keys = sorted(set(a.totals["component_cost"])
                  | set(b.totals["component_cost"]))
    for k in keys:
        add(f"| {_label(k)} | {a.totals['component_cost'].get(k, 0.0)} "
            f"| {b.totals['component_cost'].get(k, 0.0)} |")
    add("")


def _section_lookback(scenario, results, add):
    add("## 2. 实际能回查的区间（仍有在线副本的摄入日）")
    add("")
    add("> 只计普通批次的可查询副本；持久样本与对照记录单列。缺口即被"
        "容量/到期删除覆盖的日期。")
    add("")
    for name, res in results.items():
        add(f"### 策略：{name}")
        add("")
        add("| 地区 | 连续可回查起点 | 最新数据 | 连续天数 | 覆盖/总摄入日 | 缺口天数 |")
        add("|---|---|---|---:|---:|---:|")
        for lb in res.lookback:
            start = _d(scenario, lb.contiguous_from_day)
            latest = _d(scenario, lb.latest_day)
            span = (lb.latest_day - lb.contiguous_from_day + 1
                    if lb.contiguous_from_day is not None else 0)
            add(f"| {lb.region} | {start} | {latest} | {span} "
                f"| {lb.covered_days}/{lb.total_ingest_days} "
                f"| {len(lb.missing_days)} |")
        add("")
        add("完整存活区间（day 序号 → 日期）：")
        for lb in res.lookback:
            pretty = ", ".join(
                f"{_d(scenario, lo)}~{_d(scenario, hi)}"
                for lo, hi in lb.intervals[:8])
            if len(lb.intervals) > 8:
                pretty += f" …（共 {len(lb.intervals)} 段）"
            add(f"- {lb.region}: {pretty or '无存活数据'}")
        add("")


def _section_billing(scenario, recon, add):
    add("## 3. 延迟账单与对账误差")
    add("")
    br = scenario.billing
    add(f"账单周期 {br.cycle_days} 天，延迟 {br.delay_days} 天到达；"
        f"修正系数 "
        + "，".join(f"{r} ×{br.correction[r]}" for r in scenario.regions)
        + "，另收固定费 "
        + "，".join(f"{r} {br.fixed_fee.get(r, 0)}" for r in scenario.regions)
        + "。")
    add("")
    add("| 策略 | 已结算账单 | 预估金额 | 实际金额 | 差额 | 误差%（带符号） | 绝对误差% | 在途预估 |")
    add("|---|---:|---:|---:|---:|---:|---:|---:|")
    for name, rec in recon.items():
        add(f"| {name} | {rec['settled_bills']} "
            f"| {rec['settled_estimated']} | {rec['settled_actual']} "
            f"| {rec['total_delta']} | {rec['signed_error_pct']}% "
            f"| {rec['abs_error_pct']}% | {rec['pending_estimated']} |")
    add("")
    for name, rec in recon.items():
        worst = rec["worst_bill"]
        if worst:
            add(f"- {name}：偏差最大账单 {worst['bill_id']}（"
                f"{worst['region']}，{worst['error_pct']}%，"
                f"差额 {worst['delta']}）；在途账单 {rec['pending_bills']} 张，"
                f"预估 {rec['pending_estimated']}，因延迟尚未可对账。")
    add("")
    add("账单明细（两种策略下底层数据一致，修正规则相同，金额相同）：")
    add("")
    add("| 账单 | 地区 | 周期 | 到达日 | 状态 | 预估 | 实际 | 误差% |")
    add("|---|---|---|---|---|---:|---:|---:|")
    any_rec = next(iter(recon.values()))
    for row in any_rec["rows"]:
        add(f"| {row.bill_id} | {row.region} "
            f"| d{row.cycle_start_day}~d{row.cycle_end_day} "
            f"| d{row.arrival_day}（{_d(scenario, row.arrival_day)}）"
            f" | {row.status} | {row.estimated} | {row.actual} "
            f"| {row.error_pct}% |")
    add("")


def _section_overspend(scenario, results, add):
    add("## 4. 超支原因分析（按归因构成聚合）")
    add("")
    for name, res in results.items():
        add(f"### 策略：{name}")
        add("")
        if not res.overspends:
            add("无超支事件。")
            add("")
            continue
        agg: dict[str, dict] = {}
        for o in res.overspends:
            slot = agg.setdefault(o.reason, {"events": 0,
                                             "excess": 0.0,
                                             "tiers": set()})
            slot["events"] += 1
            slot["excess"] += o.excess
            slot["tiers"].add(o.tier)
        add("| 首要原因 | 事件数 | 涉及层 | 累计超支 |")
        add("|---|---:|---|---:|")
        for reason, slot in sorted(agg.items(),
                                   key=lambda kv: -kv[1]["excess"]):
            add(f"| {_label(reason)} | {slot['events']} "
                f"| {', '.join(sorted(slot['tiers']))} "
                f"| {round(slot['excess'], 2)} |")
        add("")
        add("超支最严重的 8 个事件：")
        add("")
        add("| 日期 | 地区 | 层 | 预算 | 实际 | 超支 | 原因 |")
        add("|---|---|---|---:|---:|---:|---|")
        top = sorted(res.overspends, key=lambda o: -o.excess)[:8]
        for o in top:
            add(f"| {_d(scenario, o.day)} | {o.region} | {o.tier} "
                f"| {o.budget} | {o.actual} | {o.excess} "
                f"| {_label(o.reason)} |")
        add("")


def _section_migration(scenario, results, add):
    add("## 5. 地区迁移与双占空间")
    add("")
    res = next(iter(results.values()))
    add("| 批次 | 源→目标 | 双占窗口 | 双占 (GB·天) | 最终地区 | 状态 |")
    add("|---|---|---|---:|---|---|")
    for m in res.migration_report:
        status_zh = {"completed": "完成", "aborted": "中止（源已删）",
                     "in_progress": "进行中"}[m["status"]]
        add(f"| {m['batch_id']} | {m['src']}→{m['dst']} "
            f"| {_d(scenario, m['window'][0])}~"
            f"{_d(scenario, m['window'][1])} "
            f"| {m['dual_occupancy_gb_days']} "
            f"| {', '.join(m['final_regions']) or '无存活副本'} "
            f"| {status_zh} |")
    add("")
    add("> 窗口内源与目标各持一份可查询副本，两份都计入当日容量与分层"
        "预算；容量挤压时双占副本排在最前删除（中止迁移、保留源）。"
        "「完成」仅表示窗口正常关闭；批次若在窗口结束后才到期或被挤压，"
        "最终地区可能为空或只剩源区。")
    add("")


def _section_sampling(scenario, results, add):
    add("## 6. 抽检、持久样本目录与对照记录保护")
    add("")
    for name, res in results.items():
        add(f"### 策略：{name}")
        add("")
        total_sample_gb = round(
            sum(s["sample_gb"] for s in res.sample_directory), 2)
        add(f"- 持久样本对象：{len(res.sample_directory)} 个，"
            f"共 {total_sample_gb} GB（独立于批次生命周期，永久占用）")
        protected = [c for c in res.protected_control]
        unsampled = [c for c in protected
                     if c["sampled_day"] is None]
        add(f"- 对照记录：共 {len(protected)} 条；截至模拟结束仍未抽检、"
            f"被强制保留 {len(unsampled)} 条"
            + (f"（占用 {round(sum(c['retained_gb'] for c in unsampled), 2)}"
               " GB 单副本）" if unsampled else ""))
        blocked = [e for e in res.deletions if e.protected]
        if blocked:
            add(f"- 到期删除被拦截 {len(blocked)} 次：未经抽检的对照记录"
                "不允许删除，防止该类故障无法追查；对应占用计入"
                "「受保护对照记录」费用与容量。")
            add("")
            add("| 拦截日期 | 批次 | 地区 | 大小 GB |")
            add("|---|---|---|---:|")
            for e in blocked[:10]:
                add(f"| {_d(scenario, e.day)} | {e.batch_id} "
                    f"| {e.region} | {round(e.size_gb, 2)} |")
            if len(blocked) > 10:
                add(f"| … | 其余 {len(blocked) - 10} 次 | | |")
        add("")


def _section_weekly(scenario, results, add):
    add("## 7. 每周检查点（存储 GB / 当日费用 / 超支标记）")
    add("")
    for name, res in results.items():
        add(f"### 策略：{name}")
        add("")
        add("| 日期 | r-a 存储GB | r-b 存储GB | 当日费用 | 超支 | 硬超限 |")
        add("|---|---:|---:|---:|---:|---:|")
        for d in res.days:
            if d.day % 7 != 0 and d.day != res.horizon_days - 1:
                continue
            stored = {r: round(
                sum(d.region_tier_usage[r][t].stored_gb for t in TIERS), 1)
                for r in scenario.regions}
            add(f"| {d.date} | {stored['r-a']} | {stored['r-b']} "
                f"| {d.total_cost} | {len(d.overspends)} "
                f"| {len(d.capacity_breaches)} |")
        add("")
