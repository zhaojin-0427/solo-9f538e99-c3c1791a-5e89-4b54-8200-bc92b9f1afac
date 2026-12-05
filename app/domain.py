"""Evaluation of a claim against the bags currently in the cabinet.

Rules encoded here:

* Only a feature the counter actually verified on a bag can exclude that
  bag or count as a correct answer.
* An answer whose feature is missing on a bag is *unverified* for that bag:
  it neither excludes the bag nor adds to its correct count.
* A ticket may be issued only when exactly one in-cabinet bag remains a
  candidate and it has at least two verified, correct answers.
* Otherwise the desk can ask the counter to check one missing answer-feature
  on a candidate, or ask the claimant one unanswered feature that either
  distinguishes candidates or supplements evidence.  Questions never carry
  a value.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from .db import loads, transaction

MIN_CORRECT = 2
MAX_FEATURES = 5


def normalize_value(value: Any) -> str:
    """Comparison form: trimmed, whitespace-collapsed, case-insensitive."""
    return re.sub(r"\s+", " ", str(value).strip()).casefold()


def feature_labels(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT key, label FROM feature_group ORDER BY position"
    ).fetchall()
    return {row["key"]: row["label"] for row in rows}


def feature_keys(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT key FROM feature_group ORDER BY position"
    ).fetchall()
    return [row["key"] for row in rows]


def label_for(conn: sqlite3.Connection, feature: str) -> str:
    row = conn.execute(
        "SELECT label FROM feature_group WHERE key = ?", (feature,)
    ).fetchone()
    return row["label"] if row and row["label"] else feature


def collect_bags(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM bags WHERE status = 'in_cabinet' ORDER BY id"
    ).fetchall()
    return [
        {
            "id": row["id"],
            "code": row["code"],
            "features": loads(row["features"], {}),
        }
        for row in rows
    ]


# ----------------------------------------------------------------- search index
#
# bags.features is JSON text and the comparison normalization is Python's
# normalize_value() (trim / whitespace collapse / casefold), which SQLite
# cannot reproduce exactly.  bag_feature_index is a derived index carrying
# the normalized value of every registered feature.  It is maintained inside
# the same transaction as the JSON column and rebuilt at startup, so the
# indexed pre-filter always agrees with the rule engine below.


def sync_bag_feature_index(
    conn: sqlite3.Connection, bag_id: int, features: dict[str, str]
) -> None:
    """Upsert every feature of one bag into the normalized index."""
    rows = [
        (bag_id, key, str(value), normalize_value(value))
        for key, value in features.items()
    ]
    conn.executemany(
        "INSERT INTO bag_feature_index "
        "(bag_id, feature, value_raw, value_norm) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(bag_id, feature) DO UPDATE SET "
        "value_raw = excluded.value_raw, "
        "value_norm = excluded.value_norm",
        rows,
    )


def rebuild_bag_feature_index(conn: sqlite3.Connection) -> int:
    """Rebuild the whole derived index from bags.features JSON.

    Runs in one transaction so the index is never observed half-populated.
    Returns the number of indexed feature rows.
    """
    with transaction(conn):
        conn.execute("DELETE FROM bag_feature_index")
        indexed = 0
        rows = conn.execute("SELECT id, features FROM bags").fetchall()
        payload: list[tuple[Any, ...]] = []
        for row in rows:
            features = loads(row["features"], {})
            for key, value in features.items():
                payload.append(
                    (row["id"], key, str(value), normalize_value(value))
                )
        if payload:
            conn.executemany(
                "INSERT INTO bag_feature_index "
                "(bag_id, feature, value_raw, value_norm) VALUES (?, ?, ?, ?)",
                payload,
            )
        indexed = len(payload)
    return indexed


def select_candidate_bags(
    conn: sqlite3.Connection, answers: dict[str, str]
) -> list[dict[str, Any]]:
    """Index-backed candidate pre-filter.

    A bag stays in the candidate set exactly when, for every answered
    feature, it has no registered value that contradicts the normalized
    answer.  A bag that never registered the feature has no index row and is
    therefore retained -- unverified features never exclude a bag, matching
    ``evaluate``.

    Only the surviving candidates' JSON details are read; contradicting bags
    are ruled out by index probes on ``bag_feature_index``.  Ordering is
    ``bags.id``, identical to ``collect_bags``.
    """
    norm_answers = {key: normalize_value(value) for key, value in answers.items()}
    conditions: list[str] = []
    params: list[Any] = []
    for feature, answer_norm in norm_answers.items():
        # Bound feature/value as parameters; the SQL shape is fixed.
        conditions.append(
            "NOT EXISTS ("
            "SELECT 1 FROM bag_feature_index AS bfi "
            "WHERE bfi.bag_id = b.id AND bfi.feature = ? "
            "AND bfi.value_norm <> ?)"
        )
        params.extend((feature, answer_norm))

    sql = (
        "SELECT b.id AS id, b.code AS code, b.features AS features "
        "FROM bags AS b "
        "WHERE b.status = 'in_cabinet'"
        + (" AND " + " AND ".join(conditions) if conditions else "")
        + " ORDER BY b.id"
    )
    rows = conn.execute(sql, params).fetchall()
    return [
        {"id": row["id"], "code": row["code"], "features": loads(row["features"], {})}
        for row in rows
    ]


def evaluate_indexed(
    conn: sqlite3.Connection, answers: dict[str, str]
) -> dict[str, Any]:
    """Evaluate answers after the index has removed contradicting bags.

    The pre-filter is exact for the candidate rule, so running the unchanged
    :func:`evaluate` on the loaded subset yields the same candidates, counts,
    ordering and follow-up suggestions as a full cabinet scan.
    """
    candidate_bags = select_candidate_bags(conn, answers)
    return evaluate(conn, answers, bags=candidate_bags)


def evaluate(
    conn: sqlite3.Connection,
    answers: dict[str, str],
    bags: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate answers against in-cabinet bags (or a supplied subset)."""
    if bags is None:
        bags = collect_bags(conn)
    labels = feature_labels(conn)
    norm_answers = {key: normalize_value(val) for key, val in answers.items()}

    results: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    for bag in bags:
        features = {key: str(val) for key, val in bag["features"].items()}
        norm_features = {key: normalize_value(val) for key, val in features.items()}
        matched: list[str] = []
        mismatched: list[str] = []
        unverified: list[str] = []
        for feature, answer_norm in norm_answers.items():
            if feature not in norm_features:
                unverified.append(feature)
            elif norm_features[feature] == answer_norm:
                matched.append(feature)
            else:
                mismatched.append(feature)
        result = {
            "bag_id": bag["id"],
            "bag_code": bag["code"],
            "features": features,
            "correct_count": len(matched),
            "matched_features": matched,
            "matched_values": {
                feature: features[feature] for feature in matched
            },
            "mismatched_features": mismatched,
            "unverified_features": unverified,
            "is_candidate": not mismatched,
        }
        results.append(result)
        if not mismatched:
            candidates.append(result)

    can_issue = len(candidates) == 1 and candidates[0]["correct_count"] >= MIN_CORRECT

    # Once a slip can be issued no further checks/questions are offered.
    counter_checks = [] if can_issue else _counter_check_suggestions(
        candidates, answers, labels
    )
    questions = [] if can_issue else _question_suggestions(
        conn, candidates, answers, labels
    )

    return {
        "answers": answers,
        "bags": results,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "can_issue": can_issue,
        "min_correct_required": MIN_CORRECT,
        "counter_check_suggestions": counter_checks,
        "question_suggestions": questions,
        "feature_labels": labels,
    }


