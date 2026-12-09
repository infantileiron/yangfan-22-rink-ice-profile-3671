"""高点占比功能的确定性数据生成器（验证脚本与 pytest 共用）。

生成的数据严格对应任务描述的物理口径：

* 每条带 120 格；板边/转弯区段每格有读数，直道每 3 格一个读数；
* 双测头带独立噪声，测量车相对闭场复测有稳定的条带级正偏差；
* 闭场复测为全格、低噪声参考，其高点占比即 3 个百分点验收基准；
* 高点在板边/转弯更集中，并以 3 格块与簇团形式空间聚集。
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

STRIPS = ("东侧", "中线", "西侧")
STRIP_CODES = {"东侧": "E", "中线": "M", "西侧": "W"}

# (分区, 起格, 止格) —— 直道 31–90 恰好划成 20 个 3 格块。
ZONE_LAYOUT: list[tuple[str, int, int]] = [
    ("转弯", 1, 10),
    ("板边", 11, 30),
    ("直道", 31, 90),
    ("转弯", 91, 105),
    ("板边", 106, 120),
]

HIGH_MM = 0.35
CELLS = 120
# 测量车相对闭场复测的稳定条带偏差（mm），正是“交接估计总比闭场复测高一截”的来源之一。
CART_BIAS_MM = {"东侧": 0.06, "中线": 0.09, "西侧": 0.045}
# 常规双测头单探头噪声（与项目演示数据 0.024–0.03 的量级一致，略放宽）。
PROBE_SD_MM = 0.035
REMEASURE_PROBE_SD_MM = 0.008
ZONE_SHIFT_MM = {"板边": 0.20, "转弯": 0.24, "直道": 0.0}


def zone_of(cell: int) -> str:
    for zone, start, end in ZONE_LAYOUT:
        if start <= cell <= end:
            return zone
    raise ValueError(cell)


@dataclass
class FieldFixture:
    routine: list[dict[str, Any]]
    remeasure: list[dict[str, Any]]
    truth_ratios: dict[str, float]
    truth_high_cells: dict[str, int]
    mu: float
    seed: int


def _structure(rng: random.Random, strip: str) -> dict[int, float]:
    """生成与 mu 无关的潜表面成分（宽簇团、3 格块效应、小幅格点残差）。"""
    components: dict[int, float] = {}
    block_effect = {b: rng.gauss(0.0, 0.34) for b in range(CELLS // 3 + 1)}
    bumps = [
        (rng.randint(3, CELLS - 2), rng.uniform(0.40, 0.85), rng.uniform(4.0, 9.0))
        for _ in range(6)
    ]
    for cell in range(1, CELLS + 1):
        zone = zone_of(cell)
        block = (cell - 1) // 3
        cluster = sum(amp * pow(2.718281828, -((cell - center) / width) ** 2)
                      for center, amp, width in bumps)
        components[cell] = (
            ZONE_SHIFT_MM[zone]
            + block_effect[block]
            + cluster
            + rng.gauss(0.0, 0.05)
        )
    return components


def _latent_ratios(components: dict[str, dict[int, float]], mu: float) -> tuple[dict[str, float], dict[str, int]]:
    ratios: dict[str, float] = {}
    counts: dict[str, int] = {}
    for strip, comp in components.items():
        highs = sum(1 for c in range(1, CELLS + 1) if mu + comp[c] >= HIGH_MM)
        ratios[strip] = highs / CELLS
        counts[strip] = highs
    return ratios, counts


def _solve_mu(components: dict[str, dict[int, float]], target: float) -> float:
    """二分搜索全场平均真实高点占比接近 target 的基准标高 mu。"""
    lo, hi = -1.6, 1.6
    for _ in range(40):
        mid = (lo + hi) / 2
        ratios, _ = _latent_ratios(components, mid)
        mean_ratio = sum(ratios.values()) / len(ratios)
        if mean_ratio < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def generate_field(seed: int, *, target_ratio: float | None = None, mu: float | None = None,
                   include_zone: bool = True, bias_scale: float = 1.0,
                   probe_sd: float = PROBE_SD_MM) -> FieldFixture:
    rng = random.Random(seed)
    components = {strip: _structure(rng, strip) for strip in STRIPS}
    if mu is None:
        if target_ratio is None:
            target_ratio = 0.30
        mu = _solve_mu(components, target_ratio)
    truth_ratios, truth_counts = _latent_ratios(components, mu)

    routine: list[dict[str, Any]] = []
    remeasure: list[dict[str, Any]] = []
    batch_id = f"B-{seed}"
    scan_id = f"NIGHT-{seed:04d}"
    rm_scan = f"CLOSE-{seed:04d}"

    for strip in STRIPS:
        code = STRIP_CODES[strip]
        comp = components[strip]
        bias = CART_BIAS_MM[strip] * bias_scale
        # 闭场复测：120 格全检，双探头近无噪。
        for cell in range(1, CELLS + 1):
            true_h = mu + comp[cell]
            d1 = round(true_h + rng.gauss(0.0, REMEASURE_PROBE_SD_MM), 3)
            d2 = round(true_h + rng.gauss(0.0, REMEASURE_PROBE_SD_MM), 3)
            remeasure.append({
                "sample_id": f"RM-{code}{cell:03d}",
                "split": "闭场复测",
                "scan_id": rm_scan,
                "batch_id": f"RM-{seed}",
                "strip": strip,
                "cell": cell,
                "delta_mm": d1,
                "repeat_mm": d2,
                "zone": zone_of(cell) if include_zone else None,
                "record_type": "remeasure",
            })
        # 常规测量：密区段每格；直道每 3 格（块首取样，权重 3 展开恰好覆盖 3 格块）。
        for cell in range(1, CELLS + 1):
            zone = zone_of(cell)
            if zone == "直道" and (cell - 31) % 3 != 0:
                continue
            true_h = mu + comp[cell]
            d1 = round(true_h + bias + rng.gauss(0.0, probe_sd), 3)
            d2 = round(true_h + bias + rng.gauss(0.0, probe_sd), 3)
            routine.append({
                "sample_id": f"RT-{code}{cell:03d}",
                "split": "待排程",
                "scan_id": scan_id,
                "batch_id": batch_id,
                "strip": strip,
                "cell": cell,
                "delta_mm": d1,
                "repeat_mm": d2,
                "zone": zone if include_zone else None,
                "record_type": "routine",
            })
    return FieldFixture(routine=routine, remeasure=remeasure, truth_ratios=truth_ratios,
                       truth_high_cells=truth_counts, mu=mu, seed=seed)


def generate_history(*, seeds=(1001, 1002, 1003), targets=(0.18, 0.30, 0.42),
                    include_zone: bool = True) -> list[dict[str, Any]]:
    """三轮历史配对（常规 + 闭场复测），占比水平拉开以辨识校准映射。"""
    pairs = []
    for seed, target in zip(seeds, targets):
        fixture = generate_field(seed, target_ratio=target, include_zone=include_zone)
        pairs.append({"routine": fixture.routine, "remeasure": fixture.remeasure})
    return pairs


def generate_perf_rows(total: int = 4800, seed: int = 4800) -> list[dict[str, Any]]:
    """生成 4,800 条测格记录的性能批次（20 个测次 × 每带 80 读数 × 3 带）。"""
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    per_scan = 240
    scan_count = total // per_scan
    made = 0
    for scan_index in range(scan_count):
        scan_id = f"PERF-{scan_index:02d}"
        for strip in STRIPS:
            code = STRIP_CODES[strip]
            for cell in range(1, CELLS + 1):
                zone = zone_of(cell)
                if zone == "直道" and (cell - 31) % 3 != 0:
                    continue
                height = rng.lognormvariate(-1.4, 0.9) - 0.4
                rows.append({
                    "sample_id": f"PF-{scan_index:02d}-{code}{cell:03d}",
                    "split": "待排程",
                    "scan_id": scan_id,
                    "batch_id": f"PERF-BATCH-{scan_index:02d}",
                    "strip": strip,
                    "cell": cell,
                    "delta_mm": round(height + rng.gauss(0, 0.03), 3),
                    "repeat_mm": round(height + rng.gauss(0, 0.03), 3),
                    "zone": zone,
                    "record_type": "routine",
                })
                made += 1
                if made >= total:
                    return rows
    return rows


def scenario_targets() -> dict[str, float]:
    """三个处置区间的目标真实占比（距阈值留足误差裕量）。"""
    return {"second_pass": 0.43, "shift_handover": 0.14, "supplement": 0.27}
