"""FastAPI application for the研学营 lost-bag claim desk.

Swagger UI at ``/docs`` is the counter's self-test console: register the
similar bags, file a claim, add answers, ask/answer follow-ups and issue or
verify a handover ticket.
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import db, service
from .schemas import (
    AnswerCreate,
    BagCreate,
    ClaimCreate,
    CounterCheckCreate,
    HandoverCreate,
    ReturnCreate,
)


def error_response(err: service.DeskError) -> JSONResponse:
    body: dict[str, Any] = {"detail": err.message, "code": err.code}
    if err.next_action is not None:
        body["next_action"] = err.next_action
    return JSONResponse(status_code=err.status_code, content=body)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="研学营失物柜 · 布包认领台",
    version="1.0.0",
    description=(
        "同一组最多 5 项已查实特征登记布包，按认领单回答比对。\n\n"
        "· 未查实的特征不排除候选，也不计作答对。\n"
        "· 仅剩一件在柜候选且答对至少两项才能出核对单。\n"
        "· 出不了单时可补查（柜台）或补问（认领人）；补问不含答案。\n"
        "· 交还按当前在柜物件与全部答案复核；退回不记交还，答案保留。\n"
        "· 同一件只交还一次；同一认领单重复报单返回原回执。\n\n"
        "在 `/docs` 用相似布包走一遍：登记 → 报单 → 补查/补问 → 出单 → 交还。"
    ),
    lifespan=lifespan,
)
router = APIRouter(prefix="/api")


def get_conn(request: Request) -> sqlite3.Connection:
    conn: sqlite3.Connection = request.app.state.conn_factory()
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(service.DeskError)
async def desk_error_handler(request: Request, exc: service.DeskError):
    return error_response(exc)


# --------------------------------------------------------------------- catalog


@router.get("/features", summary="柜台特征组（最多 5 项）")
def list_features(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT key, label, position FROM feature_group ORDER BY position"
    ).fetchall()
    return {
        "max_features": 5,
        "features": [
            {"key": row["key"], "label": row["label"], "position": row["position"]}
            for row in rows
        ],
    }


# ------------------------------------------------------------------------ bags


@router.post("/bags", status_code=201, summary="登记在柜布包")
def create_bag(
    payload: BagCreate, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.register_bag(conn, payload.code, dict(payload.features))


@router.get("/bags", summary="列出全部布包")
def list_bags(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    bags = service.list_bags(conn)
    return {
        "count": len(bags),
        "in_cabinet": sum(1 for bag in bags if bag["status"] == "in_cabinet"),
        "bags": bags,
    }


# ---------------------------------------------------------------------- claims


@router.post("/claims", status_code=201, summary="按认领单录入回答")
def create_claim(
    payload: ClaimCreate, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    claim, duplicate = service.create_claim(
        conn, payload.claimant, dict(payload.answers)
    )
    claim["duplicate_report"] = duplicate
    return claim


@router.get("/claims", summary="列出办理记录")
def list_claims(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    claims = service.list_claims(conn)
    return {"count": len(claims), "claims": claims}


@router.get("/claims/{claim_no}", summary="查看认领单与当前候选")
def get_claim(
    claim_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.get_claim(conn, claim_no)


@router.post("/claims/{claim_no}/answers", summary="补录一项回答")
def add_answer(
    claim_no: str, payload: AnswerCreate, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.add_answer(conn, claim_no, payload.feature, payload.value)


@router.post(
    "/claims/{claim_no}/counter-checks",
    summary="柜台补查某只候选包上的缺项",
)
def counter_check(
    claim_no: str,
    payload: CounterCheckCreate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    return service.counter_check(
        conn,
        claim_no,
        payload.bag_code,
        payload.feature,
        payload.value,
        payload.checked_by,
    )


@router.get(
    "/claims/{claim_no}/followups",
    summary="可补查 / 可补问的下一步（只给问题，不含答案）",
)
def get_followups(
    claim_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    claim = service.get_claim(conn, claim_no)
    return {
        "claim_no": claim_no,
        "status": claim["status"],
        "open_questions": claim["questions"],
        "counter_check_suggestions": claim["evaluation"]["counter_check_suggestions"],
        "question_suggestions": claim["evaluation"]["question_suggestions"],
        "next_action": claim["next_action"],
        "stats": claim["stats"],
    }


@router.post(
    "/claims/{claim_no}/questions",
    status_code=201,
    summary="请认领人补答一项已查实特征（问题不含答案）",
)
def ask_question(
    claim_no: str,
    feature: str | None = Query(
        default=None, description="不传则由系统挑一项可补问的特征"
    ),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    return service.ask_question(conn, claim_no, feature)


@router.post(
    "/claims/{claim_no}/questions/{question_id}/answer",
    summary="认领人回答补问",
)
def answer_question(
    claim_no: str,
    question_id: int,
    payload: AnswerCreate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    return service.answer_question(
        conn, claim_no, question_id, payload.feature, payload.value
    )


@router.post("/claims/{claim_no}/ticket", summary="出核对单")
def issue_ticket(
    claim_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.issue_ticket(conn, claim_no)


@router.get("/claims/{claim_no}/ticket", summary="查看核对单")
def get_ticket(
    claim_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.get_ticket(conn, claim_no)


@router.post("/claims/{claim_no}/handover", summary="复核并交还（同一件只记一次）")
def handover(
    claim_no: str,
    payload: HandoverCreate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    return service.handover(conn, claim_no, payload.received_by)


@router.post("/claims/{claim_no}/return", summary="退回（不记交还，保留答案）")
def return_claim(
    claim_no: str,
    payload: ReturnCreate | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    reason = payload.reason if payload else None
    return service.return_claim(conn, claim_no, reason)


@router.post("/claims/{claim_no}/resume", summary="续办已退回的认领单")
def resume_claim(
    claim_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.resume_claim(conn, claim_no)


@router.post("/claims/{claim_no}/manual-review", summary="转人工")
def manual_review(
    claim_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.manual_review(conn, claim_no)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(router)
app.state.conn_factory = db.connect
