from fastapi import APIRouter, HTTPException

from src.config.settings import Session
from src.constants.workflow import Decision, Stage
from src.services import reviews, runs

from .passes import shift_plan

router = APIRouter()


@router.get("/domain/scraper-shift/{run_id}", summary="读取建议刮程和已签发的连续测格")
def read_scraper_shift(run_id: str):
    with Session() as db:
        run = runs.require(db, run_id)
        if run.status != Stage.SUCCEEDED.value or run.result is None:
            raise HTTPException(409, "计算完成后才能读取刮程计划。")
        review = reviews.lookup(db, run_id)
        approved = review.samples if review and review.decision == Decision.APPROVE.value else []
        return {
            "run_id": run.id,
            **shift_plan(run.result["rows"], approved),
            "highpoint_handover": run.result.get("highpoint_handover"),
        }
