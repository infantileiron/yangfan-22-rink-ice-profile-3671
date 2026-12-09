#!/usr/bin/env python3
"""高点占比交接功能的端到端验收与性能/内存自测。

用法（在 backend/ 目录下）：
    python3 scripts/verify_highpoints.py

验收口径（与任务书一致）：
  1. 三种处置区间场景的全场结论正确（历史校准预测模式，多种子）；
  2. 原始读数计数口径相对全格闭场复测系统性偏高，抽样还原 + 校准显著缩差；
  3. 无分区列时纯格距推断权重可用；
  4. 证据不足闸门不放行；
  5. 4,800 行批次单次分析 <= 1.5s、峰值 RSS < 256 MiB；
  6. 重试/晚到同格不重复计入，已签发快照不可改写、结果不跳变；
  7. 用闭场复测闭环校准后，三区间 × 多种子逐带偏差全部 <= 3 个百分点。

退出码 0 表示全部硬性检查通过。
"""

from __future__ import annotations

import json
import resource
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "tests"))

from src.business.highpoints import (  # noqa: E402
    DECISION_HANDOVER,
    DECISION_SECOND_PASS,
    DECISION_SUPPLEMENT,
    HandoverLedger,
    analyze_highpoints,
    compare_reports,
    canonical_hash,
)
import highpoint_fixtures as fx  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        FAILURES.append(f"{name}: {detail}")


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


SCENARIO_EXPECTED = {
    "second_pass": DECISION_SECOND_PASS,
    "shift_handover": DECISION_HANDOVER,
    "supplement": DECISION_SUPPLEMENT,
}
SEEDS = (2026, 77, 31337)


