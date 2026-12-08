from random import Random

STRIPS = (("E", "东侧"), ("M", "中线"), ("W", "西侧"))


def point(code, split, scan, strip, cell, primary, secondary):
    return {
        "sample_id": f"SW-{code}",
        "split": split,
        "scan_id": scan,
        "strip": strip,
        "cell": cell,
        "delta_mm": round(primary, 3),
        "repeat_mm": round(secondary, 3),
    }


def demo_rows():
    rng = Random(2292026)
    rows = []
    for scan_index in range(1, 6):
        split = "拟合" if scan_index < 4 else "留出"
        scan = f"SW-1129-H{scan_index:02}"
        for strip_code, strip in STRIPS:
            for cell in range(1, 17):
                typical_height = min(2.1, rng.lognormvariate(-1.2, 0.85)) - 0.43
                primary = typical_height + rng.gauss(0, 0.024)
                secondary = typical_height + rng.gauss(0, 0.024)
                rows.append(point(f"H{scan_index:02}-{strip_code}{cell:02}", split, scan, strip, cell, primary, secondary))

    readings = {
        "E": ((0.10, 0.12), (1.92, 1.90), (1.55, 1.60), (-0.83, -0.81), (2.1, 2.06)),
        "M": ((0.19, 0.13), (1.20, 0.46), (0.03, 0.06), (1.55, 1.54), (1.70, 1.67)),
        "W": ((0.03, 0.05), (-0.62, -0.66), (0.15, 0.17), (1.38, 1.43), (-0.21, -0.24)),
    }
    for strip_code, strip in STRIPS:
        for cell, (primary, secondary) in enumerate(readings[strip_code], 1):
            rows.append(point(f"N-{strip_code}{cell:02}", "待排程", "SW-1129-N", strip, cell, primary, secondary))
    return rows
