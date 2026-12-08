from .surveys import GAUGE_LIMIT_MM, gauge_gap, mean_height

SCRAPE = "计划刮冰"
FILL = "低洼补冰"
RESURVEY = "重测网格"
CHECK_HIGH = "高点复核"
ROUTINE = "常规巡检"

LOW_POINT_MM = -0.55
MIN_SCRAPE_MM = 0.35
VISIBLE_HIGH_MM = 0.85


def assess_cell(row, score, scrape_z):
    height = round(mean_height(row), 6)
    gap = gauge_gap(row)
    if gap > GAUGE_LIMIT_MM:
        decision = RESURVEY
    elif height <= LOW_POINT_MM:
        decision = FILL
    elif height >= MIN_SCRAPE_MM and score >= scrape_z:
        decision = SCRAPE
    elif height >= VISIBLE_HIGH_MM:
        decision = CHECK_HIGH
    else:
        decision = ROUTINE
    return {
        "sample_id": row["sample_id"],
        "scan_id": row["scan_id"],
        "strip": row["strip"],
        "cell": int(row["cell"]),
        "mean_mm": round(height, 4),
        "gauge_difference_mm": round(gap, 4),
        "transformed_z": round(float(score), 4),
        "decision": decision,
    }
