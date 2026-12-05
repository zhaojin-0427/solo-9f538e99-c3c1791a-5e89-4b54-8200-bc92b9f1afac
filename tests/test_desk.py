"""End-to-end tests for the claim desk through the HTTP API."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# The app reads LOSTFOUND_DB at connection time; point it at a temp DB.
os.environ.setdefault("LOSTFOUND_DB", "/tmp/lostfound_pytest.db")

from app.main import app  # noqa: E402
from app import db  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    path = tmp_path / "desk.db"
    monkeypatch.setenv("LOSTFOUND_DB", str(path))
    with TestClient(app) as c:
        yield c
    db.init_db(path)


def register(client, bags):
    for code, features in bags.items():
        r = client.post("/api/bags", json={"code": code, "features": features})
        assert r.status_code == 201, r.text


SIMILAR_BAGS = {
    "B-001": {
        "lining_color": "酒红",
        "exterior_color": "藏青",
        "strap_feature": "宽肩带",
    },
    "B-002": {
        "lining_color": "酒红",
        "exterior_color": "藏青",
        "strap_feature": "细肩带",
    },
    "B-003": {
        "lining_color": "米白",
        "exterior_color": "藏青",
        "strap_feature": "宽肩带",
    },
}


def test_unchecked_feature_neither_excludes_nor_counts(client):
    """An bag lacking the answered feature stays a candidate at 0 correct."""
    register(
        client,
        {
            "B-001": {"lining_color": "酒红"},
            "B-002": {"lining_color": "米白"},
        },
    )
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"exterior_color": "藏青"}},
    ).json()
    bags = {b["bag_code"]: b for b in claim["evaluation"]["bags"]}
    assert bags["B-001"]["is_candidate"] and bags["B-002"]["is_candidate"]
    assert bags["B-001"]["correct_count"] == 0
    assert set(bags["B-001"]["unverified_features"]) == {"exterior_color"}
    assert claim["status"] == "awaiting_evidence"
    assert claim["next_action"]["type"] == "check_counter"


def test_ticket_requires_unique_candidate_and_two_correct(client):
    register(
        client,
        {
            "B-001": {"lining_color": "酒红", "exterior_color": "藏青"},
            "B-002": {"lining_color": "酒红", "exterior_color": "藏青"},
        },
    )
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青"}},
    ).json()
    assert claim["evaluation"]["candidate_count"] == 2
    assert claim["evaluation"]["can_issue"] is False
    r = client.post(f"/api/claims/{claim['claim_no']}/ticket")
    assert r.status_code == 409
    assert r.json()["code"] == "ticket_not_ready"
    # Both bags are fully checked on every answered feature and nothing else
    # is checked on either, so neither a check nor a question can separate them.
    assert r.json()["next_action"]["type"] == "manual_review"
    assert claim["status"] == "manual_review"


def test_one_correct_answer_is_not_enough(client):
    register(client, {"B-001": {"lining_color": "酒红", "exterior_color": "藏青"}})
    claim = client.post(
        "/api/claims", json={"claimant": "甲", "answers": {"lining_color": "酒红"}}
    ).json()
    assert claim["evaluation"]["candidate_count"] == 1
    assert claim["evaluation"]["can_issue"] is False
    assert claim["next_action"]["type"] == "ask_claimant"
    r = client.post(f"/api/claims/{claim['claim_no']}/ticket")
    assert r.status_code == 409


def test_counter_check_unlocks_ticket_and_counts_extra_bag(client):
    register(
        client,
        {
            "B-001": {"lining_color": "酒红"},
            "B-002": {"lining_color": "酒红", "exterior_color": "藏青"},
            "B-003": {"lining_color": "米白"},
        },
    )
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青"}},
    ).json()
    cn = claim["claim_no"]
    assert claim["next_action"]["type"] == "check_counter"
    suggestion = claim["next_action"]["suggestion"]
    assert suggestion["bag_code"] == "B-001"
    assert suggestion["feature"] == "exterior_color"

    # Counter finds the missing value differs: B-001 drops out as a candidate.
    r = client.post(
        f"/api/claims/{cn}/counter-checks",
        json={"bag_code": "B-001", "feature": "exterior_color", "value": "墨绿"},
    )
    body = r.json()
    assert r.status_code == 200
    assert body["stats"]["counter_checks_extra_bags"] == 1
    assert body["evaluation"]["can_issue"] is True
    assert body["evaluation"]["candidate_count"] == 1
    assert body["evaluation"]["candidates"][0]["bag_code"] == "B-002"


def test_counter_check_only_for_answered_feature(client):
    register(client, {"B-001": {"lining_color": "酒红"}})
    claim = client.post(
        "/api/claims", json={"claimant": "甲", "answers": {"exterior_color": "藏青"}}
    ).json()
    r = client.post(
        f"/api/claims/{claim['claim_no']}/counter-checks",
        json={"bag_code": "B-001", "feature": "strap_feature", "value": "宽肩带"},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "no_matching_answer"


def test_counter_check_rejects_non_candidate(client):
    register(
        client,
        {
            "B-001": {"lining_color": "酒红"},
            "B-002": {"lining_color": "米白"},
        },
    )
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青"}},
    ).json()
    r = client.post(
        f"/api/claims/{claim['claim_no']}/counter-checks",
        json={"bag_code": "B-002", "feature": "exterior_color", "value": "藏青"},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "bag_not_candidate"


def test_question_names_feature_without_value_and_disambiguates(client):
    register(client, SIMILAR_BAGS)
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青"}},
    ).json()
    cn = claim["claim_no"]
    assert claim["next_action"]["type"] == "ask_claimant"
    question = claim["next_action"]["suggestion"]
    assert question["feature"] == "strap_feature"
    assert question["question"] == "请补充「提带特征」，以便区分候选布包。"

    r = client.post(f"/api/claims/{cn}/questions")
    assert r.status_code == 201
    asked = r.json()["question"]
    assert asked["status"] == "open"
    # No registered values leak into the question.
    assert all(
        features["strap_feature"] not in asked["question"]
        for features in SIMILAR_BAGS.values()
    )

    r = client.post(
        f"/api/claims/{cn}/questions/{asked['id']}/answer",
        json={"feature": "strap_feature", "value": "宽肩带"},
    )
    body = r.json()
    assert body["stats"]["questions_asked"] == 1
    assert body["evaluation"]["can_issue"] is True
    assert body["evaluation"]["candidates"][0]["bag_code"] == "B-001"


def test_question_requires_feature_on_every_candidate(client):
    register(
        client,
        {
            "B-001": {"lining_color": "酒红"},
            "B-002": {"lining_color": "酒红", "strap_feature": "细肩带"},
        },
    )
    claim = client.post(
        "/api/claims", json={"claimant": "甲", "answers": {"lining_color": "酒红"}}
    ).json()
    cn = claim["claim_no"]
    # strap_feature is missing on B-001, exterior is unchecked everywhere.
    assert claim["evaluation"]["question_suggestions"] == []
    assert claim["evaluation"]["counter_check_suggestions"] == []
    assert claim["status"] == "manual_review"
    r = client.post(f"/api/claims/{cn}/manual-review")
    assert r.status_code == 200
    assert r.json()["status"] == "manual_review"
    # manual review is refused while a step is still available
    r = client.post(f"/api/claims/{cn}/ticket")
    assert r.status_code == 409


def test_manual_review_refused_when_followup_available(client):
    register(
        client,
        {
            "B-001": {"lining_color": "酒红", "exterior_color": "藏青"},
            "B-002": {"lining_color": "米白", "exterior_color": "藏青"},
        },
    )
    claim = client.post(
        "/api/claims", json={"claimant": "甲", "answers": {"lining_color": "酒红"}}
    ).json()
    r = client.post(f"/api/claims/{claim['claim_no']}/manual-review")
    assert r.status_code == 409
    assert r.json()["code"] == "followup_available"


def test_manual_review_when_no_step_remains(client):
    register(client, {"B-001": {"lining_color": "酒红"}, "B-002": {"lining_color": "米白"}})
    claim = client.post(
        "/api/claims", json={"claimant": "甲", "answers": {"lining_color": "酒红"}}
    ).json()
    assert claim["evaluation"]["candidate_count"] == 1
    assert claim["next_action"]["type"] == "manual_review"
    r = client.post(f"/api/claims/{claim['claim_no']}/manual-review")
    assert r.status_code == 200
    assert r.json()["status"] == "manual_review"


def test_handover_rechecks_all_answers_and_current_bags(client):
    register(client, SIMILAR_BAGS)
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青", "strap_feature": "宽肩带"}},
    ).json()
    cn = claim["claim_no"]
    assert claim["evaluation"]["can_issue"]
    ticket = client.post(f"/api/claims/{cn}/ticket").json()["ticket"]
    assert ticket["bag_code"] == "B-001"
    assert ticket["correct_count"] == 3

    # After the slip is issued, a similar bag is entered late.  It satisfies
    # every answer, so the recheck no longer points uniquely at the slip's
    # original bag -> handover must refuse.
    r = client.post(
        "/api/bags",
        json={
            "code": "B-004",
            "features": {"lining_color": "酒红", "exterior_color": "藏青", "strap_feature": "宽肩带"},
        },
    )
    assert r.status_code == 201
    claim_after = client.get(f"/api/claims/{cn}").json()
    assert claim_after["evaluation"]["candidate_count"] == 2
    r = client.post(f"/api/claims/{cn}/handover", json={"received_by": "柜台乙"})
    assert r.status_code == 409
    assert r.json()["code"] == "handover_recheck_failed"
    assert r.json()["next_action"]["type"] in {"check_counter", "ask_claimant", "manual_review"}
    # Bag is still in the cabinet; no handover recorded.
    bags = client.get("/api/bags").json()
    assert bags["in_cabinet"] == 4
    assert client.get(f"/api/claims/{cn}").json()["handover"] is None


def test_handover_succeeds_and_is_recorded_only_once(client):
    register(client, SIMILAR_BAGS)
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青", "strap_feature": "宽肩带"}},
    ).json()
    cn = claim["claim_no"]
    client.post(f"/api/claims/{cn}/ticket")
    r = client.post(f"/api/claims/{cn}/handover", json={"received_by": "柜台乙"})
    body = r.json()
    assert r.status_code == 200
    assert body["status"] == "handed_over"
    assert body["handover"]["ticket_no"] is not None
    assert body["ticket"]["status"] == "consumed"
    bags = client.get("/api/bags").json()
    assert bags["in_cabinet"] == 2
    # A second handover for the same bag/claim is refused.
    r = client.post(f"/api/claims/{cn}/handover", json={"received_by": "柜台乙"})
    assert r.status_code == 409
    assert r.json()["code"] == "already_handed_over"
    # Another claim cannot hand over the same bag.
    other = client.post(
        "/api/claims",
        json={"claimant": "乙", "answers": {"lining_color": "酒红", "exterior_color": "藏青", "strap_feature": "宽肩带"}},
    ).json()
    r = client.post(f"/api/claims/{other['claim_no']}/ticket")
    assert r.status_code == 409
    assert r.json()["code"] == "ticket_not_ready"


def test_return_keeps_answers_and_does_not_record_handover(client):
    register(client, SIMILAR_BAGS)
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青"}},
    ).json()
    cn = claim["claim_no"]
    r = client.post(f"/api/claims/{cn}/return", json={"reason": "认领人证件不全"})
    body = r.json()
    assert body["status"] == "returned"
    assert body["handover"] is None
    assert body["answers"] == claim["answers"]
    bags = client.get("/api/bags").json()
    assert bags["in_cabinet"] == 3

    r = client.post(f"/api/claims/{cn}/resume")
    body = r.json()
    assert body["status"] in {"awaiting_evidence", "ready_for_ticket"}
    assert body["answers"] == claim["answers"]
    assert body["stats"]["questions_asked"] == 0
    r = client.post(f"/api/claims/{cn}/return", json={})
    assert r.json()["status"] == "returned"


def test_duplicate_report_returns_original_receipt(client):
    register(client, {"B-001": {"lining_color": "酒红", "exterior_color": "藏青"}})
    payload = {"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青"}}
    first = client.post("/api/claims", json=payload).json()
    second = client.post("/api/claims", json=payload).json()
    assert first["claim_no"] == second["claim_no"]
    assert second["duplicate_report"] is True
    assert second["receipt"] == first["receipt"]
    # Case/whitespace differences still identify the same report.
    third = client.post(
        "/api/claims",
        json={"claimant": " 甲 ", "answers": {"lining_color": " 酒红 ", "exterior_color": "藏青"}},
    ).json()
    assert third["claim_no"] == first["claim_no"]
    assert third["duplicate_report"] is True


def test_bag_feature_limit_and_duplicate_codes(client):
    r = client.post(
        "/api/bags",
        json={
            "code": "B-9",
            "features": {
                "lining_color": "红",
                "exterior_color": "蓝",
                "strap_feature": "宽",
                "hardware_feature": "金",
                "inner_item": "伞",
            },
        },
    )
    assert r.status_code == 201
    too_many = dict(r.json()["features"], extra="x")
    r = client.post("/api/bags", json={"code": "B-10", "features": too_many})
    assert r.status_code == 422
    r = client.post("/api/bags", json={"code": "B-9", "features": {"lining_color": "红"}})
    assert r.status_code == 409
    assert r.json()["code"] == "duplicate_bag_code"


def test_question_answer_feature_must_match(client):
    register(client, SIMILAR_BAGS)
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲", "answers": {"lining_color": "酒红", "exterior_color": "藏青"}},
    ).json()
    cn = claim["claim_no"]
    asked = client.post(f"/api/claims/{cn}/questions").json()["question"]
    r = client.post(
        f"/api/claims/{cn}/questions/{asked['id']}/answer",
        json={"feature": "inner_item", "value": "保温杯"},
    )
    assert r.status_code == 422
    assert r.json()["code"] == "question_feature_mismatch"


def test_adding_a_second_claimant_answer_cannot_overwrite(client):
    register(client, {"B-001": {"lining_color": "酒红"}})
    claim = client.post(
        "/api/claims", json={"claimant": "甲", "answers": {"lining_color": "酒红"}}
    ).json()
    r = client.post(
        f"/api/claims/{claim['claim_no']}/answers",
        json={"feature": "lining_color", "value": "米白"},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "answer_conflict"
