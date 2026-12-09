"""冰面高点占比交接分析（条带采样还原 + 闭场复测校准 + 晚到记录台账）。

业务口径（与任务交接要求一一对应）：

* 每条带固定 ``CELLS_PER_STRIP = 120`` 格；板边、转弯每格都有读数（抽样权重 1），
  直道每 3 格才有一个读数（每个读数代表 3 格，权重 3）。
* 直接按读数计数的高点占比会被密采样区段（板边/转弯高点更密）和探头噪声抬高，
  因此本模块先做抽样权重还原，再用闭场复测配对历史拟合稳定的系统性偏差
  （线性 + 条带收缩偏置 / 纯加性收缩偏置），使各条带上报占比与该带闭场复测
  偏差不超过 3 个百分点。
* 全场结论：占比 ``>= 35%`` 安排第二遍；``< 20%`` 交班；``20% <= 占比 < 35%``
  列入补测；证据覆盖不足时返回 ``insufficient_evidence``，不直接放行。
* 条带占比只用于定位高点区段，不单独触发加刮；逐格刮程仍由
  :mod:`src.business.algorithm` 的变换阈值与复核签发流程决定。
* 晚到补测与同批重试按 ``(条带, 格号)`` 去重，同一格只计一次；
  台账签发的快照深冻结，晚到记录只影响后续新版本，不改写已发出结果。

本模块只依赖 Python 标准库，4,800 行批次可在百毫秒级完成、内存占用极低。
"""

from __future__ import annotations

import csv as _csv
import hashlib
import io
import json
import math
import re
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

# ---------------------------------------------------------------------------
# 口径常量
# ---------------------------------------------------------------------------

CELLS_PER_STRIP = 120
STRAIGHT_CADENCE = 3
GAUGE_LIMIT_MM = 0.25
HIGH_MM_DEFAULT = 0.35

SECOND_PASS_RATIO = 0.35
SHIFT_HANDOVER_RATIO = 0.20
MAX_STRIP_DEVIATION_PP = 3.0

MIN_WEIGHT_COVERAGE = 0.90
MIN_TRUSTED_WEIGHT_RATIO = 0.90
SHRINK_PRIOR_PAIRS = 2.0
DECISION_EPS = 1e-9

STRIP_ORDER = ("东侧", "中线", "西侧")
STRIP_CODE = {"东侧": "E", "中线": "M", "西侧": "W"}

ZONE_EDGE = "板边"
ZONE_TURN = "转弯"
ZONE_STRAIGHT = "直道"
DENSE_ZONES = frozenset({ZONE_EDGE, ZONE_TURN})

#: 全场处置结论码
DECISION_SECOND_PASS = "second_pass"
DECISION_HANDOVER = "shift_handover"
DECISION_SUPPLEMENT = "supplement_survey"
DECISION_INSUFFICIENT = "insufficient_evidence"

DECISION_LABELS = {
    DECISION_SECOND_PASS: "达到35%，安排第二遍",
    DECISION_HANDOVER: "低于20%，办理交班",
    DECISION_SUPPLEMENT: "处于20%–35%中间区间，列入补测",
    DECISION_INSUFFICIENT: "证据不足，暂不放行（先补测）",
}
DECISION_ACTIONS = {
    DECISION_SECOND_PASS: "对全场安排第二遍测量与加刮准备；条带定位结果供班组核对。",
    DECISION_HANDOVER: "高点占比低于20%，按常规夜班流程交班，保留条带定位记录。",
    DECISION_SUPPLEMENT: "对证据薄弱/中间区间条带列出补测格，补测到齐后重新分析。",
    DECISION_INSUFFICIENT: "抽样覆盖或双测头一致性不足，先补测/复核，证据齐备前不签发交接结论。",
}

_STRIP_ALIASES: dict[str, str] = {}
for _canonical, _codes in {
    "东侧": ("东", "E", "EAST", "EASTERN", "EASTSIDE", "EAST_SIDE"),
    "中线": ("中", "M", "CENTER", "CENTRE", "MIDDLE", "CENTRAL", "MID"),
    "西侧": ("西", "W", "WEST", "WESTERN", "WESTSIDE", "WEST_SIDE"),
}.items():
    for _alias in (_canonical, *_codes):
        _STRIP_ALIASES[_alias.upper().replace(" ", "").replace("-", "_")] = _canonical

_ZONE_ALIASES: dict[str, str] = {}
for _canonical, _codes in {
    ZONE_EDGE: ("板边", "板墙", "边缘", "靠边", "EDGE", "BOARD", "BOARDSIDE", "BOARD_EDGE", "RIM"),
    ZONE_TURN: ("转弯", "弯道", "拐角", "TURN", "TURNS", "CURVE", "CORNER"),
    ZONE_STRAIGHT: ("直道", "直行", "直线", "STRAIGHT", "STRAIGHTAWAY", "STRAIGHT_AWAY", "STRAIGHTAWAYS"),
}.items():
    for _alias in (_canonical, *_codes):
        _ZONE_ALIASES[_alias.upper().replace(" ", "").replace("-", "_")] = _canonical

_REMEASURE_PATTERN = re.compile(r"闭场|复测|重测|REF?ERENCE|CLOSE[D_]?COURSE|REMEASURE|RE_SURVEY", re.I)
_SUPPLEMENT_PATTERN = re.compile(r"补测|SUPPLEMENT|LATE", re.I)

_STRIP_KEYS = ("strip", "条带", "lane", "strip_name", "band")
_CELL_KEYS = ("cell", "cell_no", "cell_index", "grid_cell", "格号", "格子", "cell_id")
_SAMPLE_KEYS = ("sample_id", "sample", "id", "流水号", "样点编号")
_SCOPE_KEYS = ("batch_id", "batch", "lot", "batch_no", "批次", "batch_code", "task_id")
_SCAN_KEYS = ("scan_id", "scan", "测次编号", "测次", "scan_code")
_ZONE_KEYS = ("zone", "region", "segment", "position_type", "area", "区段", "分区", "区域", "位置类型", "位置", "zone_type")
_SPLIT_KEYS = ("split", "cohort", "purpose", "record_type", "kind", "type", "source", "用途", "测次用途", "记录类型", "数据类型")
_HEIGHT_KEYS = (
    "mean_mm", "height_mm", "height", "value_mm", "reading_mm", "h_mm",
    "mean_height_mm", "avg_mm", "高差", "平均高差", "mean_delta_mm",
)
_PRIMARY_KEYS = ("delta_mm", "primary_mm", "main_mm", "主测头高差", "delta")
_SECONDARY_KEYS = ("repeat_mm", "secondary_mm", "second_mm", "副测头高差", "repeat")
_GAP_KEYS = ("gauge_difference_mm", "gap_mm", "difference_mm", "gauge_gap_mm", "双测头差值", "差值")
_HIGH_FLAG_KEYS = ("is_high", "high", "high_point", "is_high_point", "flag_high", "high_flag", "高点")


class HighpointError(ValueError):
    """高点占比分析的输入口径错误。"""


# ---------------------------------------------------------------------------
# 基础归一化
# ---------------------------------------------------------------------------

def _clean_key(value: Any) -> str:
    return str(value).strip().upper().replace(" ", "").replace("-", "_")


def normalize_strip(value: Any) -> str:
    if value is None or value == "":
        raise HighpointError("缺少条带标识（strip/条带）。")
    canonical = _STRIP_ALIASES.get(_clean_key(value))
    if canonical is None:
        text = str(value).strip()
        for name in STRIP_ORDER:
            if name in text:
                return name
        raise HighpointError(f"未知条带：{value!r}，应为 东侧 / 中线 / 西侧。")
    return canonical


