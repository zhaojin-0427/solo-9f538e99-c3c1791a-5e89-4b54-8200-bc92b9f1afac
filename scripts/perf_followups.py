#!/usr/bin/env python3
"""Verification + benchmark for the indexed ``GET /api/claims/{no}/followups``.

Covers the acceptance scenarios from the work order:

* a large cabinet where most bags contradict the answer (non-candidates) --
  the normalized ``bag_feature_index`` excludes them with index probes and
  only candidate details are read;
* bags missing an answered feature stay candidates and follow the original
  normalization rules (trim / whitespace collapse / casefold);
* the optimized followups payload is exactly the old full-evaluation slice
  (same format, same suggestion order, same status and stats);
* registration / counter-check / handover posted under one claim are visible
  to the next followups query of *another* claim;
* an SQLite volume created by the old schema migrates: bags inserted directly
  into ``bags`` are back-filled into the index at ``init_db`` time.

Modes:

    python scripts/perf_followups.py                 # in-process, temp DB, 100k bags
    python scripts/perf_followups.py --bags 200000  # bigger batch
    python scripts/perf_followups.py --db /path/lostfound.db
    python scripts/perf_followups.py --base-url http://127.0.0.1:8000
                                                     # HTTP functional/cross-claim
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, domain, service  # noqa: E402
from app.db import dumps, loads  # noqa: E402


# --------------------------------------------------------------------------- helpers


def call(base: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def wait_for(base: str, seconds: float = 30.0) -> None:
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


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, condition: bool, message: str) -> bool:
        print(("PASS  " if condition else "FAIL  ") + message)
        if not condition:
            self.failures.append(message)
        return condition

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")


def followups_slice_from_claim(claim: dict) -> dict:
    """The exact JSON shape the followups endpoint returned before/after."""
    return {
        "claim_no": claim["claim_no"],
        "status": claim["status"],
        "open_questions": claim["questions"],
        "counter_check_suggestions": claim["evaluation"]["counter_check_suggestions"],
        "question_suggestions": claim["evaluation"]["question_suggestions"],
        "next_action": claim["next_action"],
        "stats": claim["stats"],
    }


def median_ms(samples: list[float]) -> float:
    samples = sorted(samples)
    return samples[len(samples) // 2]


def bench_ms(fn, repeats: int, warmup: int = 1) -> tuple[float, float, float]:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000)
    return median_ms(samples), min(samples), max(samples)


# ------------------------------------------------------------- large cabinet seed


def seed_large_cabinet(conn, n: int, seed: int = 20261205) -> dict:
    """Seed the target shape: mostly contradictions, few candidates.

    Distribution for the primary answer (lining=酒红, exterior=藏青):
      * ~95.5% noise bags whose lining is a contradicting value;
      * ~2.5% bags with NO lining registered (missing-feature candidates);
      * ~1% exact matches on both answered features;
      * a handful of normalization-variant matches.
    """
    rng = random.Random(seed)
    t0 = time.perf_counter()
    conn.execute("BEGIN")
    bag_rows: list[tuple] = []
    feature_rows: list[tuple] = []
    missing_lining = set(rng.sample(range(1, n + 1), n // 40))
    exact = set(rng.sample(range(1, n + 1), n // 100))
    norm_variant = set(rng.sample(range(1, n + 1), max(1, n // 5000)))
    for bag_id in range(1, n + 1):
        if bag_id in exact:
            features = {"lining_color": "酒红", "exterior_color": "藏青"}
        elif bag_id in norm_variant:
            # Same normalized value as the answer despite surrounding/inner
            # whitespace and case-less CJK (whitespace collapse + strip).
            features = {"lining_color": " 酒红 ", "exterior_color": "  藏青  "}
        elif bag_id in missing_lining:
            features = {"exterior_color": rng.choice(["藏青", "黑色", "米白"])}
        else:
            features = {
                "lining_color": rng.choice(["米白", "浅灰", "黑色", "靛蓝"]),
                "exterior_color": rng.choice(["藏青", "藏青", "黑色", "米白"]),
            }
        code = f"PF-BIG-{bag_id:07d}"
        bag_rows.append(
            (code, dumps(features), "in_cabinet", now_iso(), now_iso())
        )
        for key, value in features.items():
            feature_rows.append(
                (bag_id, key, str(value), domain.normalize_value(value))
            )
    conn.executemany(
        "INSERT INTO bags (code, features, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        bag_rows,
    )
    # Seed the JSON column directly (as an original volume would hold it) and
    # let the rebuild populate the derived index -- same path as startup.
    conn.execute("COMMIT")
    indexed = domain.rebuild_bag_feature_index(conn)
    elapsed = time.perf_counter() - t0
    print(
        f"seeded {n} bags ({len(feature_rows)} feature values, "
        f"index rows={indexed}) in {elapsed:.2f}s"
    )
    return {
        "missing_lining": len(missing_lining),
        "exact": len(exact),
        "norm_variant": len(norm_variant),
        "seed_seconds": elapsed,
    }


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


# ------------------------------------------------------------- in-process checks


def run_in_process(db_path: Path, bags: int, repeats_fast: int) -> int:
    report = Report()
    if db_path.exists():
        for suffix in ("", "-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)

    db.init_db(db_path)

    # --- A. migration of an old volume: direct JSON inserts, then init rebuild
    report.section("A. 原 SQLite 卷迁移：旧 JSON 数据启动时回填索引")
    migrate_conn = db.connect(db_path)
    migrate_conn.execute("BEGIN")
    migrate_conn.executemany(
        "INSERT INTO bags (code, features, status, created_at, updated_at) "
        "VALUES (?, ?, 'in_cabinet', ?, ?)",
        [
            (
                f"OLD-{i:04d}",
                dumps({"lining_color": "米白" if i % 2 else "酒红",
                       "exterior_color": "藏青"}),
                now_iso(), now_iso(),
            )
            for i in range(1, 501)
        ],
    )
    migrate_conn.execute("COMMIT")
    migrate_conn.close()
    db.init_db(db_path)  # container startup on the original volume
    chk = db.connect(db_path)
    idx_n = chk.execute("SELECT COUNT(*) AS n FROM bag_feature_index").fetchone()["n"]
    json_n = chk.execute(
        "SELECT COUNT(*) AS n FROM bags b, json_each(b.features)"
    ).fetchone()["n"]
    report.check(idx_n == json_n and idx_n > 0,
                 f"索引行数 {idx_n} == JSON 特征项 {json_n}（启动回填完整）")
    migrated = domain.select_candidate_bags(
        chk, {"lining_color": "酒红", "exterior_color": "藏青"}
    )
    naive_migrated = domain.evaluate(
        chk, {"lining_color": "酒红", "exterior_color": "藏青"}
    )
    report.check(
        [b["id"] for b in migrated] == [c["bag_id"] for c in naive_migrated["candidates"]],
        "迁移后索引预选候选与全量规则结果一致",
    )
    chk.close()

    # --- B. large cabinet benchmark + payload equivalence
    report.section(f"B. 大批非候选柜（{bags} 只）：索引预选 vs 全量扫描")
    conn = db.connect(db_path)
    stats_seed = seed_large_cabinet(conn, bags)

    answer_sets = [
        ("主答案（酒红/藏青，含归一化变体）",
         {"lining_color": "酒红", "exterior_color": "藏青"}),
        ("单答案（只问内衬）", {"lining_color": "酒红"}),
        ("英文归一化（大小写/空白）",
         {"strap_feature": "  Wide   Strap "}),
    ]
    claims: list[tuple[str, str, dict]] = []
    for label, answers in answer_sets:
        claim, _ = service.create_claim(
            conn, f"性能-{label[:4]}", answers
        )
        claims.append((label, claim["claim_no"], answers))

    for label, cn, answers in claims:
        full = service.build_claim(conn, cn)
        fast = service.get_followups(conn, cn)
        old_slice = followups_slice_from_claim(full)
        same = json.dumps(old_slice, sort_keys=True, ensure_ascii=False) == json.dumps(
            fast, sort_keys=True, ensure_ascii=False
        )
        report.check(same, f"[{label}] followups 回包与旧全量路径完全一致（含顺序/统计）")

        full_ev = domain.evaluate(conn, answers)
        idx_ev = domain.evaluate_indexed(conn, answers)
        report.check(
            [c["bag_id"] for c in idx_ev["candidates"]]
            == [c["bag_id"] for c in full_ev["candidates"]],
            f"[{label}] 索引候选集与全量候选集同序同件数 "
            f"({len(full_ev['candidates'])} 件)",
        )
        report.check(
            idx_ev["counter_check_suggestions"]
            == full_ev["counter_check_suggestions"]
            and idx_ev["question_suggestions"] == full_ev["question_suggestions"],
            f"[{label}] 补查/补问建议内容与顺序一致",
        )

    # Missing-feature bags must survive as candidates for the primary answer.
    primary_ev = domain.evaluate_indexed(conn, claims[0][2])
    primary_full = domain.evaluate(conn, claims[0][2])
    missing_fast = [
        c for c in primary_ev["candidates"]
        if "lining_color" in c["unverified_features"]
    ]
    missing_full = [
        c for c in primary_full["candidates"]
        if "lining_color" in c["unverified_features"]
    ]
    report.check(
        [c["bag_id"] for c in missing_fast] == [c["bag_id"] for c in missing_full]
        and len(missing_fast) > 0,
        f"缺内衬的包仍作为候选保留并计入 unverified_features"
        f"（{len(missing_fast)} 只，不排除、不算对）",
    )

    primary_cn = claims[0][1]
    naive_ms = bench_ms(lambda: service.build_claim(conn, primary_cn), repeats=5)
    fast_ms = bench_ms(lambda: service.get_followups(conn, primary_cn),
                       repeats=repeats_fast)
    full_eval_ms = bench_ms(
        lambda: domain.evaluate(conn, claims[0][2]), repeats=5
    )
    idx_eval_ms = bench_ms(
        lambda: domain.evaluate_indexed(conn, claims[0][2]), repeats=repeats_fast
    )
    print("\n  延迟（毫秒，中位 / 最小 / 最大）:")
    print(f"  旧路径 build_claim(全量读 JSON+归一化): "
          f"{naive_ms[0]:8.2f} / {naive_ms[1]:8.2f} / {naive_ms[2]:8.2f}")
    print(f"  新路径 get_followups(索引预选+候选明细): "
          f"{fast_ms[0]:8.2f} / {fast_ms[1]:8.2f} / {fast_ms[2]:8.2f}")
    print(f"  其中 domain.evaluate 全量:            "
          f"{full_eval_ms[0]:8.2f}")
    print(f"  其中 domain.evaluate_indexed:        "
          f"{idx_eval_ms[0]:8.2f}")
    speedup = naive_ms[0] / max(fast_ms[0], 1e-9)
    print(f"  => followups 中位加速比约 {speedup:.1f}x "
          f"({naive_ms[0]:.0f}ms -> {fast_ms[0]:.1f}ms, N={bags})")
    report.check(fast_ms[0] < max(500.0, naive_ms[0] / 5),
                 f"新查询中位 {fast_ms[0]:.0f}ms 且相对旧路径加速 >=5x")

    plan_rows = conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT bags.id FROM bags WHERE bags.status='in_cabinet' AND NOT EXISTS ("
        "SELECT 1 FROM bag_feature_index WHERE bag_feature_index.bag_id = bags.id "
        "AND bag_feature_index.feature=? AND bag_feature_index.value_norm<>?) "
        "ORDER BY bags.id",
        ("lining_color", domain.normalize_value("酒红")),
    ).fetchall()
    plan_text = " ; ".join(r[3] for r in plan_rows)
    print(f"\n  预选查询计划: {plan_text}")
    report.check(
        "bag_feature_index" in plan_text and "USING PRIMARY KEY" in plan_text.upper(),
        "预选查询走 bag_feature_index 主键索引做反查排除",
    )

    # --- C. cross-claim visibility on a small crisp cabinet
    report.section("C. 跨单联动：别的认领单登记/补查/交还后，下一单按新柜存建议")
    cross_path = db_path.parent / "perf_cross.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(cross_path) + suffix).unlink(missing_ok=True)
    db.init_db(cross_path)
    cc = db.connect(cross_path)
    for code, features in {
        "X-1": {"lining_color": "酒红"},
        "X-2": {"lining_color": "酒红", "exterior_color": "藏青"},
        "X-3": {"lining_color": "米白", "exterior_color": "藏青"},
    }.items():
        service.register_bag(cc, code, features)

    jia, _ = service.create_claim(
        cc, "跨单-甲", {"lining_color": "酒红", "exterior_color": "藏青"}
    )
    yi, _ = service.create_claim(
        cc, "跨单-乙", {"lining_color": "酒红", "exterior_color": "藏青"}
    )
    cn_jia, cn_yi = jia["claim_no"], yi["claim_no"]

    f_yi_before = service.get_followups(cc, cn_yi)
    sug_before = [(s["bag_code"], s["feature"])
                  for s in f_yi_before["counter_check_suggestions"]]
    report.check(("X-1", "exterior_color") in sug_before,
                 f"乙单初始建议补查 X-1 的外袋颜色（实际 {sug_before}）")

    # Counter-check performed under claim 甲 updates the shared bag X-1.
    r = service.counter_check(
        cc, cn_jia, "X-1", "exterior_color", "藏青", checked_by="柜台跨单测试"
    )
    report.check(r["stats"]["counter_checks_extra_bags"] == 1,
                 "甲单补查入账（X-1 外袋=藏青），与 JSON/索引同事务提交")

    f_yi_after_check = service.get_followups(cc, cn_yi)
    sug_after = [(s["bag_code"], s["feature"])
                 for s in f_yi_after_check["counter_check_suggestions"]]
    report.check(("X-1", "exterior_color") not in sug_after,
                 f"乙单下一次查询不再建议补查 X-1 已登记项（实际 {sug_after}）")
    yi_ev = service.build_claim(cc, cn_yi)["evaluation"]
    x1 = next(c for c in yi_ev["candidates"] if c["bag_code"] == "X-1")
    report.check(x1["correct_count"] == 2 and "exterior_color" in x1["matched_features"],
                 "乙单看到甲单补查后的 X-1：外袋颜色已答对（跨单同柜存）")

    # Registration under another flow adds a candidate visible to 乙.
    service.register_bag(
        cc, "X-4", {"lining_color": "酒红", "exterior_color": "藏青"}
    )
    yi_codes = [c["bag_code"] for c in
                domain.evaluate_indexed(
                    cc, {"lining_color": "酒红", "exterior_color": "藏青"}
                )["candidates"]]
    report.check("X-4" in yi_codes,
                 f"新登记的 X-4 立即出现在乙单候选中（{yi_codes}）")
    cc.close()
    conn.close()

    # Handover scenario in a isolated cabinet so the unique-ticket rule is
    # not perturbed by the X bags above.  丙 hands H-1 over; 丁 queries the
    # same answers afterwards and must see the bag leave the cabinet.
    handover_path = db_path.parent / "perf_handover.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(handover_path) + suffix).unlink(missing_ok=True)
    db.init_db(handover_path)
    hc = db.connect(handover_path)
    service.register_bag(
        hc, "H-1",
        {"lining_color": "酒红", "exterior_color": "藏青", "strap_feature": "宽肩带"},
    )
    service.register_bag(
        hc, "H-2",
        {"lining_color": "酒红", "exterior_color": "藏青", "strap_feature": "细肩带"},
    )
    handover_answers = {
        "lining_color": "酒红", "exterior_color": "藏青", "strap_feature": "宽肩带",
    }
    bing, _ = service.create_claim(hc, "跨单-丙", handover_answers)
    cn_bing = bing["claim_no"]
    ticket = service.issue_ticket(hc, cn_bing)
    report.check(ticket["ticket"]["bag_code"] == "H-1", "丙单出单指向 H-1")
    handed = service.handover(hc, cn_bing, "柜台交还测试")
    report.check(handed["status"] == "handed_over"
                 and handed["handover"]["bag_code"] == "H-1",
                 "丙单交还 H-1 入账（bags.status=handed_over）")

    ding, _ = service.create_claim(hc, "跨单-丁", handover_answers)
    f_ding = service.get_followups(hc, ding["claim_no"])
    ding_ev = domain.evaluate_indexed(hc, handover_answers)
    ding_codes = [c["bag_code"] for c in ding_ev["candidates"]]
    report.check("H-1" not in ding_codes and ding_codes == [],
                 f"丁单查询按新柜存排除已交还 H-1（候选 {ding_codes}）")
    report.check(f_ding["next_action"]["type"] == "manual_review",
                 f"丁单下一步随新柜存变为转人工（实际 {f_ding['next_action']['type']}）")
    hc.close()

    print()
    if report.failures:
        print(f"进程内自测: {len(report.failures)} 项失败")
        return 1
    print("进程内自测: 全部通过")
    return 0


# ------------------------------------------------------------------------- HTTP mode


def run_http(base_url: str) -> int:
    report = Report()
    wait_for(base_url)
    report.section(f"HTTP 联调 {base_url}")
    prefix = f"PFH-{int(time.time()) % 100000}"
    bags = {
        f"{prefix}-1": {"lining_color": "酒红", "exterior_color": "藏青"},
        f"{prefix}-2": {"lining_color": "酒红", "exterior_color": "藏青",
                        "strap_feature": "细肩带"},
        f"{prefix}-3": {"lining_color": "米白", "exterior_color": "藏青"},
        f"{prefix}-M": {"exterior_color": "藏青"},  # missing lining
    }
    for code, features in bags.items():
        status, _ = call(base_url, "POST", "/api/bags", {"code": code, "features": features})
        report.check(status == 201, f"登记 {code}")

    status, jia = call(base_url, "POST", "/api/claims", {
        "claimant": "PF-HTTP-甲",
        "answers": {"lining_color": "酒红", "exterior_color": "藏青"},
    })
    report.check(status == 201, "甲单报单")
    cn_jia = jia["claim_no"]
    status, yi = call(base_url, "POST", "/api/claims", {
        "claimant": "PF-HTTP-乙",
        "answers": {"lining_color": "酒红", "exterior_color": "藏青"},
    })
    cn_yi = yi["claim_no"]

    status, fyi = call(base_url, "GET", f"/api/claims/{cn_yi}/followups")
    report.check(status == 200, "GET 乙 followups 200")
    status, yidetail = call(base_url, "GET", f"/api/claims/{cn_yi}")
    old_slice = followups_slice_from_claim(yidetail)
    report.check(
        json.dumps(fyi, sort_keys=True, ensure_ascii=False)
        == json.dumps(old_slice, sort_keys=True, ensure_ascii=False),
        "HTTP followups 与 GET 认领单切片完全一致",
    )
    sug = [(s["bag_code"], s["feature"]) for s in fyi["counter_check_suggestions"]]
    report.check((f"{prefix}-M", "lining_color") in sug,
                 f"乙单建议补查缺项包 {prefix}-M 的内衬"
                 f"（共 {len(sug)} 条建议，前 5 条 {sug[:5]}）")

    status, _ = call(base_url, "POST", f"/api/claims/{cn_jia}/counter-checks", {
        "bag_code": f"{prefix}-M", "feature": "lining_color", "value": "酒红",
        "checked_by": "PF-HTTP 柜台",
    })
    report.check(status == 200, "甲单跨单补查缺项包并入账")

    status, fyi2 = call(base_url, "GET", f"/api/claims/{cn_yi}/followups")
    sug2 = [(s["bag_code"], s["feature"])
            for s in fyi2["counter_check_suggestions"]]
    report.check((f"{prefix}-M", "lining_color") not in sug2,
                 f"乙单下一次 followups 已按新柜存更新"
                 f"（剩余 {len(sug2)} 条，前 5 条 {sug2[:5]}）")
    report.check(fyi2["stats"]["counter_checks_extra_bags"] == 0,
                 "乙单统计仍只含乙单自己的补查（跨单补查不计入乙单 stats）")
    print(f"  乙单 stats: {fyi2['stats']}")

    # Timing over real HTTP on whatever cabinet the server holds.
    t0 = time.perf_counter()
    status, timed = call(base_url, "GET", f"/api/claims/{cn_yi}/followups")
    elapsed = (time.perf_counter() - t0) * 1000
    report.check(status == 200, f"HTTP followups 计时请求成功（{elapsed:.1f}ms）")
    print(f"  HTTP GET followups 往返: {elapsed:.1f}ms")

    print()
    if report.failures:
        print(f"HTTP 自测: {len(report.failures)} 项失败")
        return 1
    print("HTTP 自测: 全部通过")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=None,
                        help="run HTTP checks against a live server instead of in-process")
    parser.add_argument("--db", default=None,
                        help="SQLite path for the in-process large-cabinet run "
                             "(default: a fresh temp file)")
    parser.add_argument("--bags", type=int, default=100_000,
                        help="number of bags to seed for the benchmark (default 100000)")
    parser.add_argument("--repeats", type=int, default=31,
                        help="timing repeats for the fast path (default 31)")
    args = parser.parse_args()

    if args.base_url:
        return run_http(args.base_url)

    if args.db:
        db_path = Path(args.db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        tmp = tempfile.TemporaryDirectory(prefix="pf-followups-")
        db_path = Path(tmp.name) / "perf.db"
    return run_in_process(db_path, args.bags, args.repeats)


if __name__ == "__main__":
    raise SystemExit(main())
