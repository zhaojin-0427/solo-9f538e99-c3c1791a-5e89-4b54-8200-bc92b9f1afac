#!/usr/bin/env python3
"""Self-test for the claim desk, runnable against a live server or in-process.

Usage:
    python scripts/self_test.py                       # starts its own server on :8010
    python scripts/self_test.py --base-url http://127.0.0.1:8000

Scenario -- similar bags in two groups plus late additions:

* Counter-check path: B-001/B-002/B-003 look alike.  Claimant 甲 gives
  lining + strap; only B-001 survives with 1 correct and it lacks the
  checked strap value, so the counter is asked to check B-001 on that
  feature.  Record "extra bags checked" = 1, then issue and hand over.
* Question path: B-004/B-005 look alike.  Claimant 乙 gives lining only;
  both candidates have the strap feature registered with different values,
  so one question separates them.  Answer it, issue the slip.
* After 乙's slip is issued, register a late identical bag B-006.  The
  handover recheck now finds two candidates and must refuse.
* Re-report / return / resume are exercised at the end.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def call(base: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def wait_for(base: str, seconds: float = 20.0) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call(base, "GET", "/healthz")
            if status == 200:
                return
        except OSError:
            pass
        time.sleep(0.4)
    raise SystemExit(f"server at {base} did not become healthy")


def run(base: str) -> int:
    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        print(("PASS  " if condition else "FAIL  ") + message)
        if not condition:
            failures.append(message)

    # ------------------------------------------------------------- register
    bags = {
        "B-001": {"lining_color": "酒红", "exterior_color": "藏青"},
        "B-002": {"lining_color": "酒红", "exterior_color": "藏青", "strap_feature": "细肩带"},
        "B-003": {"lining_color": "米白", "exterior_color": "藏青", "strap_feature": "宽肩带"},
        "B-004": {"lining_color": "墨绿", "strap_feature": "宽肩带"},
        "B-005": {"lining_color": "墨绿", "strap_feature": "细肩带"},
    }
    for code, features in bags.items():
        status, _ = call(base, "POST", "/api/bags", {"code": code, "features": features})
        check(status == 201, f"登记布包 {code}")

    # ------------------------------------------- claim 甲: counter-check path
    status, jia = call(
        base, "POST", "/api/claims",
        {"claimant": "自测-甲", "answers": {"lining_color": "酒红", "strap_feature": "宽肩带"}},
    )
    check(status == 201, "报单 自测-甲")
    cn_jia = jia["claim_no"]
    cands = [(b["bag_code"], b["correct_count"]) for b in jia["evaluation"]["bags"]]
    print("  甲 候选:", cands)
    check(jia["evaluation"]["candidate_count"] == 1, "甲 仅一件在柜候选 B-001")
    check(
        jia["evaluation"]["candidates"][0]["correct_count"] == 1
        and jia["next_action"]["type"] == "check_counter",
        "甲 证据仅一项，提示柜台补查缺项",
    )
    suggestion = jia["next_action"]["suggestion"]
    check(suggestion["bag_code"] == "B-001", "建议补查 B-001")
    check(suggestion["feature"] == "strap_feature", "建议补查已答的提带特征")

    status, jia2 = call(
        base, "POST", f"/api/claims/{cn_jia}/counter-checks",
        {"bag_code": "B-001", "feature": "strap_feature", "value": "宽肩带"},
    )
    check(status == 200, "柜台补查 B-001 提带：宽肩带")
    stats = jia2["stats"]
    print(f"  甲 统计: 额外查包 {stats['counter_checks_extra_bags']} 只，补问 {stats['questions_asked']} 项")
    check(stats["counter_checks_extra_bags"] == 1, "记录额外查了 1 只包")
    check(stats["questions_asked"] == 0, "甲 未补问")
    check(jia2["evaluation"]["can_issue"] is True, "甲 现在可出单（答对两项）")
    status, ticket_jia = call(base, "POST", f"/api/claims/{cn_jia}/ticket")
    check(status == 200, "甲 出核对单")
    print("  甲 核对单:", ticket_jia["ticket"]["ticket_no"], "->", ticket_jia["ticket"]["bag_code"])
    status, handed_jia = call(
        base, "POST", f"/api/claims/{cn_jia}/handover", {"received_by": "柜台自测"}
    )
    check(status == 200 and handed_jia["status"] == "handed_over", "甲 交还成功")
    check(handed_jia["handover"]["bag_code"] == "B-001", "甲 交还的是核对单原件")
    status, again = call(
        base, "POST", f"/api/claims/{cn_jia}/handover", {"received_by": "柜台自测"}
    )
    check(status == 409 and again["code"] == "already_handed_over", "同一件不会重复交还")

    # --------------------------------------------- claim 乙: question path
    status, yi = call(
        base, "POST", "/api/claims",
        {"claimant": "自测-乙", "answers": {"lining_color": "墨绿"}},
    )
    check(status == 201, "报单 自测-乙")
    cn_yi = yi["claim_no"]
    print("  乙 候选:", [(b["bag_code"], b["correct_count"]) for b in yi["evaluation"]["candidates"]])
    check(yi["evaluation"]["candidate_count"] == 2, "乙 有两件候选")
    check(yi["next_action"]["type"] == "ask_claimant", "乙 提示补问可区分特征")
    check(yi["next_action"]["suggestion"]["feature"] == "strap_feature", "建议补问提带特征")

    status, asked = call(base, "POST", f"/api/claims/{cn_yi}/questions")
    check(status == 201, "乙 补问一项")
    question = asked["question"]
    leaked = [
        value for value in ("宽肩带", "细肩带") if value in question["question"]
    ]
    check(not leaked, "补问只给问题，不含柜台查实值")
    print("  乙 补问:", question["question"])
    status, yi2 = call(
        base, "POST", f"/api/claims/{cn_yi}/questions/{question['id']}/answer",
        {"feature": question["feature"], "value": "宽肩带"},
    )
    check(status == 200, "乙 回答补问")
    stats = yi2["stats"]
    print(f"  乙 统计: 额外查包 {stats['counter_checks_extra_bags']} 只，补问 {stats['questions_asked']} 项")
    check(stats["questions_asked"] == 1, "记录补问了 1 项")
    check(stats["counter_checks_extra_bags"] == 0, "乙 未额外查包")
    check(yi2["evaluation"]["can_issue"] is True, "乙 可出单（答对两项）")
    status, ticket_yi = call(base, "POST", f"/api/claims/{cn_yi}/ticket")
    check(status == 200, "乙 出核对单")
    tk = ticket_yi["ticket"]
    print("  乙 核对单:", tk["ticket_no"], "->", tk["bag_code"])

    # -------------------------------- late identical bag breaks the recheck
    status, _ = call(
        base, "POST", "/api/bags",
        {"code": "B-006", "features": {"lining_color": "墨绿", "strap_feature": "宽肩带"}},
    )
    check(status == 201, "出单后补录相似件 B-006")
    status, yi3 = call(base, "GET", f"/api/claims/{cn_yi}")
    check(yi3["evaluation"]["candidate_count"] == 2, "补录后候选不再唯一")
    status, refused = call(
        base, "POST", f"/api/claims/{cn_yi}/handover", {"received_by": "柜台自测"}
    )
    print("  乙 交还复核:", status, refused.get("code"), refused.get("next_action", {}).get("type"))
    check(status == 409, "交还复核未通过，拒绝交还")
    check(refused["code"] == "handover_recheck_failed", "拒绝原因是复核不再唯一指向原件")
    check(yi3["ticket"]["active"] is True, "核对单仍有效，供人工复核")

    # ------------------------------------------------------ duplicate report
    status, dup = call(
        base, "POST", "/api/claims",
        {"claimant": "自测-乙", "answers": {"lining_color": "墨绿"}},
    )
    check(
        status == 201 and dup["claim_no"] == cn_yi and dup["duplicate_report"],
        "同单重报返回原回执",
    )
    check(dup["receipt"] == yi["receipt"], "重报回执内容与原件一致")

    # -------------------------------------------------------- return/resume
    status, san = call(
        base, "POST", "/api/claims",
        {"claimant": "自测-丙", "answers": {"lining_color": "米白"}},
    )
    cn_san = san["claim_no"]
    status, ret = call(
        base, "POST", f"/api/claims/{cn_san}/return", {"reason": "证件不全"}
    )
    check(status == 200 and ret["status"] == "returned", "退回成功")
    check(ret["handover"] is None, "退回不记交还")
    check(ret["answers"] == san["answers"], "退回保留答案")
    status, res = call(base, "POST", f"/api/claims/{cn_san}/resume")
    check(status == 200 and res["answers"] == san["answers"], "续办保留答案")

    # --------------------------------------- manual review: nothing can separate
    status, wu = call(
        base, "POST", "/api/claims",
        {"claimant": "自测-戊", "answers": {"lining_color": "墨绿", "strap_feature": "宽肩带"}},
    )
    check(status == 201, "报单 自测-戊")
    print("  戊 候选:", [(b["bag_code"], b["correct_count"]) for b in wu["evaluation"]["candidates"]])
    check(wu["next_action"]["type"] == "manual_review", "无可补查补问时提示转人工")
    check(
        not wu["evaluation"]["counter_check_suggestions"]
        and not wu["evaluation"]["question_suggestions"],
        "戊 确实无补查、补问项",
    )
    status, manual = call(base, "POST", f"/api/claims/{wu['claim_no']}/manual-review")
    check(status == 200 and manual["status"] == "manual_review", "转人工成功")

    print()
    if failures:
        print(f"结果: {len(failures)} 项失败")
        return 1
    print("结果: 全部通过")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    if args.base_url:
        wait_for(args.base_url)
        return run(args.base_url)

    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        sys.path.insert(0, str(ROOT))
        env["LOSTFOUND_DB"] = os.path.join(tmp, "selftest.db")
        env["PYTHONPATH"] = str(ROOT) + (
            ":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(args.port)],
            cwd=ROOT, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            wait_for(f"http://127.0.0.1:{args.port}")
            return run(f"http://127.0.0.1:{args.port}")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    raise SystemExit(main())