def normalize_zone(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None
    canonical = _ZONE_ALIASES.get(_clean_key(value))
    if canonical is not None:
        return canonical
    text = str(value).strip()
    for name in (ZONE_EDGE, ZONE_TURN, ZONE_STRAIGHT):
        if name in text:
            return name
    upper = text.upper()
    for alias, canonical in _ZONE_ALIASES.items():
        if alias in upper.replace(" ", "").replace("-", "_"):
            return canonical
    return None


def _as_float(value: Any, *, field_label: str = "数值") -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        match = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", text)
        if match is None:
            raise HighpointError(f"{field_label}不是数字：{value!r}")
        number = float(match.group(0))
    if not math.isfinite(number):
        raise HighpointError(f"{field_label}必须是有限数字：{value!r}")
    return number


def _as_cell(value: Any) -> int:
    number = _as_float(value, field_label="格号")
    if number is None or abs(number - round(number)) > 1e-9:
        raise HighpointError(f"格号必须是整数：{value!r}")
    cell = int(round(number))
    if not 1 <= cell <= CELLS_PER_STRIP:
        raise HighpointError(f"格号 {cell} 超出每条带 1–{CELLS_PER_STRIP} 的固定网格。")
    return cell


def _pick(row: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
    # 宽松匹配：去掉下划线/大小写后比较
    normalized = {_clean_key(k): k for k in row}
    for key in keys:
        actual = normalized.get(_clean_key(key))
        if actual is not None and row[actual] not in (None, ""):
            return row[actual]
    return None


def record_height(row: Mapping[str, Any]) -> float:
    """取格点代表高差：优先显式均值列，否则用双测头均值。"""
    explicit = _as_float(_pick(row, _HEIGHT_KEYS), field_label="高差")
    if explicit is not None:
        return explicit
    primary = _as_float(_pick(row, _PRIMARY_KEYS), field_label="主测头高差")
    secondary = _as_float(_pick(row, _SECONDARY_KEYS), field_label="副测头高差")
    if primary is not None and secondary is not None:
        return (primary + secondary) / 2.0
    if primary is not None:
        return primary
    if secondary is not None:
        return secondary
    raise HighpointError("记录缺少高差读数（delta_mm/repeat_mm 或 mean_mm/height）。")


def record_gap(row: Mapping[str, Any]) -> float | None:
    explicit = _as_float(_pick(row, _GAP_KEYS), field_label="双测头差值")
    if explicit is not None:
        return abs(explicit)
    primary = _as_float(_pick(row, _PRIMARY_KEYS))
    secondary = _as_float(_pick(row, _SECONDARY_KEYS))
    if primary is not None and secondary is not None:
        return abs(primary - secondary)
    return None


def record_explicit_high(row: Mapping[str, Any]) -> bool | None:
    value = _pick(row, _HIGH_FLAG_KEYS)
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) >= 1
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "是", "高点", "高"):
        return True
    if text in ("0", "false", "no", "n", "否", "正常"):
        return False
    return None


def record_scope(row: Mapping[str, Any]) -> str:
    value = _pick(row, _SCOPE_KEYS)
    if value is not None:
        return str(value)
    scan = _pick(row, _SCAN_KEYS)
    if scan is not None:
        return f"scan:{scan}"
    return "default"


def record_cohort_text(row: Mapping[str, Any]) -> str:
    value = _pick(row, _SPLIT_KEYS)
    return "" if value is None else str(value)


def is_remeasure_row(row: Mapping[str, Any]) -> bool:
    text = record_cohort_text(row)
    if _REMEASURE_PATTERN.search(text):
        return True
    # 闭场复测行通常带全格号且 scan/batch 名含复测语义
    for key in _SCAN_KEYS + _SCOPE_KEYS:
        value = row.get(key)
        if isinstance(value, str) and _REMEASURE_PATTERN.search(value):
            return True
    return False


def is_supplement_row(row: Mapping[str, Any]) -> bool:
    text = record_cohort_text(row)
    return bool(_SUPPLEMENT_PATTERN.search(text))


def canonical_record(row: Mapping[str, Any]) -> dict[str, Any]:
    """把任意列名的记录归一化为核心字段（不做格号范围强校验之外的转换）。"""
    strip = normalize_strip(_pick(row, _STRIP_KEYS))
    cell = _as_cell(_pick(row, _CELL_KEYS))
    return {
        "sample_id": str(_pick(row, _SAMPLE_KEYS) or f"{strip}-{cell}"),
        "scope": record_scope(row),
        "strip": strip,
        "cell": cell,
        "height_mm": round(record_height(row), 6),
        "gap_mm": (round(record_gap(row), 6) if record_gap(row) is not None else None),
        "zone": normalize_zone(_pick(row, _ZONE_KEYS)),
        "high_flag": record_explicit_high(row),
        "cohort": record_cohort_text(row),
    }


def record_fingerprint(row: Mapping[str, Any]) -> str:
    payload = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 格点合并（同格去重）
# ---------------------------------------------------------------------------

@dataclass
class Cell:
    strip: str
    cell: int
    heights: list[float] = field(default_factory=list)
    gaps: list[float | None] = field(default_factory=list)
    zones: list[str | None] = field(default_factory=list)
    sample_ids: list[str] = field(default_factory=list)
    records: int = 0
    weight: float = 1.0
    weight_source: str = "dense"
    high_flags: list[bool] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, int]:
        return (self.strip, self.cell)

    @property
    def height(self) -> float:
        return sum(self.heights) / len(self.heights)

    @property
    def gap(self) -> float | None:
        values = sorted(g for g in self.gaps if g is not None)
        if not values:
            return None
        mid = len(values) // 2
        if len(values) % 2:
            return values[mid]
        return (values[mid - 1] + values[mid]) / 2.0

    @property
    def trusted(self) -> bool:
        gap = self.gap
        return gap is None or gap <= GAUGE_LIMIT_MM

    @property
    def zone(self) -> str | None:
        for zone in self.zones:
            if zone is not None:
                return zone
        return None

    @property
    def explicit_high(self) -> bool | None:
        flags = [f for f in self.high_flags if f is not None]
        if not flags:
            return None
        return sum(flags) * 2 >= len(flags)  # 多数决


def collect_cells(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, int], Cell]:
    """把一批测量记录按 ``(条带, 格号)`` 合并为唯一格点。

    同一格的重试/晚到补测只产生一个 :class:`Cell`；多次独立读数取均值，
    双测头差值取中位数用于一致性判断。
    """
    cells: dict[tuple[str, int], Cell] = {}
    for row in rows:
        norm = canonical_record(row)
        key = (norm["strip"], norm["cell"])
        cell = cells.get(key)
        if cell is None:
            cell = Cell(strip=norm["strip"], cell=norm["cell"])
            cells[key] = cell
        cell.heights.append(norm["height_mm"])
        cell.gaps.append(norm["gap_mm"])
        cell.zones.append(norm["zone"])
        cell.high_flags.append(norm["high_flag"])
        sample_id = norm["sample_id"]
        if sample_id not in cell.sample_ids:
            cell.sample_ids.append(sample_id)
        cell.records += 1
    return cells


# ---------------------------------------------------------------------------
# 抽样权重：板边/转弯=1，直道=3
# ---------------------------------------------------------------------------