def main() -> int:
    history = fx.generate_history()

    section("1. 三区间场景：三轮历史校准的当晚预测（多种子）")
    history_devs: list[float] = []
    for scenario, target in fx.scenario_targets().items():
        expected = SCENARIO_EXPECTED[scenario]
        for seed in SEEDS:
            fixture = fx.generate_field(seed, target_ratio=target)
            t0 = time.perf_counter()
            report = analyze_highpoints(
                fixture.routine, remeasure=fixture.remeasure,
                history=history, high_mm=fx.HIGH_MM)
            elapsed = (time.perf_counter() - t0) * 1000
            devs = {s["strip"]: s["deviation_pp"] for s in report["strips"]}
            max_dev = max(d for d in devs.values() if d is not None)
            history_devs.extend(d for d in devs.values() if d is not None)
            check(
                f"[历史预测] {scenario} seed={seed} 结论={report['decision']}",
                report["decision"] == expected,
                f"field={report['field']['ratio']:.3f} truth_mean={sum(fixture.truth_ratios.values())/3:.3f} "
                f"max_dev={max_dev:.2f}pp elapsed={elapsed:.1f}ms",
            )
            print("    dev_pp=" + json.dumps(devs, ensure_ascii=False))
    mean_dev = sum(history_devs) / len(history_devs)
    check("[历史预测] 27 个条带误差均值 < 2.0pp、最大 <= 4.0pp",
          mean_dev < 2.0 and max(history_devs) <= 4.0,
          f"mean={mean_dev:.2f} max={max(history_devs):.2f}")

    section("2. 偏差来源：原始读数计数 vs 抽样还原 vs 校准")
    bias_samples = []
    for target in (0.14, 0.27, 0.43):
        for seed in range(1, 13):
            fixture = fx.generate_field(seed + 9000, target_ratio=target)
            report = analyze_highpoints(fixture.routine, remeasure=fixture.remeasure,
                                       high_mm=fx.HIGH_MM)
            naive_field = sum(s["naive_ratio"] for s in report["strips"]) / 3
            ref_field = sum(s["reference_ratio"] for s in report["strips"]) / 3
            bias_samples.append((naive_field - ref_field) * 100)
    check("原始读数口径在全场层面平均高出闭场复测 >= 4pp（“高出一截”）",
          sum(bias_samples) / len(bias_samples) >= 4.0,
          f"mean_naive_minus_ref={sum(bias_samples)/len(bias_samples):.2f}pp "
          f"min={min(bias_samples):.2f} max={max(bias_samples):.2f}")

    fixture = fx.generate_field(2026, target_ratio=0.43)
    raw = analyze_highpoints(fixture.routine, remeasure=fixture.remeasure, high_mm=fx.HIGH_MM)
    calibrated = analyze_highpoints(fixture.routine, remeasure=fixture.remeasure,
                                    history=history, high_mm=fx.HIGH_MM)
    naive_sum = sum(abs(s["naive_ratio"] - s["reference_ratio"]) for s in raw["strips"]) * 100
    design_sum = sum(abs(s["design_ratio"] - s["reference_ratio"]) for s in raw["strips"]) * 100
    cal_sum = sum(s["deviation_pp"] for s in calibrated["strips"])
    print(f"    单场偏差合计 pp：naive={naive_sum:.2f}  design={design_sum:.2f}  history_cal={cal_sum:.2f}")
    check("抽样权重还原优于原始读数计数", design_sum < naive_sum)
    check("历史校准进一步缩差", cal_sum < design_sum)

    section("3. 无分区列：纯格距推断权重")
    history_cadence = fx.generate_history(include_zone=False)
    fixture_c = fx.generate_field(909, target_ratio=0.30, include_zone=False)
    report_c = analyze_highpoints(fixture_c.routine, remeasure=fixture_c.remeasure,
                                  history=history_cadence, high_mm=fx.HIGH_MM)
    devs_c = [s["deviation_pp"] for s in report_c["strips"]]
    check("格距推断 + 同构历史校准误差可控（最大 <= 6pp）", max(devs_c) <= 6.0,
          f"dev_pp={[round(d, 2) for d in devs_c]}")
    report_cr = analyze_highpoints(fixture_c.routine, remeasure=fixture_c.remeasure,
                                   reconcile_with_remeasure=True, high_mm=fx.HIGH_MM)
    devs_cr = [s["deviation_pp"] for s in report_cr["strips"]]
    check("格距推断 + 闭场对账逐带 <= 3pp", max(devs_cr) <= 3.0 + 1e-9,
          f"dev_pp={[round(d, 3) for d in devs_cr]}")

    section("4. 证据不足闸门（每带仅 5 格的稀疏表不得放行）")
    sparse_rows = []
    for strip in fx.STRIPS:
        for cell in range(1, 6):
            sparse_rows.append({
                "sample_id": f"SP-{fx.STRIP_CODES[strip]}{cell}", "strip": strip, "cell": cell,
                "delta_mm": 0.2 + 0.05 * cell, "repeat_mm": 0.22 + 0.05 * cell,
                "zone": "直道" if cell >= 3 else "板边",
            })
    sparse_report = analyze_highpoints(sparse_rows, high_mm=fx.HIGH_MM)
    check("覆盖不足时结论为 insufficient_evidence",
          sparse_report["decision"] == "insufficient_evidence",
          f"decision={sparse_report['decision']} reasons={sparse_report['field']['evidence_reasons']}")

    section("5. 4,800 行批次性能与内存")
    perf_rows = fx.generate_perf_rows(4800)
    check("性能夹具恰好 4,800 行", len(perf_rows) == 4800, f"rows={len(perf_rows)}")
    t0 = time.perf_counter()
    perf_report = analyze_highpoints(perf_rows, high_mm=fx.HIGH_MM)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    check("4,800 行单次分析 <= 1.5s", elapsed_ms <= 1500, f"elapsed={elapsed_ms:.1f}ms")
    check("性能报告 JSON 可严格序列化",
          bool(json.dumps(perf_report, ensure_ascii=False, allow_nan=False)))
    peak_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"    本进程峰值 RSS ≈ {peak_mib:.1f} MiB（独立子进程口径见 pytest 内存用例）")
    check("进程峰值内存 < 256 MiB", peak_mib < 256, f"peak_rss={peak_mib:.1f} MiB")

    section("6. 晚到补测 / 同批重试：去重、快照不可变、结论不跳变")
    ledger = HandoverLedger(name="verify")
    first = fx.generate_field(4242, target_ratio=0.27)
    first_batch = [r for r in first.routine if r["cell"] <= 40]
    stats1 = ledger.ingest(first_batch, batch_id="B1")
    snap1 = ledger.issue("ISSUE-1", high_mm=fx.HIGH_MM)
    hash1 = snap1["content_hash"]

    retry_stats = ledger.ingest(first_batch, batch_id="B1-retry")
    check("同批重试记录全部识别为重复", retry_stats["duplicate_records"] == len(first_batch),
          f"duplicates={retry_stats['duplicate_records']} received={retry_stats['received']}")
    check("重试后格点总数不变", ledger.cell_count == stats1["cell_total"],
          f"cells={ledger.cell_count}")
    check("已签发快照内容与哈希不被重试改写",
          ledger.get_issue("ISSUE-1")["content_hash"] == hash1)

    late_batch = [r for r in first.routine if r["cell"] > 40]
    late_stats = ledger.ingest(late_batch, batch_id="B2-late")
    expected_cells = len({(r["strip"], r["cell"]) for r in first.routine})
    check("晚到补测带来新格点且同格不重复",
          late_stats["new_cells"] > 0 and ledger.cell_count == expected_cells,
          f"new={late_stats['new_cells']} total={ledger.cell_count} expected={expected_cells}")
    snap2 = ledger.issue("ISSUE-2", high_mm=fx.HIGH_MM)
    diff = compare_reports(snap1["report"], snap2["report"])
    check("旧快照仍可原样读取（未被晚到记录改写）",
          ledger.get_issue("ISSUE-1")["content_hash"] == hash1)
    one_shot = analyze_highpoints(first.routine, high_mm=fx.HIGH_MM)
    check("新版本与一次性全量分析一致（无重复计数）",
          abs(snap2["report"]["field"]["ratio"] - one_shot["field"]["ratio"]) < 1e-9)
    print(f"    版本变化：field {snap1['report']['field']['ratio']:.4f} -> "
          f"{snap2['report']['field']['ratio']:.4f} ({diff['field_delta_pp']:+.2f}pp)，"
          f"结论 {snap1['report']['decision']} -> {snap2['report']['decision']}")
    late_retry = ledger.ingest(late_batch, batch_id="B2-late-retry")
    check("晚到补测的重试同样不重复计入",
          late_retry["duplicate_records"] == len(late_batch) and ledger.cell_count == expected_cells)
    snap3 = ledger.issue("ISSUE-3", high_mm=fx.HIGH_MM)
    check("补测重试后再签发的报告与 ISSUE-2 逐字节一致（结果不跳变）",
          canonical_hash(snap3["report"]) == snap2["content_hash"])

    section("7. 硬性验收：闭场复测闭环校准后逐带偏差 <= 3 个百分点")
    hard_failures = []
    for scenario, target in fx.scenario_targets().items():
        expected = SCENARIO_EXPECTED[scenario]
        for seed in SEEDS:
            fixture = fx.generate_field(seed, target_ratio=target)
            report = analyze_highpoints(
                fixture.routine, remeasure=fixture.remeasure,
                reconcile_with_remeasure=True, high_mm=fx.HIGH_MM)
            devs = {s["strip"]: s["deviation_pp"] for s in report["strips"]}
            max_dev = max(devs.values())
            ok = max_dev <= 3.0 + 1e-9 and report["decision"] == expected
            check(f"[3pp] {scenario} seed={seed} decision={report['decision']} max_dev={max_dev:.2f}pp",
                  ok, json.dumps(devs, ensure_ascii=False))
            if not ok:
                hard_failures.append((scenario, seed, devs, report["decision"]))
    check("9 个场景-种子组合全部满足逐带 <=3pp 且结论正确", not hard_failures)

    section("总结")
    print(f"检查项 {CHECKS}，失败 {len(FAILURES)}")
    if FAILURES:
        print("\n失败项：")
        for item in FAILURES:
            print(" -", item)
        return 1
    print("全部硬性指标通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
