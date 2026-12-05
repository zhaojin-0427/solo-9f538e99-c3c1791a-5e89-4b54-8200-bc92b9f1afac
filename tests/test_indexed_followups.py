"""Tests for the indexed ``GET /api/claims/{no}/followups`` path.

Covers the performance work order:

* the normalized ``bag_feature_index`` pre-filter agrees with the full rule
  engine on large non-candidate cabinets, missing-feature bags and the
  original normalization rules;
* the followups payload is exactly the previous full-evaluation slice
  (format, order, status and stats);
* a pre-existing SQLite volume (JSON ``bags`` only) is back-filled at
  ``init_db`` time;
* mutations posted under one claim (counter-check / registration / handover)
  are visible to another claim's next followups query;
* the followups service path never falls back to scanning every bag's JSON.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, domain, service  # noqa: E402
from app.main import app  # noqa: E402


def _slice(claim: dict) -> dict:
    return {
        "claim_no": claim["claim_no"],
        "status": claim["status"],
        "open_questions": claim["questions"],
        "counter_check_suggestions": claim["evaluation"]["counter_check_suggestions"],
        "question_suggestions": claim["evaluation"]["question_suggestions"],
        "next_action": claim["next_action"],
        "stats": claim["stats"],
    }


@pytest.fixture()
def client(tmp_path, monkeypatch):
    path = tmp_path / "indexed.db"
    monkeypatch.setenv("LOSTFOUND_DB", str(path))
    db.init_db(path)
    with TestClient(app) as c:
        yield c
    db.init_db(path)


def register(client, bags):
    for code, features in bags.items():
        r = client.post("/api/bags", json={"code": code, "features": features})
        assert r.status_code == 201, r.text


def test_followups_payload_matches_full_claim_slice(client):
    register(
        client,
        {
            "B-001": {"lining_color": "酒红", "exterior_color": "藏青"},
            "B-002": {"lining_color": "酒红", "exterior_color": "藏青",
                      "strap_feature": "细肩带"},
            "B-003": {"lining_color": "米白", "exterior_color": "藏青",
                      "strap_feature": "宽肩带"},
            # Missing the answered lining feature: still a candidate.
            "B-MISS": {"exterior_color": "藏青"},
            # Normalization variants of the same values.
            "B-NORM": {"lining_color": " 酒红 ", "exterior_color": "  藏青  "},
            # Hard contradiction on the answered feature.
            "B-BAD": {"lining_color": "黑色", "exterior_color": "藏青"},
            # Case/whitespace normalization for an English feature value.
            "B-EN": {"lining_color": "酒红", "strap_feature": "Wide Strap"},
        },
    )
    claim = client.post(
        "/api/claims",
        json={"claimant": "甲",
              "answers": {"lining_color": "酒红", "exterior_color": "藏青"}},
    ).json()
    cn = claim["claim_no"]

    followups = client.get(f"/api/claims/{cn}/followups")
    assert followups.status_code == 200
    body = followups.json()
    detail = client.get(f"/api/claims/{cn}").json()
    assert body == _slice(detail)

    # Missing answered features produce counter-check suggestions in candidate
    # id order x sorted answer-key order: B-MISS lacks lining; B-EN lacks
    # exterior.  B-001/B-002/B-NORM have both and B-003/B-BAD contradict.
    assert [(s["bag_code"], s["feature"])
            for s in body["counter_check_suggestions"]] == [
        ("B-MISS", "lining_color"),
        ("B-EN", "exterior_color"),
    ]
    assert body["stats"] == {
        "counter_checks_extra_bags": 0,
        "counter_checks": 0,
        "questions_asked": 0,
        "open_questions": 0,
    }

    # The English normalization variant matches a case-folded answer.
    claim_en = client.post(
        "/api/claims",
        json={"claimant": "乙", "answers": {"strap_feature": "  wide   strap "}},
    ).json()
    en_follow = client.get(
        f"/api/claims/{claim_en['claim_no']}/followups"
    ).json()
    en_detail = client.get(f"/api/claims/{claim_en['claim_no']}").json()
    assert en_follow == _slice(en_detail)
    en_codes = {c["bag_code"] for c in en_detail["evaluation"]["candidates"]}
    assert "B-EN" in en_codes


def test_index_backfill_migrates_existing_json_volume(tmp_path, monkeypatch):
    """A volume written by the old schema has JSON bags and no index rows."""
    path = tmp_path / "old-volume.db"
    monkeypatch.setenv("LOSTFOUND_DB", str(path))
    db.init_db(path)

    conn = db.connect(path)
    conn.execute("BEGIN")
    conn.executemany(
        "INSERT INTO bags (code, features, status, created_at, updated_at) "
        "VALUES (?, ?, 'in_cabinet', ?, ?)",
        [
            ("OLD-1", json.dumps({"lining_color": "酒红",
                                  "exterior_color": "藏青"}), "t", "t"),
            ("OLD-2", json.dumps({"lining_color": "米白",
                                  "exterior_color": "藏青"}), "t", "t"),
            ("OLD-3", json.dumps({"exterior_color": "藏青"}), "t", "t"),
        ],
    )
    conn.execute("COMMIT")
    assert conn.execute("SELECT COUNT(*) AS n FROM bag_feature_index").fetchone()["n"] == 0
    conn.close()

    # Container startup on the mounted original volume rebuilds the index.
    db.init_db(path)
    conn = db.connect(path)
    assert conn.execute("SELECT COUNT(*) AS n FROM bag_feature_index").fetchone()["n"] == 5

    answers = {"lining_color": "酒红", "exterior_color": "藏青"}
    indexed_ids = [b["id"] for b in domain.select_candidate_bags(conn, answers)]
    full_ids = [c["bag_id"] for c in domain.evaluate(conn, answers)["candidates"]]
    assert indexed_ids == full_ids
    codes = {b["code"] for b in domain.select_candidate_bags(conn, answers)}
    # OLD-2 contradicts lining; OLD-3 misses lining and stays a candidate.
    assert codes == {"OLD-1", "OLD-3"}
    conn.close()


def test_followups_path_does_not_full_scan_bag_json(monkeypatch, tmp_path):
    path = tmp_path / "no-scan.db"
    monkeypatch.setenv("LOSTFOUND_DB", str(path))
    db.init_db(path)
    conn = db.connect(path)
    service.register_bag(
        conn, "B-1", {"lining_color": "酒红", "exterior_color": "藏青"}
    )
    claim, _ = service.create_claim(
        conn, "甲", {"lining_color": "酒红", "exterior_color": "藏青"}
    )

    def forbidden_collect(_conn):  # pragma: no cover - must never be called
        raise AssertionError("followups must not collect/parse every bag")

    monkeypatch.setattr(domain, "collect_bags", forbidden_collect)
    payload = service.get_followups(conn, claim["claim_no"])
    assert payload["next_action"]["type"] in {"issue_ticket", "check_counter",
                                              "ask_claimant", "manual_review"}
    conn.close()


def test_cross_claim_counter_check_updates_other_claim_followups(client):
    register(
        client,
        {
            "X-1": {"lining_color": "酒红"},
            "X-2": {"lining_color": "酒红", "exterior_color": "藏青"},
            "X-3": {"lining_color": "米白"},
        },
    )
    jia = client.post("/api/claims", json={
        "claimant": "甲",
        "answers": {"lining_color": "酒红", "exterior_color": "藏青"},
    }).json()
    yi = client.post("/api/claims", json={
        "claimant": "乙",
        "answers": {"lining_color": "酒红", "exterior_color": "藏青"},
    }).json()
    cn_jia, cn_yi = jia["claim_no"], yi["claim_no"]

    before = client.get(f"/api/claims/{cn_yi}/followups").json()
    assert ("X-1", "exterior_color") in [
        (s["bag_code"], s["feature"])
        for s in before["counter_check_suggestions"]
    ]

    # The check is booked under claim 甲 but updates the shared cabinet bag.
    r = client.post(
        f"/api/claims/{cn_jia}/counter-checks",
        json={"bag_code": "X-1", "feature": "exterior_color",
              "value": "藏青", "checked_by": "柜台"},
    )
    assert r.status_code == 200, r.text

    after = client.get(f"/api/claims/{cn_yi}/followups").json()
    assert ("X-1", "exterior_color") not in [
        (s["bag_code"], s["feature"])
        for s in after["counter_check_suggestions"]
    ]
    # 乙's own statistics are untouched by 甲's counter-check.
    assert after["stats"]["counter_checks"] == 0
    assert after["stats"]["counter_checks_extra_bags"] == 0

    detail_yi = client.get(f"/api/claims/{cn_yi}").json()
    assert after == _slice(detail_yi)


def test_cross_claim_handover_removes_bag_from_other_claim_query(client):
    register(
        client,
        {
            "H-1": {"lining_color": "酒红", "exterior_color": "藏青",
                    "strap_feature": "宽肩带"},
            "H-2": {"lining_color": "酒红", "exterior_color": "藏青",
                    "strap_feature": "细肩带"},
        },
    )
    answers = {"lining_color": "酒红", "exterior_color": "藏青",
               "strap_feature": "宽肩带"}
    bing = client.post("/api/claims", json={"claimant": "丙", "answers": answers}).json()
    ding = client.post("/api/claims", json={"claimant": "丁", "answers": answers}).json()

    ticket = client.post(f"/api/claims/{bing['claim_no']}/ticket")
    assert ticket.status_code == 200, ticket.text
    handover = client.post(
        f"/api/claims/{bing['claim_no']}/handover",
        json={"received_by": "柜台"},
    )
    assert handover.status_code == 200, handover.text

    f_ding = client.get(f"/api/claims/{ding['claim_no']}/followups").json()
    detail_ding = client.get(f"/api/claims/{ding['claim_no']}").json()
    assert f_ding == _slice(detail_ding)
    codes = {c["bag_code"] for c in detail_ding["evaluation"]["candidates"]}
    assert "H-1" not in codes
    assert f_ding["next_action"]["type"] == "manual_review"


def test_followups_state_mapping_for_returned_and_handed_over(client):
    register(
        client,
        {"B-1": {"lining_color": "酒红", "exterior_color": "藏青",
                 "strap_feature": "宽肩带"}},
    )
    # Returned claim: answers preserved, next action is resume.
    ret = client.post("/api/claims", json={
        "claimant": "退回甲",
        "answers": {"lining_color": "酒红", "exterior_color": "藏青"},
    }).json()
    cn_ret = ret["claim_no"]
    r = client.post(f"/api/claims/{cn_ret}/return", json={"reason": "证件不全"})
    assert r.status_code == 200
    f_ret = client.get(f"/api/claims/{cn_ret}/followups").json()
    assert f_ret["status"] == "returned"
    assert f_ret["next_action"]["type"] == "resume"
    assert f_ret == _slice(client.get(f"/api/claims/{cn_ret}").json())

    # Handed-over claim: terminal state and no next step.
    done = client.post("/api/claims", json={
        "claimant": "交还乙",
        "answers": {"lining_color": "酒红", "exterior_color": "藏青",
                    "strap_feature": "宽肩带"},
    }).json()
    cn_done = done["claim_no"]
    assert client.post(f"/api/claims/{cn_done}/ticket").status_code == 200
    assert client.post(
        f"/api/claims/{cn_done}/handover", json={"received_by": "柜台"}
    ).status_code == 200
    f_done = client.get(f"/api/claims/{cn_done}/followups").json()
    assert f_done["status"] == "handed_over"
    assert f_done["next_action"]["type"] == "none"
    assert f_done == _slice(client.get(f"/api/claims/{cn_done}").json())


@pytest.mark.parametrize("n_bags", [20_000])
def test_large_cabinet_followups_fast_and_correct(tmp_path, monkeypatch, n_bags):
    """Seed a cabinet dominated by contradictions; the query must stay fast."""
    import random

    path = tmp_path / "large.db"
    monkeypatch.setenv("LOSTFOUND_DB", str(path))
    db.init_db(path)

    rng = random.Random(7)
    conn = db.connect(path)
    conn.execute("BEGIN")
    rows = []
    for i in range(1, n_bags + 1):
        if i % 100 == 0:
            features = {"lining_color": "酒红", "exterior_color": "藏青"}
        elif i % 40 == 0:
            features = {"exterior_color": "藏青"}  # missing lining
        else:
            features = {
                "lining_color": rng.choice(["米白", "浅灰", "黑色"]),
                "exterior_color": rng.choice(["藏青", "黑色"]),
            }
        rows.append((f"BIG-{i:07d}", json.dumps(features, ensure_ascii=False,
                                                separators=(",", ":")),
                     "in_cabinet", "t", "t"))
    conn.executemany(
        "INSERT INTO bags (code, features, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)", rows,
    )
    conn.execute("COMMIT")
    conn.close()

    # App startup (TestClient lifespan) rebuilds the index from the JSON.
    with TestClient(app) as client:
        claim = client.post(
            "/api/claims",
            json={"claimant": "大批量",
                  "answers": {"lining_color": "酒红", "exterior_color": "藏青"}},
        )
        assert claim.status_code == 201, claim.text
        cn = claim.json()["claim_no"]

        # Warm up once (includes any statement planning), then time.
        r = client.get(f"/api/claims/{cn}/followups")
        assert r.status_code == 200
        t0 = time.perf_counter()
        for _ in range(10):
            r = client.get(f"/api/claims/{cn}/followups")
        elapsed_ms = (time.perf_counter() - t0) * 1000 / 10
        body = r.json()
        detail = client.get(f"/api/claims/{cn}").json()
        assert body == _slice(detail)
        # Only the small surviving candidate set is evaluated; generously loose
        # threshold for shared CI runners.
        assert elapsed_ms < 1000, f"followups took {elapsed_ms:.0f}ms"
        assert detail["evaluation"]["candidate_count"] < n_bags // 10
