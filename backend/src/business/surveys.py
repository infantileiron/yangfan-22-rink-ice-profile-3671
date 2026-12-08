from collections import defaultdict

FIT = "拟合"
HOLDOUT = "留出"
SHIFT = "待排程"
GAUGE_LIMIT_MM = 0.25


def gauge_gap(row):
    return round(abs(row["delta_mm"] - row["repeat_mm"]), 6)


def mean_height(row):
    return (row["delta_mm"] + row["repeat_mm"]) / 2


def split_surveys(rows):
    cohorts = defaultdict(list)
    seen_cells = set()
    scan_cohort = {}
    for row in rows:
        scan, split = row["scan_id"], row["split"]
        if scan_cohort.setdefault(scan, split) != split:
            raise ValueError(f"测次 {scan} 不能同时用于拟合、留出或待排程。")
        if int(row["cell"]) != row["cell"]:
            raise ValueError(f"样点 {row['sample_id']} 的格号必须是整数。")
        key = (scan, row["strip"], int(row["cell"]))
        if key in seen_cells:
            raise ValueError(f"测次 {scan} 的 {row['strip']} {row['cell']:g} 格重复。")
        seen_cells.add(key)
        cohorts[split].append(row)

    fit = reliable_points(cohorts[FIT], 24, "拟合")
    holdout = reliable_points(cohorts[HOLDOUT], 8, "留出")
    candidates = cohorts[SHIFT]
    if not candidates:
        raise ValueError("至少需要一个待排程测格。")
    return fit, holdout, candidates


def reliable_points(rows, minimum, label):
    values = [mean_height(row) for row in rows if gauge_gap(row) <= GAUGE_LIMIT_MM]
    if len(values) < minimum:
        raise ValueError(f"{label}测次至少需要 {minimum} 个双测头差值不超过 0.25 mm 的格。")
    if max(values) - min(values) <= 1e-6:
        raise ValueError(f"{label}测次的可信高度没有足够变化，无法评估偏度。")
    return values
