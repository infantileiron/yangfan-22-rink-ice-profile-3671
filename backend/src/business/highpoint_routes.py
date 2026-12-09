"""高点占比交接的领域接口（无数据库/认证依赖，便于独立测试与挂载）。

挂载方式（见 ``src.main``）::

    app.include_router(highpoint_router, prefix="/api",
                       dependencies=[Depends(current_account)])

最终路径：

* ``POST /api/domain/highpoint-handover/analyze``  单次分析（JSON 行或 CSV 文本）
* ``POST /api/domain/highpoint-handover/ledger/ingest``  晚到/重试记录摄入去重
* ``POST /api/domain/highpoint-handover/ledger/issue``    签发不可变快照
* ``GET  /api/domain/highpoint-handover/ledger/issues``    签发单列表
* ``GET  /api/domain/highpoint-handover/ledger/issues/{issue_id}``
* ``GET  /api/domain/highpoint-handover/ledger/latest``
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .highpoints import (
    BiasCalibration,
    HandoverLedger,
    HighpointError,
    analyze_highpoints,
    parse_measurement_csv,
)

router = APIRouter(prefix="/domain/highpoint-handover", tags=["highpoint-handover"])

#: 进程内台账；单容器单 worker 下与接口同生命周期，持久化由 Run/数据集体系承担。
ledger = HandoverLedger(name="api-highpoint")


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rows: list[dict[str, Any]] | None = Field(default=None, description="常规测量表行记录")
    csv: str | None = Field(default=None, description="常规测量表 CSV 文本（兼容中英文表头）")
    remeasure: list[dict[str, Any]] | None = Field(default=None, description="闭场复测行记录")
    remeasure_csv: str | None = Field(default=None, description="闭场复测 CSV 文本")
    history: list[dict[str, Any]] | None = Field(
        default=None,
        description="历史配对，每项 {\"routine\": [...], \"remeasure\": [...]} 或占比汇总",
    )
    calibration: dict[str, Any] | None = Field(default=None, description="已拟合校准模型字典")
    high_mm: float = Field(default=0.35, ge=-15, le=15)
    cadence: int = Field(default=3, ge=1, le=12)
    reconcile: bool = Field(default=False, description="无历史校准时用本场闭场复测直接对账")
    min_weight_coverage: float = Field(default=0.90, ge=0.0, le=1.0)
    min_trusted_weight_ratio: float = Field(default=0.90, ge=0.0, le=1.0)


class IngestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    records: list[dict[str, Any]] = Field(min_length=1, max_length=20000)
    batch_id: str | None = Field(default=None, max_length=120)
    source: str = Field(default="api-ingest", max_length=60)


class IssueRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    issue_id: str | None = Field(default=None, max_length=120)
    parent_issue_id: str | None = Field(default=None, max_length=120)
    calibration: dict[str, Any] | None = None
    high_mm: float = Field(default=0.35, ge=-15, le=15)
    cadence: int = Field(default=3, ge=1, le=12)
    min_weight_coverage: float = Field(default=0.90, ge=0.0, le=1.0)
    min_trusted_weight_ratio: float = Field(default=0.90, ge=0.0, le=1.0)


def _rows_or_csv(rows: list[dict[str, Any]] | None, csv_text: str | None) -> list[dict[str, Any]]:
    if rows is not None:
        return rows
    if csv_text is None or csv_text == "":
        raise HTTPException(422, "必须提供 rows 或 csv 测量数据。")
    try:
        return parse_measurement_csv(csv_text)
    except HighpointError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/analyze", summary="按条带计算高点占比与全场处置结论")
def analyze(payload: AnalyzeRequest) -> dict[str, Any]:
    routine = _rows_or_csv(payload.rows, payload.csv)
    remeasure = None
    if payload.remeasure is not None:
        remeasure = payload.remeasure
    elif payload.remeasure_csv:
        try:
            remeasure = parse_measurement_csv(payload.remeasure_csv)
        except HighpointError as exc:
            raise HTTPException(422, str(exc)) from exc
    calibration = None
    if payload.calibration is not None:
        try:
            calibration = BiasCalibration.from_dict(payload.calibration)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, f"校准模型格式无效：{exc}") from exc
    try:
        return analyze_highpoints(
            routine,
            remeasure=remeasure,
            history=payload.history,
            calibration=calibration,
            high_mm=payload.high_mm,
            cadence=payload.cadence,
            min_weight_coverage=payload.min_weight_coverage,
            min_trusted_weight_ratio=payload.min_trusted_weight_ratio,
            reconcile_with_remeasure=payload.reconcile,
        )
    except HighpointError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/ledger/ingest", summary="摄入测格记录（重试/晚到补测按格去重）")
def ledger_ingest(payload: IngestRequest) -> dict[str, Any]:
    try:
        return ledger.ingest(payload.records, batch_id=payload.batch_id, source=payload.source)
    except HighpointError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/ledger/issue", status_code=201, summary="基于台账当前视图签发不可变结果快照")
def ledger_issue(payload: IssueRequest) -> dict[str, Any]:
    calibration = BiasCalibration.from_dict(payload.calibration) if payload.calibration else None
    try:
        return ledger.issue(
            issue_id=payload.issue_id,
            parent_issue_id=payload.parent_issue_id,
            calibration=calibration,
            high_mm=payload.high_mm,
            cadence=payload.cadence,
            min_weight_coverage=payload.min_weight_coverage,
            min_trusted_weight_ratio=payload.min_trusted_weight_ratio,
        )
    except HighpointError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/ledger/issues", summary="已签发快照列表")
def ledger_issues() -> dict[str, Any]:
    return {"issues": ledger.list_issues(), "cell_total": ledger.cell_count}


@router.get("/ledger/latest", summary="最新签发快照")
def ledger_latest() -> dict[str, Any]:
    snapshot = ledger.latest_issue()
    if snapshot is None:
        raise HTTPException(404, "台账尚未签发任何结果。")
    return snapshot


@router.get("/ledger/issues/{issue_id}", summary="读取指定签发快照（永不被晚到记录改写）")
def ledger_get_issue(issue_id: str) -> dict[str, Any]:
    try:
        return ledger.get_issue(issue_id)
    except KeyError as exc:
        raise HTTPException(404, f"签发单不存在：{issue_id}") from exc