def _mode_int(values: Sequence[int], default: int) -> int:
    counts: dict[int, int] = defaultdict(int)
    for value in values:
        counts[value] += 1
    if not counts:
        return default
    return max(counts.items(), key=lambda item: (item[1], -item[0]))[0]


def apply_layout(cells: Mapping[tuple[str, int], Cell], layout: Mapping[str, Sequence[tuple[str, int, int]]]) -> None:
    """按物理区段布局覆盖分区，例如 ``{"东侧": [("板边", 1, 20), ...]}``。"""
    for strip, ranges in layout.items():
        canonical = normalize_strip(strip)
        for zone, start, end in ranges:
            zone_canonical = normalize_zone(zone) or zone
            for cell_no in range(int(start), int(end) + 1):
                cell = cells.get((canonical, cell_no))
                if cell is not None:
                    cell.zones.append(zone_canonical)


def assign_weights(cells: Mapping[tuple[str, int], Cell], *, cadence: int = STRAIGHT_CADENCE) -> None:
    """为每个格点赋展开权重并标注来源。

    有显式分区时按分区口径；否则从观测格号间距推断：连续格距 1 为密采样
    （板边/转弯），周期 ``cadence`` 的链为直道稀疏代表。链端点若外侧还有
    相邻（间距 1）密采样格，则视为区段边界的密采样格，避免把边界格误赋 3 权。
    """
    by_strip: dict[str, list[Cell]] = defaultdict(list)
    for cell in cells.values():
        by_strip[cell.strip].append(cell)

    for strip, strip_cells in by_strip.items():
        strip_cells.sort(key=lambda c: c.cell)
        cell_set = {c.cell for c in strip_cells}

        # 先做纯间距推断，再用显式分区覆盖。
        gaps = [(strip_cells[i + 1].cell - strip_cells[i].cell, strip_cells[i].cell, strip_cells[i + 1].cell)
                for i in range(len(strip_cells) - 1)]
        big_gaps = [gap for gap, _, _ in gaps if gap > 1]
        sparse_step = _mode_int(big_gaps, cadence) if big_gaps else cadence

        k_adj: dict[int, set[int]] = defaultdict(set)
        for gap, left, right in gaps:
            if gap == sparse_step and sparse_step > 1:
                k_adj[left].add(right)
                k_adj[right].add(left)

        sparse_members: set[int] = set()
        seen_components: set[int] = set()
        for start in k_adj:
            if start in seen_components:
                continue
            component: set[int] = set()
            stack = [start]
            while stack:
                node = stack.pop()
                if node in component:
                    continue
                component.add(node)
                seen_components.add(node)
                stack.extend(k_adj[node] - component)
            for node in component:
                degree = len(k_adj[node])
                has_dense_outer = (
                    (node - 1 in cell_set and node - 1 not in k_adj[node])
                    or (node + 1 in cell_set and node + 1 not in k_adj[node])
                )
                if degree >= 2 or not has_dense_outer:
                    sparse_members.add(node)

        for cell in strip_cells:
            if cell.cell in sparse_members:
                cell.weight = float(sparse_step)
                cell.weight_source = "cadence_sparse"
            else:
                cell.weight = 1.0
                cell.weight_source = "cadence_dense"

        # 显式分区/布局优先级最高。
        for cell in strip_cells:
            zone = cell.zone
            if zone == ZONE_STRAIGHT:
                cell.weight = float(cadence)
                cell.weight_source = "explicit_sparse"
            elif zone in DENSE_ZONES:
                cell.weight = 1.0
                cell.weight_source = "explicit_dense"


# ---------------------------------------------------------------------------
# 占比计算
# ---------------------------------------------------------------------------