def _counter_check_suggestions(
    candidates: list[dict[str, Any]],
    answers: dict[str, str],
    labels: dict[str, str],
) -> list[dict[str, Any]]:
    """Missing answer-features on a candidate: only those are worth checking."""
    out: list[dict[str, Any]] = []
    for cand in candidates:
        for feature in answers:
            if feature in cand["features"]:
                continue
            label = labels.get(feature, feature)
            out.append(
                {
                    "bag_id": cand["bag_id"],
                    "bag_code": cand["bag_code"],
                    "feature": feature,
                    "feature_label": label,
                    "feature_present": False,
                    "question": (
                        f"请柜台核查 {cand['bag_code']} 的「{label}」并登记查实值。"
                    ),
                }
            )
    return out


def _question_suggestions(
    conn: sqlite3.Connection,
    candidates: list[dict[str, Any]],
    answers: dict[str, str],
    labels: dict[str, str],
) -> list[dict[str, Any]]:
    """Questions for the claimant: feature name only, never a value.

    * Several candidates: an unanswered feature present on every candidate
      whose registered values differ (distinguishes candidates).
    * Exactly one candidate but not enough evidence: any unanswered feature
      registered on that candidate (supplements evidence).
    """
    if not candidates:
        return []
    out: list[dict[str, Any]] = []
    for feature in feature_keys(conn):
        if feature in answers:
            continue
        label = labels.get(feature, feature)
        if not all(feature in cand["features"] for cand in candidates):
            continue
        if len(candidates) == 1:
            out.append(
                {
                    "feature": feature,
                    "feature_label": label,
                    "reason": "supplement_evidence",
                    "question": f"请补充「{label}」，以便补足核对证据。",
                }
            )
            continue
        values = {normalize_value(cand["features"][feature]) for cand in candidates}
        if len(values) > 1:
            out.append(
                {
                    "feature": feature,
                    "feature_label": label,
                    "reason": "distinguish_candidates",
                    "question": f"请补充「{label}」，以便区分候选布包。",
                }
            )
    out.sort(key=lambda item: item["reason"] != "distinguish_candidates")
    return out
