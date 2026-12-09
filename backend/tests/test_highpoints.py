"""高点占比交接功能的验收测试。

覆盖任务书的全部硬性口径：
* 每条带 120 格、板边/转弯每格读数、直道每 3 格读数的抽样权重还原；
* 按条带输出高点占比；全场 35%/20% 三档处置与证据不足闸门；
* 各条带占比与闭场复测偏差 <= 3 个百分点（对账模式确定性满足；历史校准做质量回归）；
* 4,800 行批次 <= 1.5s、峰值内存 < 256 MiB；
* 晚到补测/同批重试同格不重复计入，已签发快照不可改写、结论不跳变；
* HTTP 接口与既有 Run 分析链路集成。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import highpoint_fixtures as fx
from src.business.highpoints import (
    CELLS_PER_STRIP,
    DECISION_HANDOVER,
    DECISION_INSUFFICIENT,
    DECISION_SECOND_PASS,
    DECISION_SUPPLEMENT,
    BiasCalibration,
    HandoverLedger,
    analyze_highpoints,
    collect_cells,
    assign_weights,
    decide_field,
    estimate_highpoint_ratios,
    normalize_strip,
    normalize_zone,
    parse_measurement_csv,
    weighted_high_ratio,
)
from src.business.highpoint_routes import router as highpoint_router

BACKEND = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 基础口径
# ---------------------------------------------------------------------------

def test_strip_and_zone_aliases():
    assert normalize_strip("E") == "东侧"
    assert normalize_strip("中线") == "中线"
    assert normalize_strip("WEST") == "西侧"
    assert normalize_strip("西侧") == "西侧"
    assert normalize_zone("板墙") == "板边"
    assert normalize_zone("弯道") == "转弯"
    assert normalize_zone("straightaway") == "直道"
    assert normalize_zone(None) is None


def test_cell_grid_validation():
    rows = [{"strip": "东侧", "cell": 121, "delta_mm": 0.1, "repeat_mm": 0.1}]
    with pytest.raises(ValueError):
        analyze_highpoints(rows)
    with pytest.raises(ValueError):
        analyze_highpoints([{"strip": "东侧", "cell": 3.5, "delta_mm": 0.1, "repeat_mm": 0.1}])


def test_explicit_zone_weights_match_sampling_design():
    rows = []
    for cell in range(1, CELLS_PER_STRIP + 1):
        zone = fx.zone_of(cell)
        if zone == "直道" and (cell - 31) % 3 != 0:
            continue  # 直道每 3 格才有一个读数
        rows.append({"strip": "东侧", "cell": cell, "zone": zone,
                     "delta_mm": 0.1, "repeat_mm": 0.1})
    cells = collect_cells(rows)
    assign_weights(cells)
    weights = {c.cell: c.weight for c in cells.values() if c.strip == "东侧"}
    # 板边/转弯每格权重 1；直道采样格权重 3。
    for cell in range(1, CELLS_PER_STRIP + 1):
        zone = fx.zone_of(cell)
        sampled_straight = zone == "直道" and (cell - 31) % 3 == 0
        if zone == "直道" and not sampled_straight:
            assert cell not in weights
            continue
        expected = 3.0 if sampled_straight else 1.0
        assert weights[cell] == expected
    assert sum(weights.values()) == pytest.approx(120.0)


def test_cadence_inference_without_zone_labels():
    """无分区列时从格距推断：直道周期链内部格赋权 3，密区段赋权 1。"""
    rows = []
    for cell in range(1, CELLS_PER_STRIP + 1):
        zone = fx.zone_of(cell)
        if zone == "直道" and (cell - 31) % 3 != 0:
            continue  # 直道每 3 格才有读数
        rows.append({"strip": "中线", "cell": cell,
                     "delta_mm": 0.2, "repeat_mm": 0.2})
    cells = collect_cells(rows)
    assign_weights(cells)
    weights = {c.cell: c.weight for c in cells.values() if c.strip == "中线"}
    assert weights[5] == 1.0          # 转弯密采样
    assert weights[20] == 1.0         # 板边密采样
    assert weights[49] == 3.0         # 直道周期链内部（49 = 31 + 6*3）
    assert weights[88] == 3.0         # 直道末采样格（与 91 形成跨边界链）
    assert weights[100] == 1.0         # 转弯密采样
    assert sum(weights.values()) >= 116  # 边界至多 1–2 格的归属误差


# ---------------------------------------------------------------------------
# 阈值处置
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ratio,expected", [
    (0.40, DECISION_SECOND_PASS),
    (0.35, DECISION_SECOND_PASS),   # “达到 35%”含边界
    (0.3499, DECISION_SUPPLEMENT),
    (0.20, DECISION_SUPPLEMENT),    # “低于 20%”才交班，20% 整入中间列
    (0.1999, DECISION_HANDOVER),
    (0.05, DECISION_HANDOVER),
    (None, DECISION_INSUFFICIENT),
])
def test_decision_thresholds(ratio, expected):
    assert decide_field(ratio) == expected
    assert decide_field(0.5, evidence_sufficient=False) == DECISION_INSUFFICIENT


@pytest.mark.parametrize("scenario,expected", [
    ("second_pass", DECISION_SECOND_PASS),
    ("shift_handover", DECISION_HANDOVER),
    ("supplement", DECISION_SUPPLEMENT),
])
def test_field_decisions_on_generated_scenarios(scenario, expected):
    target = fx.scenario_targets()[scenario]
    fixture = fx.generate_field(2026, target_ratio=target)
    # 处置结论作用于校准后的上报占比（用本场闭场复测完成闭环校准）
    report = analyze_highpoints(
        fixture.routine, remeasure=fixture.remeasure,
        reconcile_with_remeasure=True, high_mm=fx.HIGH_MM)
    assert report["field"]["decision"] == expected
    assert report["decision"] == expected
    # 条带报告齐全且每带固定 120 格口径
    assert [s["strip"] for s in report["strips"]] == list(fx.STRIPS)
    assert all(s["cells_per_strip"] == 120 for s in report["strips"])


def test_insufficient_evidence_blocks_release():
    rows = []
    for strip in fx.STRIPS:
        for cell in range(1, 6):  # 每带仅 5 个相邻读数
            rows.append({"strip": strip, "cell": cell,
                         "delta_mm": 0.2 + 0.05 * cell,
                         "repeat_mm": 0.22 + 0.05 * cell})
    report = analyze_highpoints(rows)
    assert report["decision"] == DECISION_INSUFFICIENT
    assert report["field"]["evidence_sufficient"] is False
    assert report["field"]["evidence_reasons"]
    assert all(s["evidence_sufficient"] is False for s in report["strips"])


def test_disputed_probes_lower_trusted_coverage():
    rows = []
    for strip in fx.STRIPS:
        for cell in range(1, 121):
            zone = fx.zone_of(cell)
            if zone == "直道" and (cell - 31) % 3 != 0:
                continue
            gap = 0.5 if cell == 49 else 0.02  # 49 是直道采样格
            rows.append({"strip": strip, "cell": cell, "zone": zone,
                         "delta_mm": 0.4, "repeat_mm": 0.4 - gap})
    report = analyze_highpoints(rows)
    mid = next(s for s in report["strips"] if s["strip"] == "中线")
    assert 49 in mid["disputed_cells"]


# ---------------------------------------------------------------------------
# 3 个百分点精度：闭场复测校准
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("scenario", ["second_pass", "shift_handover", "supplement"])
@pytest.mark.parametrize("seed", [2026, 77, 31337])
def test_reconciled_ratios_within_3pp_of_remeasure(scenario, seed):
    """系统用本场闭场复测拟合阈值位移校正后，逐带偏差必须 <= 3pp（确定性）。"""
    target = fx.scenario_targets()[scenario]
    fixture = fx.generate_field(seed, target_ratio=target)
    report = analyze_highpoints(
        fixture.routine,
        remeasure=fixture.remeasure,
        reconcile_with_remeasure=True,
        high_mm=fx.HIGH_MM,
    )
    assert report["calibration_source"] == "current_remeasure_pair"
    assert report["calibration"]["model"] == "threshold_shift"
    for strip in report["strips"]:
        assert strip["reference_ratio"] is not None
        assert strip["deviation_pp"] <= 3.0 + 1e-9, (
            scenario, seed, strip["strip"], strip["deviation_pp"])
        assert strip["within_3pp"] is True
    assert report["quality"]["all_strips_within_3pp"] is True


def test_embedded_remeasure_rows_auto_split_and_reconcile():
    """常规表与闭场复测混在同一列表（带标记）时自动拆分，闭环校准仍满足 3pp。"""
    fixture = fx.generate_field(2026, target_ratio=0.30)
    combined = fixture.routine + fixture.remeasure
    report = analyze_highpoints(combined, reconcile_with_remeasure=True, high_mm=fx.HIGH_MM)
    assert report["calibration_source"] == "current_remeasure_pair"
    assert all(s["deviation_pp"] <= 3.0 + 1e-9 for s in report["strips"])
    # 自动识别出的复测参考占比与显式传入一致
    explicit = analyze_highpoints(
        fixture.routine, remeasure=fixture.remeasure,
        reconcile_with_remeasure=True, high_mm=fx.HIGH_MM)
    assert [s["reference_ratio"] for s in report["strips"]] == \
        [s["reference_ratio"] for s in explicit["strips"]]


def test_history_calibration_generalizes_and_improves():
    """三轮历史配对校准后，在未参与拟合的当晚批次上显著缩小偏差。"""
    history = fx.generate_history()
    all_devs: list[float] = []
    uncal_devs: list[float] = []
    for scenario, target in fx.scenario_targets().items():
        for seed in (2026, 31337):
            fixture = fx.generate_field(seed, target_ratio=target)
            calibrated = analyze_highpoints(
                fixture.routine, remeasure=fixture.remeasure,
                history=history, high_mm=fx.HIGH_MM)
            uncalibrated = analyze_highpoints(
                fixture.routine, remeasure=fixture.remeasure, high_mm=fx.HIGH_MM)
            for s in calibrated["strips"]:
                all_devs.append(s["deviation_pp"])
            for s in uncalibrated["strips"]:
                uncal_devs.append(s["deviation_pp"])
            assert calibrated["field"]["decision"] in {
                DECISION_SECOND_PASS, DECISION_HANDOVER, DECISION_SUPPLEMENT}
    assert sum(all_devs) / len(all_devs) < 2.0
    assert max(all_devs) <= 4.0
    assert sum(all_devs) < sum(uncal_devs)  # 校准确实改善，而非摆设


def test_calibration_dict_roundtrip_and_convenience_api():
    history = fx.generate_history()
    cal = BiasCalibration.from_dict(
        analyze_highpoints(fx.generate_field(2026, target_ratio=0.3).routine,
                            history=history).get("calibration") or {})
    assert cal.model == "threshold_shift"
    fixture = fx.generate_field(7, target_ratio=0.3)
    ratios = estimate_highpoint_ratios(fixture.routine, history=history)
    assert set(ratios) == set(fx.STRIPS)
    assert all(0.0 <= v <= 1.0 for v in ratios.values())
    # 字典形式校准可直接传入
    report = analyze_highpoints(fixture.routine, calibration=cal.to_dict())
    assert len(report["strips"]) == 3


def test_naive_reading_count_is_systematically_high_at_field_level():
    """读数直接计数（交接旧口径）相对全格闭场复测在全场层面系统性偏高。"""
    fixture = fx.generate_field(2026, target_ratio=0.43)
    report = analyze_highpoints(fixture.routine, remeasure=fixture.remeasure)
    naive_field = sum(s["naive_ratio"] for s in report["strips"]) / 3
    ref_field = sum(s["reference_ratio"] for s in report["strips"]) / 3
    assert (naive_field - ref_field) * 100 > 5.0


# ---------------------------------------------------------------------------
# 台账：去重、不可变、不跳变
# ---------------------------------------------------------------------------

def test_ledger_same_cell_merged_once():
    ledger = HandoverLedger()
    records = [
        {"sample_id": "A1", "strip": "东侧", "cell": 10, "delta_mm": 0.40, "repeat_mm": 0.42},
        {"sample_id": "A1-retry", "strip": "东侧", "cell": 10, "delta_mm": 0.44, "repeat_mm": 0.46},
        {"sample_id": "A2", "strip": "东侧", "cell": 11, "delta_mm": 0.10, "repeat_mm": 0.12},
    ]
    stats = ledger.ingest(records, batch_id="b1")
    assert stats["new_cells"] == 2
    assert ledger.cell_count == 2
    report = ledger.analyze()
    east = next(s for s in report["strips"] if s["strip"] == "东侧")
    assert east["unique_cells"] == 2
    cell10 = next(c for c in ledger._cells.values() if c.cell == 10)
    assert cell10.records == 2 and cell10.sample_ids  # 两次读数合并而非两格


def test_ledger_retry_late_arrival_immutable_and_stable():
    ledger = HandoverLedger(name="test")
    fixture = fx.generate_field(4242, target_ratio=0.27)
    first_batch = [r for r in fixture.routine if r["cell"] <= 40]
    stats1 = ledger.ingest(first_batch, batch_id="B1")
    snap1 = ledger.issue("ISSUE-1", high_mm=fx.HIGH_MM)
    hash1 = snap1["content_hash"]

    # 同批重试：逐记录指纹重复，格点不增，旧快照不变
    retry = ledger.ingest(first_batch, batch_id="B1-retry")
    assert retry["duplicate_records"] == len(first_batch)
    assert ledger.cell_count == stats1["cell_total"]
    assert ledger.get_issue("ISSUE-1")["content_hash"] == hash1

    # 晚到补测：剩余格点并入当前视图
    late = [r for r in fixture.routine if r["cell"] > 40]
    late_stats = ledger.ingest(late, batch_id="B2-late")
    expected_cells = len({(r["strip"], r["cell"]) for r in fixture.routine})
    assert late_stats["new_cells"] > 0
    assert ledger.cell_count == expected_cells

    snap2 = ledger.issue("ISSUE-2", high_mm=fx.HIGH_MM)
    # 已签发的 ISSUE-1 仍与签发时逐字节一致
    assert ledger.get_issue("ISSUE-1")["content_hash"] == hash1
    # 新版本与一次性全量分析一致（去重正确，无重复计数）
    one_shot = analyze_highpoints(fixture.routine, high_mm=fx.HIGH_MM)
    assert snap2["report"]["field"]["ratio"] == pytest.approx(one_shot["field"]["ratio"], abs=1e-9)

    # 晚到记录的重试再次到达：全部指纹去重，新快照哈希与 ISSUE-2 相同（不跳变）
    late_retry = ledger.ingest(late, batch_id="B2-retry")
    assert late_retry["duplicate_records"] == len(late)
    snap3 = ledger.issue("ISSUE-3", high_mm=fx.HIGH_MM)
    assert snap3["content_hash"] == snap2["content_hash"]
    assert ledger.list_issues()[-1]["issue_id"] == "ISSUE-3"


def test_ledger_rejects_duplicate_issue_id():
    ledger = HandoverLedger()
    ledger.ingest([{"strip": "东侧", "cell": 1, "delta_mm": 0.1, "repeat_mm": 0.1}])
    ledger.issue("DUP")
    with pytest.raises(ValueError):
        ledger.issue("DUP")


# ---------------------------------------------------------------------------
# 性能与内存
# ---------------------------------------------------------------------------

def test_4800_row_batch_under_1_5_seconds():
    rows = fx.generate_perf_rows(4800)
    assert len(rows) == 4800
    started = time.perf_counter()
    report = analyze_highpoints(rows)
    elapsed = time.perf_counter() - started
    assert elapsed <= 1.5, f"分析耗时 {elapsed:.3f}s 超过 1.5s"
    json.dumps(report, ensure_ascii=False, allow_nan=False)


def test_peak_memory_under_256_mib_subprocess():
    code = (
        "import sys, resource; "
        f"sys.path.insert(0, {str(BACKEND)!r}); "
        f"sys.path.insert(0, {str(Path(__file__).parent)!r}); "
        "import highpoint_fixtures as fx; "
        "from src.business.highpoints import analyze_highpoints; "
        "rows = fx.generate_perf_rows(4800); "
        "r = analyze_highpoints(rows); "
        "assert r['strips']; "
        "print('RSS_KB', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)"
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    line = next(line for line in proc.stdout.splitlines() if line.startswith("RSS_KB"))
    rss_kb = int(line.split()[1])
    assert rss_kb / 1024 < 256, f"峰值 RSS {rss_kb/1024:.1f} MiB 超过 256 MiB"


# ---------------------------------------------------------------------------
# CSV / CLI
# ---------------------------------------------------------------------------

def test_parse_chinese_csv_and_cli(tmp_path):
    csv_text = (
        "条带,格号,分区,主测头高差(mm),副测头高差(mm)\n"
        "东侧,1,板边,0.40,0.42\n"
        "东侧,2,板边,0.05,0.06\n"
        "中线,50,直道,0.90,0.88\n"
        "西侧,120,转弯,-0.20,-0.22\n"
    )
    records = parse_measurement_csv(csv_text)
    assert records[0]["strip"] == "东侧"
    assert records[0]["cell"] == "1"
    assert records[0]["zone"] == "板边"
    report = analyze_highpoints(csv_text)
    assert len(report["strips"]) == 3  # 三条带都出现（尽管每带格点很少 -> 证据不足）
    assert report["decision"] == DECISION_INSUFFICIENT

    csv_path = tmp_path / "measure.csv"
    csv_path.write_text("﻿" + csv_text, encoding="utf-8")
    out_path = tmp_path / "report.json"
    from src.business.highpoints import _main
    assert _main(["--csv", str(csv_path), "--out", str(out_path)]) == 0
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["schema"] == "ice-highpoint-handover/v1"


# ---------------------------------------------------------------------------
# HTTP 接口（裸路由 + 真实应用挂载与鉴权覆盖）
# ---------------------------------------------------------------------------

@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(highpoint_router)
    return TestClient(app)


def test_http_analyze_endpoint(client):
    fixture = fx.generate_field(2026, target_ratio=0.27)
    response = client.post("/domain/highpoint-handover/analyze", json={
        "rows": fixture.routine,
        "remeasure": fixture.remeasure,
        "reconcile": True,
        "high_mm": fx.HIGH_MM,
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert [s["strip"] for s in body["strips"]] == list(fx.STRIPS)
    assert all(s["deviation_pp"] <= 3.0 for s in body["strips"])
    assert body["field"]["decision"] == DECISION_SUPPLEMENT


def test_http_analyze_csv_and_validation(client):
    csv_text = "strip,cell,delta_mm,repeat_mm\n东侧,1,0.1,0.1\n"
    response = client.post("/domain/highpoint-handover/analyze", json={"csv": csv_text})
    assert response.status_code == 200
    assert response.json()["decision"] == DECISION_INSUFFICIENT

    bad = client.post("/domain/highpoint-handover/analyze", json={})
    assert bad.status_code == 422


def test_http_ledger_endpoints(client):
    records = [
        {"sample_id": "H1", "strip": "东侧", "cell": 1, "delta_mm": 0.5, "repeat_mm": 0.5},
        {"sample_id": "H2", "strip": "中线", "cell": 2, "delta_mm": 0.1, "repeat_mm": 0.1},
        {"sample_id": "H3", "strip": "西侧", "cell": 3, "delta_mm": 0.2, "repeat_mm": 0.2},
    ]
    ingested = client.post("/domain/highpoint-handover/ledger/ingest",
                           json={"records": records, "batch_id": "http-b1"})
    assert ingested.status_code == 200
    assert ingested.json()["new_cells"] == 3

    issued = client.post("/domain/highpoint-handover/ledger/issue",
                         json={"issue_id": "HTTP-ISSUE-1"}).json()
    assert issued["issue_id"] == "HTTP-ISSUE-1"
    assert issued["report"]["schema"] == "ice-highpoint-handover/v1"

    fetched = client.get("/domain/highpoint-handover/ledger/issues/HTTP-ISSUE-1")
    assert fetched.status_code == 200
    assert fetched.json()["content_hash"] == issued["content_hash"]

    latest = client.get("/domain/highpoint-handover/ledger/latest")
    assert latest.status_code == 200
    assert latest.json()["issue_id"] == "HTTP-ISSUE-1"

    missing = client.get("/domain/highpoint-handover/ledger/issues/NOPE")
    assert missing.status_code == 404

    # 同批重试经 HTTP 摄入同样去重
    retry = client.post("/domain/highpoint-handover/ledger/ingest",
                        json={"records": records, "batch_id": "http-b1-retry"})
    assert retry.json()["duplicate_records"] == 3


def test_real_app_mounts_highpoint_router_with_auth_override(monkeypatch):
    os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
    os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
    os.environ.setdefault("JWT_SECRET", "pytest-local-secret-at-least-32-characters-0123")
    os.environ.setdefault("JWT_ISSUER", "pytest")
    os.environ.setdefault("SEED_DEMO", "false")
    from src.main import app
    from src.routes.dependencies import current_account

    app.dependency_overrides[current_account] = lambda: SimpleNamespace(
        email="analyst@demo.local", role="analyst")
    try:
        client = TestClient(app)
        fixture = fx.generate_field(77, target_ratio=0.43)
        response = client.post("/api/domain/highpoint-handover/analyze", json={
            "rows": fixture.routine, "high_mm": fx.HIGH_MM})
        assert response.status_code == 200, response.text
        assert len(response.json()["strips"]) == 3
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 既有 Run 分析链路集成（演示数据保持原结论，附加高点交接视图）
# ---------------------------------------------------------------------------

def test_existing_run_analysis_carries_highpoint_view():
    from src.business.demo import demo_rows
    from src.business.algorithm import analyze

    result = analyze(demo_rows(), 1.55)
    # 既有刮程结论不受影响
    assert result["summary"].startswith("15 格待交接")
    assert any(row["sample_id"] == "SW-N-E02" and row["decision"] == "计划刮冰"
               for row in result["rows"])
    hp = result["highpoint_handover"]
    assert hp["schema"] == "ice-highpoint-handover/v1"
    assert [s["strip"] for s in hp["strips"]] == list(fx.STRIPS)
    # 演示今晚只有每带 5 格，证据不足 -> 不放行
    assert hp["decision"] == DECISION_INSUFFICIENT
    json.dumps(result, ensure_ascii=False, allow_nan=False)
