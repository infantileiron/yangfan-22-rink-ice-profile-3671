from .passes import position, scraper_segments
from .reinspection import RESURVEY, assess_cell
from .surveys import mean_height, split_surveys
from .transforms import fit_reference, skewness, transformed_scores
from .highpoints import analyze_highpoints


def analyze(rows, parameter):
    fit, holdout, candidates = split_surveys(rows)
    model = fit_reference(fit)
    holdout_scores = transformed_scores(model, holdout)
    scores = transformed_scores(model, [mean_height(point) for point in candidates])
    output = sorted(
        (assess_cell(point, score, parameter) for point, score in zip(candidates, scores)),
        key=position,
    )
    segments = scraper_segments(output)
    remeasure = sum(row["decision"] == RESURVEY for row in output)
    result = {
        "summary": f"{len(output)} 格待交接，共形成 {len(segments)} 段模拟刮程，{remeasure} 格须重测。",
        "rows": output,
        "metrics": [
            {"label": "训练可信格数", "value": len(fit)},
            {"label": "独立留出可信格数", "value": len(holdout)},
            {"label": "Yeo–Johnson λ", "value": round(float(model.lambdas_[0]), 5)},
            {"label": "留出原始偏度", "value": skewness(holdout)},
            {"label": "留出变换偏度", "value": skewness(holdout_scores)},
            {"label": "相邻高点刮程段数", "value": len(segments)},
        ],
        "notes": [
            "方向取决于实测高差的正负，变换分数用于模拟高点排程。留出数据不参与拟合。",
            "复测点的分数仅保留作为记录，双测头差值优先决定分流。",
            "刮程只表达同一条带可连续复核的格。交接端点单独列出签发后覆盖的区段。",
        ],
    }
    # 附加：按条带的冰面高点占比交接视图（抽样权重还原 + 处置结论）。
    # 它只用于条带定位与全场排班，不改变上面的逐格刮程建议。
    try:
        result["highpoint_handover"] = analyze_highpoints(candidates)
    except Exception as exc:  # 附加视图不得拖垮既有的刮程计算主链路
        result["highpoint_handover"] = {
            "schema": "ice-highpoint-handover/v1",
            "status": "unavailable",
            "error": str(exc),
        }
    return result
