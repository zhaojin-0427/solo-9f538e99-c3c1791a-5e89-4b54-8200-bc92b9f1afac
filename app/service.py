"""Claim-desk workflow: create claims, add evidence, issue and verify slips.

All write paths run inside ``BEGIN IMMEDIATE`` transactions, so the unique
constraints on tickets, handovers and bags are enforced under concurrency.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from . import domain
from .db import dumps, loads, next_number, transaction


class DeskError(Exception):
    """A conflict the counter can act on; carries a suggested next action."""

    def __init__(
        self,
        message: str,
        code: str,
        *,
        status_code: int = 409,
        next_action: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.next_action = next_action


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_dict(mapping: dict[str, str]) -> dict[str, str]:
    return {
        key: domain.normalize_value(value) for key, value in sorted(mapping.items())
    }


def claim_fingerprint(claimant: str, answers: dict[str, str]) -> str:
    payload = dumps(
        {"claimant": claimant.strip(), "answers": normalize_dict(answers)}
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _check_feature_keys(conn: sqlite3.Connection, features: dict[str, str]) -> None:
    allowed = set(domain.feature_keys(conn))
    unknown = sorted(set(features) - allowed)
    if unknown:
        raise DeskError(
            f"未知特征: {', '.join(unknown)}；请使用柜台登记的特征组。",
            "unknown_feature",
            status_code=422,
        )
    if len(features) > domain.MAX_FEATURES:
        raise DeskError(
            f"特征最多 {domain.MAX_FEATURES} 项。",
            "too_many_features",
            status_code=422,
        )


# --------------------------------------------------------------------- bags


def register_bag(
    conn: sqlite3.Connection, code: str, features: dict[str, str]
) -> dict[str, Any]:
    _check_feature_keys(conn, features)
    if not features:
        raise DeskError("至少登记一项查实特征。", "no_features", status_code=422)
    ts = now()
    with transaction(conn):
        if conn.execute("SELECT 1 FROM bags WHERE code = ?", (code,)).fetchone():
            raise DeskError(f"布包编号 {code} 已存在。", "duplicate_bag_code")
        cur = conn.execute(
            "INSERT INTO bags (code, features, status, created_at, updated_at) "
            "VALUES (?, ?, 'in_cabinet', ?, ?)",
            (code, dumps(features), ts, ts),
        )
        bag_id = cur.lastrowid
        domain.sync_bag_feature_index(conn, bag_id, features)
        _event(conn, None, bag_id, "bag_registered", {"code": code, "features": features})
    return get_bag(conn, bag_id)


def get_bag(conn: sqlite3.Connection, bag_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM bags WHERE id = ?", (bag_id,)).fetchone()
    if not row:
        raise DeskError("布包不存在。", "bag_not_found", status_code=404)
    return {
        "id": row["id"],
        "code": row["code"],
        "features": loads(row["features"], {}),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_bags(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id FROM bags ORDER BY id").fetchall()
    return [get_bag(conn, row["id"]) for row in rows]


# -------------------------------------------------------------------- claims


def create_claim(
    conn: sqlite3.Connection, claimant: str, answers: dict[str, str]
) -> tuple[dict[str, Any], bool]:
    """Create a claim or return the original receipt for a repeated report."""
    _check_feature_keys(conn, answers)
    fingerprint = claim_fingerprint(claimant, answers)
    ts = now()

    with transaction(conn):
        existing = conn.execute(
            "SELECT * FROM claims WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        if existing:
            return build_claim(conn, existing["claim_no"], duplicate_report=True), True

        claim_no = next_number(conn, "claim", "LR")
        receipt = {
            "claim_no": claim_no,
            "claimant": claimant,
            "answers": answers,
            "received_at": ts,
            "notice": "请保管此回执号；重复报单将返回同一回执。",
        }
        cur = conn.execute(
            "INSERT INTO claims (claim_no, claimant, answers, fingerprint, receipt, "
            "status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
            (claim_no, claimant, dumps(answers), fingerprint, dumps(receipt), ts, ts),
        )
        claim_id = cur.lastrowid
        _event(conn, claim_id, None, "claim_reported", {"claim_no": claim_no})
        _refresh_status(conn, claim_id)
    return build_claim(conn, claim_no), False


def find_claim(conn: sqlite3.Connection, claim_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM claims WHERE claim_no = ?", (claim_no,)).fetchone()
    if not row:
        raise DeskError("认领单不存在。", "claim_not_found", status_code=404)
    return row


def _open_questions(conn: sqlite3.Connection, claim_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM questions WHERE claim_id = ? AND status = 'open' "
        "ORDER BY id",
        (claim_id,),
    ).fetchall()
    return [_question(conn, row) for row in rows]


def _question(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    # Deliberately no bag values or answer values: a question only names the
    # feature to be answered.
    return {
        "id": row["id"],
        "feature": row["feature"],
        "feature_label": domain.label_for(conn, row["feature"]),
        "reason": row["reason"],
        "question": row["question"],
        "status": row["status"],
        "asked_at": row["asked_at"],
    }


def evaluate_claim(conn: sqlite3.Connection, claim: sqlite3.Row) -> dict[str, Any]:
    answers = loads(claim["answers"], {})
    return domain.evaluate(conn, answers)


def _ticket(conn: sqlite3.Connection, claim_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM tickets WHERE claim_id = ? AND status = 'active'",
        (claim_id,),
    ).fetchone()


def _latest_ticket(conn: sqlite3.Connection, claim_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM tickets WHERE claim_id = ? ORDER BY id DESC LIMIT 1",
        (claim_id,),
    ).fetchone()


def _handover(conn: sqlite3.Connection, claim_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM handovers WHERE claim_id = ?", (claim_id,)
    ).fetchone()


def _build_next_action(
    ev: dict[str, Any],
    open_questions: list[dict[str, Any]],
    ticket: sqlite3.Row | None,
    handed_over: bool,
    status: str,
) -> dict[str, Any]:
    if handed_over:
        return {"type": "none", "message": "已交还，办理结束。"}
    if status == "returned":
        return {
            "type": "resume",
            "message": "认领单已退回，答案与证据保留；可续办继续核对。",
        }
    if ticket is not None:
        return {
            "type": "handover",
            "message": "已有核对单；交还前请按当前在柜物件与全部答案复核。",
            "ticket_no": ticket["ticket_no"],
        }
    if status == "manual_review":
        return {
            "type": "manual_review",
            "message": "证据不足且无可补查、可补问项，请转人工处理。",
        }
    if open_questions:
        item = open_questions[0]
        return {
            "type": "await_answer",
            "message": "已有补问待认领人回答。",
            "question": item,
        }
    if ev["can_issue"]:
        return {
            "type": "issue_ticket",
            "message": "候选唯一且答对至少两项，可出核对单。",
        }
    if ev["counter_check_suggestions"]:
        return {
            "type": "check_counter",
            "message": "请柜台补查候选布包上的缺项。",
            "suggestion": ev["counter_check_suggestions"][0],
        }
    if ev["question_suggestions"]:
        return {
            "type": "ask_claimant",
            "message": "请认领人补答一项可区分或补足证据的特征。",
            "suggestion": ev["question_suggestions"][0],
        }
    return {
        "type": "manual_review",
        "message": "证据不足且无可补查、可补问项，请转人工处理。",
    }


def build_claim(
    conn: sqlite3.Connection,
    claim_no: str,
    *,
    duplicate_report: bool = False,
) -> dict[str, Any]:
    claim = find_claim(conn, claim_no)
    ev = evaluate_claim(conn, claim)
    ticket = _ticket(conn, claim["id"])
    display_ticket = _latest_ticket(conn, claim["id"])
    handover = _handover(conn, claim["id"])
    open_questions = _open_questions(conn, claim["id"])
    status = _compute_status(claim, ev, open_questions, ticket, handover)
    next_action = _build_next_action(
        ev, open_questions, ticket, handover is not None, status
    )
    checks = conn.execute(
        "SELECT id, bag_id, feature, value, checked_by, created_at FROM counter_checks "
        "WHERE claim_id = ? ORDER BY id",
        (claim["id"],),
    ).fetchall()
    question_count = conn.execute(
        "SELECT COUNT(*) AS n FROM questions WHERE claim_id = ?", (claim["id"],)
    ).fetchone()["n"]
    stats = {
        "counter_checks_extra_bags": len({row["bag_id"] for row in checks}),
        "counter_checks": len(checks),
        "questions_asked": question_count,
        "open_questions": len(open_questions),
    }
    ticket_out: dict[str, Any] | None = None
    if display_ticket is not None:
        ticket_out = {
            "ticket_no": display_ticket["ticket_no"],
            "bag_id": display_ticket["bag_id"],
            "bag_code": get_bag(conn, display_ticket["bag_id"])["code"],
            "correct_count": display_ticket["correct_count"],
            "candidate_count": display_ticket["candidate_count"],
            "evidence": loads(display_ticket["evidence"], {}),
            "issued_at": display_ticket["issued_at"],
            "status": display_ticket["status"],
            "active": display_ticket["status"] == "active",
        }
    handover_out: dict[str, Any] | None = None
    if handover is not None:
        handover_out = {
            "ticket_no": handover["ticket_no"],
            "bag_id": handover["bag_id"],
            "bag_code": get_bag(conn, handover["bag_id"])["code"],
            "correct_count": handover["correct_count"],
            "evidence": loads(handover["evidence"], {}),
            "handed_over_at": handover["handed_over_at"],
            "received_by": handover["received_by"],
        }
    return {
        "claim_no": claim["claim_no"],
        "claimant": claim["claimant"],
        "answers": ev["answers"],
        "status": status,
        "created_at": claim["created_at"],
        "updated_at": claim["updated_at"],
        "receipt": loads(claim["receipt"], {}),
        "duplicate_report": duplicate_report,
        "evaluation": ev,
        "ticket": ticket_out,
        "handover": handover_out,
        "questions": open_questions,
        "counter_checks": [
            {
                "bag_id": row["bag_id"],
                "bag_code": get_bag(conn, row["bag_id"])["code"],
                "feature": row["feature"],
                "feature_label": domain.label_for(conn, row["feature"]),
                "value": row["value"],
                "checked_by": row["checked_by"],
                "checked_at": row["created_at"],
            }
            for row in checks
        ],
        "stats": stats,
        "next_action": next_action,
    }


def _compute_status(
    claim: sqlite3.Row,
    ev: dict[str, Any],
    open_questions: list[dict[str, Any]],
    ticket: sqlite3.Row | None,
    handover: sqlite3.Row | None,
) -> str:
    if handover is not None:
        return "handed_over"
    if claim["status"] == "returned":
        return "returned"
    if ticket is not None:
        return "ticketed"
    if ev["can_issue"]:
        return "ready_for_ticket"
    if open_questions or ev["counter_check_suggestions"] or ev["question_suggestions"]:
        return "awaiting_evidence"
    return "manual_review"


def get_claim(conn: sqlite3.Connection, claim_no: str) -> dict[str, Any]:
    return build_claim(conn, claim_no)


def _claim_stats(
    conn: sqlite3.Connection, claim_id: int, open_questions: list[dict[str, Any]]
) -> dict[str, int]:
    check_rows = conn.execute(
        "SELECT bag_id FROM counter_checks WHERE claim_id = ? ORDER BY id",
        (claim_id,),
    ).fetchall()
    question_count = conn.execute(
        "SELECT COUNT(*) AS n FROM questions WHERE claim_id = ?", (claim_id,)
    ).fetchone()["n"]
    return {
        "counter_checks_extra_bags": len({row["bag_id"] for row in check_rows}),
        "counter_checks": len(check_rows),
        "questions_asked": question_count,
        "open_questions": len(open_questions),
    }


def get_followups(conn: sqlite3.Connection, claim_no: str) -> dict[str, Any]:
    """Return the followups payload via the indexed candidate pre-filter.

    The full cabinet is no longer parsed: the normalized feature index first
    excludes bags with a verified value contradicting an answer, and only the
    remaining candidates' JSON details are evaluated by the unchanged rule
    engine.  Every read (claim, evaluation, ticket/handover, open questions,
    stats) runs in one read transaction, so the returned suggestions,
    computed status and statistics all describe the same committed snapshot.
    Cabinet state is always read fresh, so a registration, counter-check or
    handover posted under *any* claim is visible on the next query.
    """
    conn.execute("BEGIN")
    try:
        claim = find_claim(conn, claim_no)
        answers = loads(claim["answers"], {})
        ev = domain.evaluate_indexed(conn, answers)
        ticket = _ticket(conn, claim["id"])
        handover = _handover(conn, claim["id"])
        open_questions = _open_questions(conn, claim["id"])
        handed_over = handover is not None
        status = _compute_status(
            claim, ev, open_questions, ticket, handover
        )
        next_action = _build_next_action(
            ev, open_questions, ticket, handed_over, status
        )
        stats = _claim_stats(conn, claim["id"], open_questions)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "claim_no": claim["claim_no"],
        "status": status,
        "open_questions": open_questions,
        "counter_check_suggestions": ev["counter_check_suggestions"],
        "question_suggestions": ev["question_suggestions"],
        "next_action": next_action,
        "stats": stats,
    }


def list_claims(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT claim_no FROM claims ORDER BY id").fetchall()
    return [build_claim(conn, row["claim_no"]) for row in rows]


# ------------------------------------------------------------------- answers


def add_answer(
    conn: sqlite3.Connection,
    claim_no: str,
    feature: str,
    value: str,
) -> dict[str, Any]:
    claim = find_claim(conn, claim_no)
    if claim["status"] == "handed_over":
        raise DeskError("已交还的认领单不能再补答。", "already_handed_over")
    _check_feature_keys(conn, {feature: value})
    answers = loads(claim["answers"], {})
    if feature in answers:
        if domain.normalize_value(answers[feature]) == domain.normalize_value(value):
            return build_claim(conn, claim_no, duplicate_report=True)
        raise DeskError(
            f"「{domain.label_for(conn, feature)}」已有不同答案，不能覆盖。",
            "answer_conflict",
        )
    with transaction(conn):
        answers[feature] = value
        conn.execute(
            "UPDATE claims SET answers = ?, updated_at = ?, status = 'open' "
            "WHERE id = ?",
            (dumps(answers), now(), claim["id"]),
        )
        # Answering an open question closes it.
        conn.execute(
            "UPDATE questions SET status = 'answered', answered_at = ? "
            "WHERE claim_id = ? AND feature = ? AND status = 'open'",
            (now(), claim["id"], feature),
        )
        _event(
            conn, claim["id"], None, "answer_added",
            {"feature": feature, "value": value, "source": "claimant"},
        )
        _refresh_status(conn, claim["id"])
    return build_claim(conn, claim_no)


# ------------------------------------------------------------- counter check


def counter_check(
    conn: sqlite3.Connection,
    claim_no: str,
    bag_code: str,
    feature: str,
    value: str,
    checked_by: str,
) -> dict[str, Any]:
    claim = find_claim(conn, claim_no)
    if claim["status"] == "handed_over":
        raise DeskError("已交还后不能再补查。", "already_handed_over")
    answers = loads(claim["answers"], {})
    if feature not in answers:
        raise DeskError(
            "只能补查认领单已有答案对应的特征。", "no_matching_answer",
            next_action=_safe_next_action(conn, claim),
        )
    bag = conn.execute(
        "SELECT * FROM bags WHERE code = ?", (bag_code,)
    ).fetchone()
    if not bag:
        raise DeskError("布包不存在。", "bag_not_found", status_code=404)
    if bag["status"] != "in_cabinet":
        raise DeskError("布包已交还，不在柜。", "bag_not_in_cabinet")
    features = loads(bag["features"], {})
    if feature in features:
        raise DeskError(
            f"{bag_code} 已登记「{domain.label_for(conn, feature)}」。",
            "feature_already_checked",
        )
    norm_features = {
        key: domain.normalize_value(val) for key, val in features.items()
    }
    mismatches = [
        key for key, norm in norm_features.items() if key in answers
        and domain.normalize_value(answers[key]) != norm
    ]
    if mismatches:
        raise DeskError(
            f"{bag_code} 与已有答案在「{domain.label_for(conn, mismatches[0])}」不符，不是候选。",
            "bag_not_candidate",
            next_action=_safe_next_action(conn, claim),
        )
    if len(features) + 1 > domain.MAX_FEATURES:
        raise DeskError(
            f"{bag_code} 登记特征已达 {domain.MAX_FEATURES} 项。",
            "feature_limit",
            status_code=422,
        )

    with transaction(conn):
        existing = conn.execute(
            "SELECT * FROM counter_checks WHERE bag_id = ? AND feature = ?",
            (bag["id"], feature),
        ).fetchone()
        if existing:
            if domain.normalize_value(existing["value"]) == domain.normalize_value(value):
                return build_claim(conn, claim_no, duplicate_report=True)
            raise DeskError(
                "该布包此项已有不同查实值。", "counter_check_conflict"
            )
        ts = now()
        conn.execute(
            "INSERT INTO counter_checks (claim_id, bag_id, feature, value, "
            "checked_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (claim["id"], bag["id"], feature, value, checked_by, ts),
        )
        features[feature] = value
        conn.execute(
            "UPDATE bags SET features = ?, updated_at = ? WHERE id = ?",
            (dumps(features), ts, bag["id"]),
        )
        # Keep the normalized search index in the same committed transaction;
        # the new value becomes visible to every claim's next followups query.
        domain.sync_bag_feature_index(conn, bag["id"], features)
        _event(
            conn, claim["id"], bag["id"], "counter_check",
            {"feature": feature, "value": value, "checked_by": checked_by},
        )
        _refresh_status(conn, claim["id"])
    return build_claim(conn, claim_no)


def _safe_next_action(
    conn: sqlite3.Connection, claim: sqlite3.Row
) -> dict[str, Any] | None:
    ev = evaluate_claim(conn, claim)
    if ev["can_issue"]:
        return {"type": "issue_ticket"}
    if ev["counter_check_suggestions"]:
        return {"type": "check_counter", "suggestion": ev["counter_check_suggestions"][0]}
    if ev["question_suggestions"]:
        return {"type": "ask_claimant", "suggestion": ev["question_suggestions"][0]}
    return {"type": "manual_review"}


# ----------------------------------------------------------------- questions


def ask_question(
    conn: sqlite3.Connection, claim_no: str, feature: str | None = None
) -> dict[str, Any]:
    claim = find_claim(conn, claim_no)
    if claim["status"] == "handed_over":
        raise DeskError("已交还，不能再补问。", "already_handed_over")
    ev = evaluate_claim(conn, claim)
    open_q = _open_questions(conn, claim["id"])
    if feature is None:
        if open_q:
            return {
                "question": open_q[0],
                "duplicate": True,
                "message": "已有待答补问，先请认领人回答。",
            }
        if ev["can_issue"]:
            raise DeskError(
                "已可出核对单，无需补问。", "ticket_ready",
                next_action={"type": "issue_ticket"},
            )
        if not ev["question_suggestions"]:
            raise DeskError(
                "没有可补问的已查实特征，请转人工。", "no_question_available",
                next_action={
                    "type": "manual_review",
                    "counter_check_suggestions": ev["counter_check_suggestions"],
                },
            )
        chosen = ev["question_suggestions"][0]
    else:
        if open_q:
            raise DeskError(
                "已有待答补问，不能同时追问多项。", "question_pending",
                next_action={"type": "await_answer", "question": open_q[0]},
            )
        match = next(
            (
                item
                for item in ev["question_suggestions"]
                if item["feature"] == feature
            ),
            None,
        )
        if match is None:
            raise DeskError(
                "该特征不可补问：需为未答、且候选均已查实；或候选唯一但证据不足。",
                "question_not_allowed",
                next_action=_safe_next_action(conn, claim),
            )
        chosen = match
    with transaction(conn):
        existing = conn.execute(
            "SELECT * FROM questions WHERE claim_id = ? AND feature = ?",
            (claim["id"], chosen["feature"]),
        ).fetchone()
        if existing:
            return {"question": _question(conn, existing), "duplicate": True}
        ts = now()
        cur = conn.execute(
            "INSERT INTO questions (claim_id, feature, reason, question, status, "
            "asked_at) VALUES (?, ?, ?, ?, 'open', ?)",
            (claim["id"], chosen["feature"], chosen["reason"], chosen["question"], ts),
        )
        _event(
            conn, claim["id"], None, "question_asked",
            {"feature": chosen["feature"], "reason": chosen["reason"]},
        )
        _refresh_status(conn, claim["id"])
    return {
        "question": {
            "id": cur.lastrowid,
            "feature": chosen["feature"],
            "feature_label": chosen["feature_label"],
            "reason": chosen["reason"],
            "question": chosen["question"],
            "status": "open",
            "asked_at": ts,
        },
        "duplicate": False,
        "message": "补问只提供问题，不包含柜台查实值。",
    }


def answer_question(
    conn: sqlite3.Connection,
    claim_no: str,
    question_id: int,
    feature: str,
    value: str,
) -> dict[str, Any]:
    claim = find_claim(conn, claim_no)
    row = conn.execute(
        "SELECT * FROM questions WHERE id = ? AND claim_id = ?",
        (question_id, claim["id"]),
    ).fetchone()
    if not row:
        raise DeskError("补问不存在。", "question_not_found", status_code=404)
    if row["feature"] != feature:
        raise DeskError(
            "回答的特征与补问不一致。", "question_feature_mismatch",
            status_code=422,
        )
    if row["status"] == "answered":
        raise DeskError("该补问已回答。", "question_already_answered")
    answers = loads(claim["answers"], {})
    if row["feature"] in answers:
        raise DeskError("认领单已有该特征答案。", "answer_conflict")
    with transaction(conn):
        answers[row["feature"]] = value
        ts = now()
        conn.execute(
            "UPDATE claims SET answers = ?, updated_at = ?, status = 'open' WHERE id = ?",
            (dumps(answers), ts, claim["id"]),
        )
        conn.execute(
            "UPDATE questions SET status = 'answered', answered_at = ? WHERE id = ?",
            (ts, row["id"]),
        )
        _event(
            conn, claim["id"], None, "question_answered",
            {"question_id": row["id"], "feature": row["feature"], "value": value},
        )
        _refresh_status(conn, claim["id"])
    return build_claim(conn, claim_no)


# ------------------------------------------------------------------- tickets


def issue_ticket(conn: sqlite3.Connection, claim_no: str) -> dict[str, Any]:
    claim = find_claim(conn, claim_no)
    if claim["status"] == "handed_over":
        raise DeskError("已交还，办理结束。", "already_handed_over")
    existing = _ticket(conn, claim["id"])
    if existing is not None:
        return build_claim(conn, claim_no, duplicate_report=True)
    ev = evaluate_claim(conn, claim)
    if not ev["can_issue"]:
        open_q = _open_questions(conn, claim["id"])
        next_action = _build_next_action(
            ev, open_q, None, False,
            "awaiting_evidence"
            if open_q or ev["counter_check_suggestions"] or ev["question_suggestions"]
            else "manual_review",
        )
        raise DeskError(
            "还不能出核对单：需仅剩一件在柜候选且答对至少两项。",
            "ticket_not_ready",
            next_action=next_action,
        )
    with transaction(conn):
        # Re-check inside the transaction to guard against concurrent inserts.
        existing = _ticket(conn, claim["id"])
        if existing is not None:
            return build_claim(conn, claim_no, duplicate_report=True)
        ev_locked = evaluate_claim(conn, claim)
        if not ev_locked["can_issue"]:
            raise DeskError(
                "出单复核时候选或证据已变化，请重新核对。",
                "ticket_not_ready",
                next_action=_safe_next_action(conn, claim),
            )
        cand = ev_locked["candidates"][0]
        ticket_no = next_number(conn, "ticket", "HD")
        ts = now()
        cur = conn.execute(
            "INSERT INTO tickets (ticket_no, claim_id, bag_id, correct_count, "
            "candidate_count, evidence, issued_at, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'active')",
            (
                ticket_no, claim["id"], cand["bag_id"], cand["correct_count"],
                len(ev_locked["candidates"]),
                dumps(
                    {
                        "bag_code": cand["bag_code"],
                        "matched_features": cand["matched_features"],
                        "correct_count": cand["correct_count"],
                        "candidate_count": len(ev_locked["candidates"]),
                        "unverified_features": cand["unverified_features"],
                    }
                ),
                ts,
            ),
        )
        conn.execute(
            "UPDATE claims SET status = 'ticketed', updated_at = ? WHERE id = ?",
            (ts, claim["id"]),
        )
        _event(
            conn, claim["id"], cand["bag_id"], "ticket_issued",
            {"ticket_no": ticket_no, "correct_count": cand["correct_count"]},
        )
    return build_claim(conn, claim_no)


def get_ticket(conn: sqlite3.Connection, claim_no: str) -> dict[str, Any]:
    claim = find_claim(conn, claim_no)
    ticket = conn.execute(
        "SELECT * FROM tickets WHERE claim_id = ?", (claim["id"],)
    ).fetchone()
    if not ticket:
        raise DeskError("尚未出核对单。", "ticket_not_found", status_code=404)
    bag = get_bag(conn, ticket["bag_id"])
    return {
        "ticket_no": ticket["ticket_no"],
        "claim_no": claim_no,
        "bag_id": ticket["bag_id"],
        "bag_code": bag["code"],
        "bag_status": bag["status"],
        "correct_count": ticket["correct_count"],
        "candidate_count": ticket["candidate_count"],
        "evidence": loads(ticket["evidence"], {}),
        "issued_at": ticket["issued_at"],
        "status": ticket["status"],
    }


# ------------------------------------------------------------------ handover


def handover(
    conn: sqlite3.Connection, claim_no: str, received_by: str
) -> dict[str, Any]:
    claim = find_claim(conn, claim_no)
    if claim["status"] == "handed_over":
        raise DeskError("该认领单已交还。", "already_handed_over")
    ticket = _ticket(conn, claim["id"])
    if ticket is None:
        raise DeskError(
            "没有有效核对单，不能交还。", "no_active_ticket",
            next_action=_safe_next_action(conn, claim),
        )
    # Recheck against *current* in-cabinet bags and *all* answers.
    ev = evaluate_claim(conn, claim)
    if not ev["can_issue"]:
        detail = {
            "candidate_count": ev["candidate_count"],
            "candidates": [
                {
                    "bag_code": cand["bag_code"],
                    "correct_count": cand["correct_count"],
                }
                for cand in ev["candidates"]
            ],
        }
        raise DeskError(
            "交还复核未通过：当前在柜物件与全部答案未能唯一指向单上原件且证据足够。",
            "handover_recheck_failed",
            next_action=_safe_next_action(conn, claim),
        )
    candidate = ev["candidates"][0]
    if candidate["bag_id"] != ticket["bag_id"]:
        raise DeskError(
            f"交还复核指向 {candidate['bag_code']}，与核对单上的 "
            f"{get_bag(conn, ticket['bag_id'])['code']} 不一致。",
            "handover_bag_mismatch",
            next_action=_safe_next_action(conn, claim),
        )
    bag = get_bag(conn, ticket["bag_id"])
    if bag["status"] != "in_cabinet":
        raise DeskError(
            "核对单上的布包已不在柜。", "handover_bag_not_in_cabinet"
        )
    with transaction(conn):
        # Re-evaluate inside the write transaction to close races.
        claim_locked = find_claim(conn, claim_no)
        ticket_locked = _ticket(conn, claim["id"])
        if ticket_locked is None:
            raise DeskError("核对单已失效。", "no_active_ticket")
        if conn.execute(
            "SELECT 1 FROM handovers WHERE bag_id = ?", (ticket["bag_id"],)
        ).fetchone():
            raise DeskError("该布包已交还过，不能重复交还。", "bag_already_handed_over")
        ev_locked = evaluate_claim(conn, claim_locked)
        if not ev_locked["can_issue"]:
            raise DeskError(
                "交还复核时证据已变化，请重新核对。", "handover_recheck_failed",
                next_action=_safe_next_action(conn, claim_locked),
            )
        cand_locked = ev_locked["candidates"][0]
        if cand_locked["bag_id"] != ticket_locked["bag_id"]:
            raise DeskError(
                "交还复核指向的布包与核对单不一致。", "handover_bag_mismatch",
                next_action=_safe_next_action(conn, claim_locked),
            )
        ts = now()
        conn.execute(
            "INSERT INTO handovers (claim_id, ticket_id, ticket_no, bag_id, "
            "correct_count, evidence, handed_over_at, received_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                claim["id"], ticket_locked["id"], ticket_locked["ticket_no"],
                ticket_locked["bag_id"], cand_locked["correct_count"],
                dumps(
                    {
                        "bag_code": cand_locked["bag_code"],
                        "matched_features": cand_locked["matched_features"],
                        "correct_count": cand_locked["correct_count"],
                        "candidate_count": len(ev_locked["candidates"]),
                        "answers": ev_locked["answers"],
                    }
                ),
                ts, received_by,
            ),
        )
        conn.execute(
            "UPDATE bags SET status = 'handed_over', updated_at = ? WHERE id = ?",
            (ts, ticket_locked["bag_id"]),
        )
        conn.execute(
            "UPDATE tickets SET status = 'consumed' WHERE id = ?",
            (ticket_locked["id"],),
        )
        conn.execute(
            "UPDATE claims SET status = 'handed_over', updated_at = ? WHERE id = ?",
            (ts, claim["id"]),
        )
        _event(
            conn, claim["id"], ticket_locked["bag_id"], "handed_over",
            {"ticket_no": ticket_locked["ticket_no"], "received_by": received_by},
        )
        # Any lingering questions are moot once the claim is closed.
        conn.execute(
            "UPDATE questions SET status = 'answered', answered_at = ? "
            "WHERE claim_id = ? AND status = 'open'",
            (ts, claim["id"]),
        )
    return build_claim(conn, claim_no)


# -------------------------------------------------------------------- return


def return_claim(
    conn: sqlite3.Connection, claim_no: str, reason: str | None
) -> dict[str, Any]:
    """Send the claim back without recording a handover; answers are kept."""
    claim = find_claim(conn, claim_no)
    if claim["status"] == "handed_over":
        raise DeskError("已交还，不能退回。", "already_handed_over")
    with transaction(conn):
        ts = now()
        conn.execute(
            "UPDATE claims SET status = 'returned', updated_at = ? WHERE id = ?",
            (ts, claim["id"]),
        )
        _event(conn, claim["id"], None, "returned", {"reason": reason})
    return build_claim(conn, claim_no)


def resume_claim(conn: sqlite3.Connection, claim_no: str) -> dict[str, Any]:
    """Resume a returned claim; answers and evidence remain untouched."""
    claim = find_claim(conn, claim_no)
    if claim["status"] == "handed_over":
        raise DeskError("已交还，不能续办。", "already_handed_over")
    with transaction(conn):
        conn.execute(
            "UPDATE claims SET status = 'open', updated_at = ? WHERE id = ?",
            (now(), claim["id"]),
        )
        _refresh_status(conn, claim["id"])
    return build_claim(conn, claim_no)


# -------------------------------------------------------------------- helpers


def _refresh_status(conn: sqlite3.Connection, claim_id: int) -> None:
    """Persist a coarse workflow status after every mutation."""
    claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if claim is None:
        return
    if claim["status"] in ("handed_over", "returned"):
        return
    ev = evaluate_claim(conn, claim)
    ticket = _ticket(conn, claim_id)
    if ticket is not None:
        status = "ticketed"
    elif ev["can_issue"]:
        status = "ready_for_ticket"
    elif (
        _open_questions(conn, claim_id)
        or ev["counter_check_suggestions"]
        or ev["question_suggestions"]
    ):
        status = "awaiting_evidence"
    else:
        status = "manual_review"
    conn.execute(
        "UPDATE claims SET status = ? WHERE id = ?", (status, claim_id)
    )


def _event(
    conn: sqlite3.Connection,
    claim_id: int | None,
    bag_id: int | None,
    event: str,
    detail: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO events (claim_id, bag_id, event, detail, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (claim_id, bag_id, event, dumps(detail), now()),
    )


def manual_review(conn: sqlite3.Connection, claim_no: str) -> dict[str, Any]:
    """Explicitly send a claim lacking any next evidence step to a human."""
    claim = find_claim(conn, claim_no)
    ev = evaluate_claim(conn, claim)
    open_q = _open_questions(conn, claim["id"])
    ticket = _ticket(conn, claim["id"])
    if ev["can_issue"]:
        raise DeskError(
            "该单已可出核对单。", "ticket_ready",
            next_action={"type": "issue_ticket"},
        )
    if open_q or ev["counter_check_suggestions"] or ev["question_suggestions"]:
        raise DeskError(
            "仍有补查或补问可用，先完成再转人工。", "followup_available",
            next_action=_safe_next_action(conn, claim),
        )
    if ticket is not None:
        raise DeskError("已有有效核对单，请走交还复核。", "ticket_active")
    with transaction(conn):
        conn.execute(
            "UPDATE claims SET status = 'manual_review', updated_at = ? WHERE id = ?",
            (now(), claim["id"]),
        )
        _event(conn, claim["id"], None, "manual_review", {})
    return build_claim(conn, claim_no)