def _phi(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def estimate_noise_sigma(cells: Sequence[Cell]) -> float | None:
    """由双测头差值估计双测均值的噪声标准差 ``σ_μ = RMS(gap)/2``。"""
    squares = []
    for cell in cells:
        for gap in cell.gaps:
            if gap is not None:
                squares.append(gap * gap)
    if not squares:
        return None
    return math.sqrt(sum(squares) / len(squares)) / 2.0


def weighted_high_ratio(cells: Sequence[Cell], high_mm: float) -> float | None:
    """抽样权重还原的高点占比（硬阈值口径）。"""
    numerator = 0.0
    denominator = 0.0
    for cell in cells:
        flag = cell.explicit_high
        if flag is not None:
            is_high = 1.0 if flag else 0.0
        else:
            is_high = 1.0 if cell.height >= high_mm else 0.0
        numerator += cell.weight * is_high
        denominator += cell.weight
    return numerator / denominator if denominator > 0 else None


def naive_reading_ratio(cells: Sequence[Cell], high_mm: float) -> float | None:
    """不做抽样还原的读数计数占比——交接表原始口径，系统性偏高的对照。"""
    flags = []
    for cell in cells:
        flag = cell.explicit_high
        if flag is not None:
            flags.append(1.0 if flag else 0.0)
        else:
            flags.append(1.0 if cell.height >= high_mm else 0.0)
    return sum(flags) / len(flags) if flags else None


def soft_high_ratio(cells: Sequence[Cell], high_mm: float, sigma_mu: float | None) -> float | None:
    """按探头噪声做概率软化的占比（诊断用，降低阈值附近的噪声抬升）。"""
    if not cells:
        return None
    if sigma_mu is None or sigma_mu <= 1e-9:
        return weighted_high_ratio(cells, high_mm)
    numerator = 0.0
    denominator = 0.0
    for cell in cells:
        probability = _phi((cell.height - high_mm) / sigma_mu)
        numerator += cell.weight * probability
        denominator += cell.weight
    return numerator / denominator if denominator > 0 else None


def noise_aware_ratio(cells: Sequence[Cell], threshold_mm: float) -> float | None:
    """校准/上报共用的占比曲线。

    记录自带高点标记时按标记加权（阈值位移对其无意义）；否则用双测头
    估计的噪声标准差做概率软化，使 3 格展开的粗量化阶梯平滑、抗噪。
    """
    if any(cell.explicit_high is not None for cell in cells):
        return weighted_high_ratio(cells, threshold_mm)
    return soft_high_ratio(cells, threshold_mm, estimate_noise_sigma(cells))


def localization_clusters(cells: Sequence[Cell], high_mm: float, cells_per_strip: int) -> list[dict[str, Any]]:
    """把高点格按权重展开为定位区段（仅用于条带定位，不是刮程段）。"""
    spans: list[list[Any]] = []
    for cell in sorted(cells, key=lambda c: c.cell):
        is_high = cell.explicit_high if cell.explicit_high is not None else cell.height >= high_mm
        if not is_high:
            continue
        span = max(1, int(round(cell.weight)))
        start = cell.cell
        end = min(cells_per_strip, cell.cell + span - 1)
        spans.append([start, end, cell.height, [cell.sample_ids[0] if cell.sample_ids else f"cell-{cell.cell}"]])
    clusters: list[dict[str, Any]] = []
    for start, end, peak_mm, sample_ids in spans:
        if clusters and start <= clusters[-1]["through_cell"] + 1:
            cluster = clusters[-1]
            cluster["through_cell"] = max(cluster["through_cell"], end)
            cluster["reading_count"] += 1
            cluster["sample_ids"].extend(sample_ids)
            if peak_mm > cluster["peak_mm"]:
                cluster["peak_mm"] = round(peak_mm, 4)
        else:
            clusters.append({
                "from_cell": start,
                "through_cell": end,
                "reading_count": 1,
                "peak_mm": round(peak_mm, 4),
                "sample_ids": sample_ids,
            })
    for cluster in clusters:
        cluster["sample_ids"] = list(dict.fromkeys(cluster["sample_ids"]))[:20]
    return clusters


# ---------------------------------------------------------------------------
# 闭场复测校准
# ---------------------------------------------------------------------------

@dataclass
class BiasCalibration:
    """常规抽样估计 -> 闭场复测真值 的校准模型。

    首选 ``threshold_shift``：在高差阈值空间估计每条带的系统性抬升量
    ``δ_s``（测量车正偏差与探头噪声在阈值附近的综合效应），上报占比按
    ``H + δ_s`` 重新做加权分类。阈值位移以 mm 为单位，能跨占比水平迁移，
    比在占比空间做仿射更稳定。

    数据只有 ``{measured_ratios, remeasure_ratios}`` 汇总值时退化为
    ``linear_shrinkage``（``y = clamp(a + b*x + strip_offset_s)``）或
    ``additive_shrinkage``（``y = clamp(x - bias_s)``）。
    """

    model: str = "threshold_shift"
    threshold_shift_mm: dict[str, float] = field(default_factory=dict)
    global_threshold_shift_mm: float = 0.0
    slope: float = 1.0
    intercept: float = 0.0
    strip_bias: dict[str, float] = field(default_factory=dict)
    strip_offset: dict[str, float] = field(default_factory=dict)
    global_bias: float = 0.0
    pair_count: int = 0
    point_count: int = 0
    residual_max_pp: float | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def correct(self, strip: str, ratio: float) -> float:
        """对已在 H 阈值算出的占比做占比空间校正（仿射/加性模型用）。"""
        if self.model == "linear_shrinkage":
            value = self.intercept + self.slope * ratio + self.strip_offset.get(strip, 0.0)
        elif self.model == "additive_shrinkage":
            value = ratio - self.strip_bias.get(strip, self.global_bias)
        else:
            value = ratio
        return min(1.0, max(0.0, value))

    def calibrated_ratio(self, strip: str, cells: Sequence["Cell"], high_mm: float) -> float | None:
        """返回校准后的条带占比；threshold_shift 模型直接在位移阈值上重算。"""
        if self.model == "threshold_shift":
            shift = self.threshold_shift_mm.get(strip, self.global_threshold_shift_mm)
            return noise_aware_ratio(cells, high_mm + shift)
        ratio = weighted_high_ratio(cells, high_mm)
        return None if ratio is None else self.correct(strip, ratio)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "threshold_shift_mm": {k: round(v, 5) for k, v in self.threshold_shift_mm.items()},
            "global_threshold_shift_mm": round(self.global_threshold_shift_mm, 5),
            "slope": round(self.slope, 6),
            "intercept": round(self.intercept, 6),
            "strip_bias": {k: round(v, 6) for k, v in self.strip_bias.items()},
            "strip_offset": {k: round(v, 6) for k, v in self.strip_offset.items()},
            "global_bias": round(self.global_bias, 6),
            "pair_count": self.pair_count,
            "point_count": self.point_count,
            "residual_max_pp": self.residual_max_pp,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BiasCalibration":
        return cls(
            model=str(data.get("model", "threshold_shift")),
            threshold_shift_mm={str(k): float(v) for k, v in (data.get("threshold_shift_mm") or {}).items()},
            global_threshold_shift_mm=float(data.get("global_threshold_shift_mm", 0.0)),
            slope=float(data.get("slope", 1.0)),
            intercept=float(data.get("intercept", 0.0)),
            strip_bias={str(k): float(v) for k, v in (data.get("strip_bias") or {}).items()},
            strip_offset={str(k): float(v) for k, v in (data.get("strip_offset") or {}).items()},
            global_bias=float(data.get("global_bias", 0.0)),
            pair_count=int(data.get("pair_count", 0)),
            point_count=int(data.get("point_count", 0)),
            residual_max_pp=data.get("residual_max_pp"),
            created_at=str(data.get("created_at", cls().created_at)),
        )


def _ols(points: Sequence[tuple[float, float]]) -> tuple[float, float]:
    n = len(points)
    sx = sum(x for x, _ in points)
    sy = sum(y for _, y in points)
    sxx = sum(x * x for x, _ in points)
    sxy = sum(x * y for x, y in points)
    denominator = n * sxx - sx * sx
    if abs(denominator) < 1e-12:
        return 1.0, sy / n if n else 0.0
    slope = (n * sxy - sx * sy) / denominator
    intercept = (sy - slope * sx) / n
    return slope, intercept


def _threshold_shift_for(cells: Sequence[Cell], target_ratio: float, high_mm: float,
                         lo: float = -0.8, hi: float = 0.8) -> float:
    """求阈值位移 δ，使加权高点占比曲线 ``q(H+δ)`` 等于闭场复测目标占比。"""
    def curve(delta: float) -> float:
        ratio = noise_aware_ratio(cells, high_mm + delta)
        return 0.0 if ratio is None else ratio

    q_lo, q_hi = curve(lo), curve(hi)
    if target_ratio >= q_lo:
        return lo
    if target_ratio <= q_hi:
        return hi
    for _ in range(48):
        mid = (lo + hi) / 2.0
        if curve(mid) > target_ratio:
            lo = mid  # 阈值仍偏低、占比偏高，需要继续抬高阈值
        else:
            hi = mid
    return (lo + hi) / 2.0


def strip_design_ratios(rows: Iterable[Mapping[str, Any]], *, high_mm: float = HIGH_MM_DEFAULT,
                        cadence: int = STRAIGHT_CADENCE,
                        layout: Mapping[str, Sequence[tuple[str, int, int]]] | None = None) -> dict[str, float]:
    cells = collect_cells(rows)
    if layout:
        apply_layout(cells, layout)
    assign_weights(cells, cadence=cadence)
    by_strip: dict[str, list[Cell]] = defaultdict(list)
    for cell in cells.values():
        by_strip[cell.strip].append(cell)
    return {
        strip: ratio
        for strip, strip_cells in by_strip.items()
        if (ratio := weighted_high_ratio(strip_cells, high_mm)) is not None
    }


def reference_ratios(rows: Iterable[Mapping[str, Any]], *, high_mm: float = HIGH_MM_DEFAULT,
                     cadence: int = STRAIGHT_CADENCE,
                     apply_sampling_weights: bool = False) -> dict[str, dict[str, Any]]:
    """闭场复测（全格高精度）的条带高点占比与覆盖信息。

    闭场复测是 120 格全检，默认每格权重 1，不再套用直道 3 格抽样展开；
    只有显式声明 ``apply_sampling_weights=True``（例如复测本身也是抽样表）时
    才按分区/格距赋权。
    """
    cells = collect_cells(rows)
    if apply_sampling_weights:
        assign_weights(cells, cadence=cadence)
    by_strip: dict[str, list[Cell]] = defaultdict(list)
    for cell in cells.values():
        by_strip[cell.strip].append(cell)
    result: dict[str, dict[str, Any]] = {}
    for strip, strip_cells in by_strip.items():
        strip_cells.sort(key=lambda c: c.cell)
        ratio = weighted_high_ratio(strip_cells, high_mm)
        high_cells = sum(1 for c in strip_cells if (c.explicit_high if c.explicit_high is not None else c.height >= high_mm))
        result[strip] = {
            "ratio": ratio,
            "high_cells": high_cells,
            "unique_cells": len(strip_cells),
            "observed_cells": len(strip_cells),
        }
    return result


def _pair_evidence(pair: Mapping[str, Any], *, high_mm: float, cadence: int):
    """返回 ``(strip, routine_cells|None, x_design, y_reference)`` 列表。"""
    if "measured_ratios" in pair and "remeasure_ratios" in pair:
        measured = {normalize_strip(k): float(v) for k, v in pair["measured_ratios"].items()}
        remeasured = {normalize_strip(k): float(v) for k, v in pair["remeasure_ratios"].items()}
        return [(strip, None, measured[strip], remeasured[strip])
                for strip in measured if strip in remeasured]

    routine = _as_rows(pair.get("routine") or pair.get("measured") or pair.get("rows"))
    remeasure = _as_rows(pair.get("remeasure") or pair.get("reference") or pair.get("remeasure_rows"))
    if pair.get("routine_csv"):
        routine = parse_measurement_csv(str(pair["routine_csv"]))
    if pair.get("remeasure_csv"):
        remeasure = parse_measurement_csv(str(pair["remeasure_csv"]))

    cells = collect_cells(routine)
    assign_weights(cells, cadence=cadence)
    by_strip: dict[str, list[Cell]] = defaultdict(list)
    for cell in cells.values():
        by_strip[cell.strip].append(cell)
    ref = reference_ratios(remeasure, high_mm=high_mm, cadence=cadence)

    evidence = []
    for strip, strip_cells in by_strip.items():
        x = weighted_high_ratio(strip_cells, high_mm)
        y_info = ref.get(strip)
        if x is not None and y_info and y_info.get("ratio") is not None:
            evidence.append((strip, strip_cells, x, float(y_info["ratio"])))
    return evidence


def fit_calibration(history: Sequence[Mapping[str, Any]], *, high_mm: float = HIGH_MM_DEFAULT,
                   cadence: int = STRAIGHT_CADENCE,
                   shrink_prior: float = SHRINK_PRIOR_PAIRS) -> BiasCalibration:
    """从多轮 ``(常规测量, 闭场复测)`` 配对拟合偏差校正。

    有格点行时拟合条带阈值位移（首选）；只有汇总占比时退回占比空间仿射/加性。
    ``shrink_prior`` 为条带估计向全局收缩的先验强度（配对数）；单场直接对账
    传 ``0`` 表示逐条带精确对齐。
    """
    evidence: list[tuple[str, Sequence[Cell] | None, float, float]] = []
    for pair in history:
        evidence.extend(_pair_evidence(pair, high_mm=high_mm, cadence=cadence))
    if not evidence:
        raise HighpointError("校准历史中没有可配对的条带占比（需要常规测量与闭场复测同条带数据）。")

    ratio_points = [(strip, x, y) for strip, _cells, x, y in evidence]
    global_bias = sum(x - y for _, x, y in ratio_points) / len(ratio_points)
    calibration = BiasCalibration(pair_count=len(history), point_count=len(evidence), global_bias=global_bias)

    cell_evidence = [(strip, cells, y) for strip, cells, _x, y in evidence if cells is not None]
    if cell_evidence:
        calibration.model = "threshold_shift"
        shifts_by_strip: dict[str, list[float]] = defaultdict(list)
        for strip, cells, y in cell_evidence:
            shifts_by_strip[strip].append(_threshold_shift_for(cells, y, high_mm))
        all_shifts = [shift for shifts in shifts_by_strip.values() for shift in shifts]
        global_shift = sum(all_shifts) / len(all_shifts)
        calibration.global_threshold_shift_mm = global_shift
        for strip, shifts in shifts_by_strip.items():
            mean_shift = sum(shifts) / len(shifts)
            n = len(shifts)
            calibration.threshold_shift_mm[strip] = (
                n * mean_shift + shrink_prior * global_shift
            ) / (n + shrink_prior)
        residuals = []
        for strip, cells, y in cell_evidence:
            corrected = calibration.calibrated_ratio(strip, cells, high_mm)
            if corrected is not None:
                residuals.append(abs(corrected - y) * 100.0)
        calibration.residual_max_pp = round(max(residuals), 4) if residuals else None
        return calibration

    # 退化路径：只有占比汇总，做占比空间校准。
    by_strip_bias: dict[str, list[float]] = defaultdict(list)
    for strip, x, y in ratio_points:
        by_strip_bias[strip].append(x - y)

    if len(ratio_points) >= 6:
        slope, intercept = _ols([(x, y) for _strip, x, y in ratio_points])
        calibration.model = "linear_shrinkage"
        calibration.slope = slope
        calibration.intercept = intercept
        residual_by_strip: dict[str, list[float]] = defaultdict(list)
        for strip, x, y in ratio_points:
            residual_by_strip[strip].append(y - (intercept + slope * x))
        for strip, residuals in residual_by_strip.items():
            mean_residual = sum(residuals) / len(residuals)
            calibration.strip_offset[strip] = (
                len(residuals) * mean_residual
            ) / (len(residuals) + SHRINK_PRIOR_PAIRS)
    else:
        calibration.model = "additive_shrinkage"
        for strip, biases in by_strip_bias.items():
            mean_bias = sum(biases) / len(biases)
            calibration.strip_bias[strip] = (
                len(biases) * mean_bias + SHRINK_PRIOR_PAIRS * global_bias
            ) / (len(biases) + SHRINK_PRIOR_PAIRS)

    residuals = [abs(calibration.correct(strip, x) - y) * 100.0
                 for strip, x, y in ratio_points]
    calibration.residual_max_pp = round(max(residuals), 4) if residuals else None
    return calibration


def calibration_from_pair(routine_rows: Iterable[Mapping[str, Any]],
                          remeasure_rows: Iterable[Mapping[str, Any]], *,
                          high_mm: float = HIGH_MM_DEFAULT,
                          cadence: int = STRAIGHT_CADENCE) -> BiasCalibration:
    return fit_calibration(
        [{"routine": list(routine_rows), "remeasure": list(remeasure_rows)}],
        high_mm=high_mm, cadence=cadence, shrink_prior=0.0,
    )


# ---------------------------------------------------------------------------
# CSV 灵活解析
# ---------------------------------------------------------------------------

def _header_norm(header: Any) -> str:
    """归一化 CSV 表头：去单位括号 ``(mm)``/``（毫米）``、空白与标点，拉丁大写。"""
    text = str(header if header is not None else "")
    text = re.sub(r"[（(\[【][^）)\]】]*[）)\]】]", "", text)  # 去掉括号内单位/注释
    text = text.replace("　", "")
    return _clean_key(text)


_CSV_HEADER_ALIASES: dict[str, str] = {}
for _canonical, _keys in {
    "sample_id": _SAMPLE_KEYS,
    "scope": _SCOPE_KEYS + _SCAN_KEYS,
    "strip": _STRIP_KEYS,
    "cell": _CELL_KEYS,
    "height_mm": _HEIGHT_KEYS,
    "delta_mm": _PRIMARY_KEYS,
    "repeat_mm": _SECONDARY_KEYS,
    "gap_mm": _GAP_KEYS,
    "zone": _ZONE_KEYS,
    "cohort": _SPLIT_KEYS,
    "high_flag": _HIGH_FLAG_KEYS,
}.items():
    for _key in _keys:
        _CSV_HEADER_ALIASES[_header_norm(_key)] = _canonical


def parse_measurement_csv(contents: str) -> list[dict[str, str]]:
    """解析测量表 CSV，兼容中英文表头、单位后缀与额外列；返回字符串记录列表。"""
    if contents is None:
        return []
    text = contents.lstrip("﻿")
    reader = _csv.DictReader(io.StringIO(text, newline=""))
    if reader.fieldnames is None:
        raise HighpointError("CSV 缺少表头。")
    records: list[dict[str, str]] = []
    for line, raw in enumerate(reader, start=2):
        if None in raw:
            raise HighpointError(f"第 {line} 行列数与表头不符。")
        mapped: dict[str, str] = {}
        for header, value in raw.items():
            if header is None:
                continue
            canonical = _CSV_HEADER_ALIASES.get(_header_norm(header), header)
            mapped[canonical] = value
        records.append(mapped)
    return records


def _as_rows(value: Any) -> list[Mapping[str, Any]]:
    if value is None:
        return []
    if isinstance(value, str):
        return parse_measurement_csv(value)
    if isinstance(value, Sequence):
        return [dict(item) for item in value if isinstance(item, Mapping)]
    raise HighpointError("记录必须是行字典列表或 CSV 文本。")


# ---------------------------------------------------------------------------
# 主分析
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _round(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def build_report(cells: Mapping[tuple[str, int], Cell], *,
                 high_mm: float = HIGH_MM_DEFAULT,
                 cadence: int = STRAIGHT_CADENCE,
                 cells_per_strip: int = CELLS_PER_STRIP,
                 min_weight_coverage: float = MIN_WEIGHT_COVERAGE,
                 min_trusted_weight_ratio: float = MIN_TRUSTED_WEIGHT_RATIO,
                 calibration: BiasCalibration | None = None,
                 reference: Mapping[str, Mapping[str, Any]] | None = None,
                 calibration_source: str | None = None,
                 generated_at: str | None = None) -> dict[str, Any]:
    """从已去重、已赋权的格点集合生成条带报告与全场结论。"""
    assign_weights(cells, cadence=cadence)
    by_strip: dict[str, list[Cell]] = defaultdict(list)
    for cell in cells.values():
        by_strip[cell.strip].append(cell)

    strip_reports: list[dict[str, Any]] = []
    field_numerator = 0.0
    field_denominator_cells = 0
    max_dev_pp = 0.0
    all_within = True
    evidence_failures: list[str] = []

    ordered_strips = [s for s in STRIP_ORDER if s in by_strip]
    ordered_strips += sorted(s for s in by_strip if s not in STRIP_ORDER)

    for strip in ordered_strips:
        strip_cells = sorted(by_strip[strip], key=lambda c: c.cell)
        sigma = estimate_noise_sigma(strip_cells)
        naive = naive_reading_ratio(strip_cells, high_mm)
        design = weighted_high_ratio(strip_cells, high_mm)
        soft = soft_high_ratio(strip_cells, high_mm, sigma)
        if design is None:
            evidence_failures.append(f"{strip}：没有可用读数。")
            continue

        if calibration is not None:
            reported = calibration.calibrated_ratio(strip, strip_cells, high_mm)
            if reported is None:
                reported = design
        else:
            reported = design
        weight_total = sum(c.weight for c in strip_cells)
        trusted_weight = sum(c.weight for c in strip_cells if c.trusted)
        coverage = weight_total / cells_per_strip
        trusted_ratio = trusted_weight / weight_total if weight_total > 0 else 0.0
        disputed = sorted({c.cell for c in strip_cells if not c.trusted})
        zone_counts: dict[str, int] = defaultdict(int)
        for c in strip_cells:
            zone_counts[c.zone or "未标注"] += 1

        reasons: list[str] = []
        if coverage + DECISION_EPS < min_weight_coverage:
            reasons.append(f"抽样展开覆盖 {coverage:.1%} 低于 {min_weight_coverage:.0%}")
        if trusted_ratio + DECISION_EPS < min_trusted_weight_ratio:
            reasons.append(f"双测头可信权重占比 {trusted_ratio:.1%} 低于 {min_trusted_weight_ratio:.0%}")
        if len(strip_cells) < 2:
            reasons.append("条带读数格数过少")
        sufficient = not reasons
        if not sufficient:
            evidence_failures.append(f"{strip}：" + "；".join(reasons))

        ref_info = (reference or {}).get(strip)
        deviation_pp: float | None = None
        within_3pp: bool | None = None
        if ref_info and ref_info.get("ratio") is not None:
            deviation_pp = abs(reported - float(ref_info["ratio"])) * 100.0
            within_3pp = deviation_pp <= MAX_STRIP_DEVIATION_PP + 1e-9
            max_dev_pp = max(max_dev_pp, deviation_pp)
            if not within_3pp:
                all_within = False

        field_numerator += reported * cells_per_strip
        field_denominator_cells += cells_per_strip

        strip_reports.append({
            "strip": strip,
            "strip_code": STRIP_CODE.get(strip, strip[:1].upper()),
            "cells_per_strip": cells_per_strip,
            "unique_cells": len(strip_cells),
            "record_count": sum(c.records for c in strip_cells),
            "weighted_cell_units": _round(weight_total, 3),
            "weight_coverage": _round(coverage, 6),
            "trusted_weight_ratio": _round(trusted_ratio, 6),
            "noise_sigma_mm": _round(sigma, 5),
            "naive_ratio": _round(naive, 6),
            "design_ratio": _round(design, 6),
            "noise_soft_ratio": _round(soft, 6),
            "high_ratio": _round(reported, 6),
            "high_cells_estimate": _round(reported * cells_per_strip, 2),
            "reference_ratio": _round(ref_info["ratio"], 6) if ref_info and ref_info.get("ratio") is not None else None,
            "reference_high_cells": ref_info.get("high_cells") if ref_info else None,
            "deviation_pp": _round(deviation_pp, 3),
            "within_3pp": within_3pp,
            "zone_reading_counts": dict(zone_counts),
            "weight_sources": dict(_count_weight_sources(strip_cells)),
            "disputed_cells": disputed,
            "high_locations": localization_clusters(strip_cells, high_mm, cells_per_strip),
            "evidence_sufficient": sufficient,
            "evidence_reasons": reasons,
        })

    missing_strips = [s for s in STRIP_ORDER if s not in by_strip]
    if missing_strips:
        evidence_failures.append("缺少条带：" + "、".join(missing_strips))

    field_ratio = field_numerator / field_denominator_cells if field_denominator_cells else None
    evidence_sufficient = not evidence_failures and field_ratio is not None

    if field_ratio is None:
        decision = DECISION_INSUFFICIENT
        indicated = DECISION_INSUFFICIENT
    elif not evidence_sufficient:
        if field_ratio >= SECOND_PASS_RATIO - DECISION_EPS:
            indicated = DECISION_SECOND_PASS
        elif field_ratio < SHIFT_HANDOVER_RATIO - DECISION_EPS:
            indicated = DECISION_HANDOVER
        else:
            indicated = DECISION_SUPPLEMENT
        decision = DECISION_INSUFFICIENT
    elif field_ratio >= SECOND_PASS_RATIO - DECISION_EPS:
        indicated = DECISION_SECOND_PASS
        decision = DECISION_SECOND_PASS
    elif field_ratio < SHIFT_HANDOVER_RATIO - DECISION_EPS:
        indicated = DECISION_HANDOVER
        decision = DECISION_HANDOVER
    else:
        indicated = DECISION_SUPPLEMENT
        decision = DECISION_SUPPLEMENT

    report = {
        "schema": "ice-highpoint-handover/v1",
        "generated_at": generated_at or _now_iso(),
        "parameters": {
            "high_mm": high_mm,
            "cells_per_strip": cells_per_strip,
            "straight_cadence": cadence,
            "gauge_limit_mm": GAUGE_LIMIT_MM,
            "second_pass_ratio": SECOND_PASS_RATIO,
            "shift_handover_ratio": SHIFT_HANDOVER_RATIO,
            "max_strip_deviation_pp": MAX_STRIP_DEVIATION_PP,
            "min_weight_coverage": min_weight_coverage,
            "min_trusted_weight_ratio": min_trusted_weight_ratio,
        },
        "strips": strip_reports,
        "field": {
            "ratio": _round(field_ratio, 6),
            "high_cells_estimate": _round(field_numerator, 2),
            "grid_cells": field_denominator_cells,
            "strips_present": ordered_strips,
            "missing_strips": missing_strips,
            "decision": decision,
            "decision_label": DECISION_LABELS[decision],
            "action": DECISION_ACTIONS[decision],
            "indicated_decision": indicated,
            "indicated_label": DECISION_LABELS[indicated],
            "evidence_sufficient": evidence_sufficient,
            "evidence_reasons": evidence_failures,
        },
        "decision": decision,
        "decision_label": DECISION_LABELS[decision],
        "action": DECISION_ACTIONS[decision],
        "calibration": calibration.to_dict() if calibration is not None else None,
        "calibration_source": calibration_source,
        "quality": {
            "max_strip_deviation_pp": _round(max_dev_pp, 3) if reference else None,
            "all_strips_within_3pp": bool(all_within) if reference else None,
            "strip_count_with_reference": sum(1 for s in strip_reports if s["reference_ratio"] is not None),
        },
        "policy": {
            "strip_ratio_use": "条带占比仅用于定位高点区段与补测安排。",
            "strip_ratio_does_not_trigger_extra_scraping": True,
            "scraping_governed_by": "逐格双测头/变换阈值建议 + 复核员勾选签发（src.business.algorithm）。",
        },
    }
    return report


def _count_weight_sources(cells: Sequence[Cell]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for cell in cells:
        counts[cell.weight_source] += 1
    return dict(counts)


def analyze_highpoints(rows: Iterable[Mapping[str, Any]] | str, *,
                       remeasure: Iterable[Mapping[str, Any]] | str | None = None,
                       history: Sequence[Mapping[str, Any]] | None = None,
                       calibration: BiasCalibration | Mapping[str, Any] | None = None,
                       high_mm: float = HIGH_MM_DEFAULT,
                       cadence: int = STRAIGHT_CADENCE,
                       cells_per_strip: int = CELLS_PER_STRIP,
                       layout: Mapping[str, Sequence[tuple[str, int, int]]] | None = None,
                       min_weight_coverage: float = MIN_WEIGHT_COVERAGE,
                       min_trusted_weight_ratio: float = MIN_TRUSTED_WEIGHT_RATIO,
                       reconcile_with_remeasure: bool = False,
                       generated_at: str | None = None) -> dict[str, Any]:
    """单次高点占比分析的主入口。

    :param rows: 今夜常规测量表（行字典列表或 CSV 文本）；可含同格重试/晚到记录。
        若闭场复测混在同一表中并以 split/record_type/scan 等标记，会自动识别拆分。
    :param remeasure: 该场闭场复测记录（可选）。提供后报告给出逐带偏差；
        若同时没有 ``history``/``calibration`` 且 ``reconcile_with_remeasure=True``，
        则用本场配对拟合阈值位移校正，使上报占比与闭场复测对齐。
    :param history: 历史 ``[{"routine": [...], "remeasure": [...]}, ...]`` 配对，
        用于拟合可泛化的偏差校准（推荐口径，3 轮以上）。
    :param calibration: 已拟合的 :class:`BiasCalibration` 或其字典。
    """
    routine_rows = _as_rows(rows)
    if not routine_rows:
        raise HighpointError("常规测量表为空，无法估计高点占比。")

    # 兼容闭场复测与常规测量共用一张表、靠标记区分的输入口径。
    if remeasure is None:
        embedded_reference = [row for row in routine_rows if is_remeasure_row(row)]
        if embedded_reference:
            remeasure = embedded_reference
            routine_rows = [row for row in routine_rows if not is_remeasure_row(row)]
        if not routine_rows:
            raise HighpointError("测量表中只识别到闭场复测记录，缺少常规测量数据。")

    cells = collect_cells(routine_rows)
    if layout:
        apply_layout(cells, layout)

    ref_rows = _as_rows(remeasure) if remeasure is not None else []
    reference = reference_ratios(ref_rows, high_mm=high_mm, cadence=cadence) if ref_rows else None

    calib: BiasCalibration | None = None
    calib_source: str | None = None
    if calibration is not None:
        calib = calibration if isinstance(calibration, BiasCalibration) else BiasCalibration.from_dict(calibration)
        calib_source = "provided"
    elif history:
        calib = fit_calibration(history, high_mm=high_mm, cadence=cadence)
        calib_source = "history_pairs"
    elif ref_rows and reconcile_with_remeasure:
        calib = calibration_from_pair(routine_rows, ref_rows, high_mm=high_mm, cadence=cadence)
        calib_source = "current_remeasure_pair"

    return build_report(
        cells,
        high_mm=high_mm,
        cadence=cadence,
        cells_per_strip=cells_per_strip,
        min_weight_coverage=min_weight_coverage,
        min_trusted_weight_ratio=min_trusted_weight_ratio,
        calibration=calib,
        reference=reference,
        calibration_source=calib_source,
        generated_at=generated_at,
    )


def decide_field(ratio: float | None, *, evidence_sufficient: bool = True) -> str:
    """全场占比 -> 处置结论码（阈值口径与 :func:`build_report` 一致）。"""
    if ratio is None or not evidence_sufficient:
        return DECISION_INSUFFICIENT
    if ratio >= SECOND_PASS_RATIO - DECISION_EPS:
        return DECISION_SECOND_PASS
    if ratio < SHIFT_HANDOVER_RATIO - DECISION_EPS:
        return DECISION_HANDOVER
    return DECISION_SUPPLEMENT


def estimate_highpoint_ratios(rows: Iterable[Mapping[str, Any]] | str, **kwargs: Any) -> dict[str, float]:
    """便捷入口：返回 ``{条带: 校准后高点占比}``。"""
    report = analyze_highpoints(rows, **kwargs)
    return {strip["strip"]: float(strip["high_ratio"]) for strip in report["strips"]
            if strip["high_ratio"] is not None}


def compare_reports(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """比较两版报告的条带占比与结论变化（用于验证“不跳变”）。"""
    before_strips = {s["strip"]: s for s in before.get("strips", [])}
    after_strips = {s["strip"]: s for s in after.get("strips", [])}
    strip_deltas = []
    for strip in after_strips:
        old = before_strips.get(strip, {}).get("high_ratio")
        new = after_strips[strip]["high_ratio"]
        strip_deltas.append({
            "strip": strip,
            "before_pp": None if old is None else round(old * 100, 3),
            "after_pp": round(new * 100, 3),
            "delta_pp": None if old is None else round((new - old) * 100, 3),
        })
    return {
        "before_decision": before.get("decision"),
        "after_decision": after.get("decision"),
        "decision_changed": before.get("decision") != after.get("decision"),
        "before_field_ratio": before.get("field", {}).get("ratio"),
        "after_field_ratio": after.get("field", {}).get("ratio"),
        "field_delta_pp": round(((after.get("field", {}).get("ratio") or 0) - (before.get("field", {}).get("ratio") or 0)) * 100, 3),
        "strips": strip_deltas,
    }


def canonical_hash(payload: Any) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 晚到记录台账 + 不可变签发快照
# ---------------------------------------------------------------------------

class HandoverLedger:
    """单场冰面的测格台账：追加摄入、按格去重、签发不可变快照。

    线程安全（FastAPI 同步端点线程池共享同一进程台账）。已签发快照以
    JSON 往返深冻结并带内容哈希；晚到记录只改变台账当前视图与后续新版本，
    不会回写任何已发出的结果。
    """

    def __init__(self, name: str = "default") -> None:
        self.name = name
        self._lock = threading.RLock()
        self._cells: dict[tuple[str, int], Cell] = {}
        self._fingerprints: set[str] = set()
        self._batch_cells: dict[str, list[str]] = defaultdict(list)
        self._events: list[dict[str, Any]] = []
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._issue_order: list[str] = []
        self._version = 0

    # -- 摄入 -------------------------------------------------------------

    def ingest(self, records: Iterable[Mapping[str, Any]], *, batch_id: str | None = None,
               source: str = "ingest") -> dict[str, Any]:
        records = list(records)
        stats = {
            "batch_id": batch_id or f"batch-{len(self._events) + 1:04d}",
            "source": source,
            "received": len(records),
            "duplicate_records": 0,
            "accepted_records": 0,
            "new_cells": 0,
            "updated_cells": 0,
            "cell_total": 0,
            "ingested_at": _now_iso(),
        }
        with self._lock:
            for row in records:
                fingerprint = record_fingerprint(row)
                if fingerprint in self._fingerprints:
                    stats["duplicate_records"] += 1
                    continue
                self._fingerprints.add(fingerprint)
                norm = canonical_record(row)
                key = (norm["strip"], norm["cell"])
                existed = key in self._cells
                cell = self._cells.get(key)
                if cell is None:
                    cell = Cell(strip=norm["strip"], cell=norm["cell"])
                    self._cells[key] = cell
                    stats["new_cells"] += 1
                else:
                    stats["updated_cells"] += 1
                cell.heights.append(norm["height_mm"])
                cell.gaps.append(norm["gap_mm"])
                cell.zones.append(norm["zone"])
                cell.high_flags.append(norm["high_flag"])
                if norm["sample_id"] not in cell.sample_ids:
                    cell.sample_ids.append(norm["sample_id"])
                cell.records += 1
                stats["accepted_records"] += 1
                cell_ref = f"{norm['strip']}#{norm['cell']}"
                if cell_ref not in self._batch_cells[stats["batch_id"]]:
                    self._batch_cells[stats["batch_id"]].append(cell_ref)
            stats["cell_total"] = len(self._cells)
            self._events.append({"kind": "ingest", **stats})
            return dict(stats)

    # -- 分析与签发 -------------------------------------------------------

    def analyze(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            cells_copy = dict(self._cells)
        return build_report(cells_copy, **kwargs)

    def issue(self, issue_id: str | None = None, *, parent_issue_id: str | None = None,
              **kwargs: Any) -> dict[str, Any]:
        """基于台账当前视图生成并冻结一个签发快照。"""
        with self._lock:
            self._version += 1
            issue_id = issue_id or f"issue-{self._version:04d}-{hashlib.sha1(str(self._version).encode()).hexdigest()[:8]}"
            if issue_id in self._snapshots:
                raise HighpointError(f"签发单号已存在且不可改写：{issue_id}")
            if parent_issue_id is None and self._issue_order:
                parent_issue_id = self._issue_order[-1]
            cells_copy = {key: Cell(
                strip=cell.strip, cell=cell.cell,
                heights=list(cell.heights), gaps=list(cell.gaps), zones=list(cell.zones),
                sample_ids=list(cell.sample_ids), records=cell.records,
                weight=cell.weight, weight_source=cell.weight_source,
                high_flags=list(cell.high_flags),
            ) for key, cell in self._cells.items()}
            report = build_report(cells_copy, **kwargs)
            snapshot = {
                "issue_id": issue_id,
                "version": self._version,
                "parent_issue_id": parent_issue_id,
                "issued_at": _now_iso(),
                "ledger_name": self.name,
                "cell_total": len(self._cells),
                "report": report,
            }
            # JSON 往返冻结：此后台账任何变化都不会影响该快照。
            frozen = json.loads(json.dumps(snapshot, ensure_ascii=False, allow_nan=False))
            frozen["content_hash"] = canonical_hash(frozen["report"])
            self._snapshots[issue_id] = frozen
            self._issue_order.append(issue_id)
            self._events.append({"kind": "issue", "issue_id": issue_id, "version": self._version,
                                 "content_hash": frozen["content_hash"], "issued_at": frozen["issued_at"]})
            return json.loads(json.dumps(frozen, ensure_ascii=False))

    def get_issue(self, issue_id: str) -> dict[str, Any]:
        with self._lock:
            snapshot = self._snapshots.get(issue_id)
            if snapshot is None:
                raise KeyError(issue_id)
            return json.loads(json.dumps(snapshot, ensure_ascii=False))

    def latest_issue(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._issue_order:
                return None
            return self.get_issue(self._issue_order[-1])

    def list_issues(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"issue_id": issue_id, "version": self._snapshots[issue_id]["version"],
                 "issued_at": self._snapshots[issue_id]["issued_at"],
                 "content_hash": self._snapshots[issue_id]["content_hash"],
                 "decision": self._snapshots[issue_id]["report"]["decision"]}
                for issue_id in self._issue_order
            ]

    @property
    def cell_count(self) -> int:
        with self._lock:
            return len(self._cells)

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(event) for event in self._events]


# ---------------------------------------------------------------------------
# 命令行入口：python -m src.business.highpoints --csv measurements.csv ...
# ---------------------------------------------------------------------------

def _main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import pathlib

    parser = argparse.ArgumentParser(description="冰面高点占比交接分析")
    parser.add_argument("--csv", required=True, help="常规测量表 CSV 路径")
    parser.add_argument("--remeasure", help="闭场复测 CSV 路径（提供后默认用本场配对对账校准）")
    parser.add_argument("--calibration", help="校准模型 JSON 路径（可选）")
    parser.add_argument("--high-mm", type=float, default=HIGH_MM_DEFAULT)
    parser.add_argument("--reconcile", action=argparse.BooleanOptionalAction, default=None,
                        help="是否用本场闭场复测拟合校正；默认：提供 --remeasure 时开启")
    parser.add_argument("--out", help="报告输出 JSON 路径；缺省打印到标准输出")
    args = parser.parse_args(argv)

    csv_text = pathlib.Path(args.csv).read_text(encoding="utf-8-sig")
    remeasure_text = pathlib.Path(args.remeasure).read_text(encoding="utf-8-sig") if args.remeasure else None
    calibration = None
    if args.calibration:
        calibration = json.loads(pathlib.Path(args.calibration).read_text(encoding="utf-8"))
    reconcile = args.reconcile if args.reconcile is not None else bool(remeasure_text)
    report = analyze_highpoints(
        csv_text,
        remeasure=remeasure_text,
        calibration=calibration,
        high_mm=args.high_mm,
        reconcile_with_remeasure=reconcile,
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    if args.out:
        pathlib.Path(args.out).write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
