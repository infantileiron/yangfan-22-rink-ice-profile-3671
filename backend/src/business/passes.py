from itertools import groupby

from .reinspection import CHECK_HIGH, FILL, RESURVEY, SCRAPE

STRIP_ORDER = {"东侧": 0, "中线": 1, "西侧": 2}
FOLLOW_UP_ORDER = (RESURVEY, FILL, CHECK_HIGH)


def position(row):
    return row["scan_id"], STRIP_ORDER[row["strip"]], row["cell"]


def summarize_segment(cells):
    first = cells[0]
    peak = max(cells, key=lambda row: row["mean_mm"])
    return {
        "scan_id": first["scan_id"],
        "strip": first["strip"],
        "from_cell": first["cell"],
        "through_cell": cells[-1]["cell"],
        "sample_ids": [row["sample_id"] for row in cells],
        "peak_sample_id": peak["sample_id"],
        "peak_mm": peak["mean_mm"],
    }


def scraper_segments(rows):
    selected = sorted((row for row in rows if row["decision"] == SCRAPE), key=position)
    segments = []
    for _, strip_rows in groupby(selected, key=lambda row: position(row)[:2]):
        # The difference between the physical cell and sequential index is constant on each uninterrupted segment.
        for _, group in groupby(enumerate(strip_rows), key=lambda item: item[1]["cell"] - item[0]):
            segments.append(summarize_segment([row for _, row in group]))
    return segments


def shift_plan(rows, approved_sample_ids):
    ordered = sorted(rows, key=position)
    approved = set(approved_sample_ids)
    return {
        "rows": ordered,
        "suggested_scraper_segments": scraper_segments(ordered),
        "approved_scraper_segments": scraper_segments(row for row in ordered if row["sample_id"] in approved),
        "follow_up_queues": [
            {"action": action, "sample_ids": [row["sample_id"] for row in ordered if row["decision"] == action]}
            for action in FOLLOW_UP_ORDER
        ],
    }
