"""Concurrency checks: one bag can only be handed over once."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, service  # noqa: E402


@pytest.fixture()
def desk(tmp_path, monkeypatch):
    path = tmp_path / "concurrent.db"
    monkeypatch.setenv("LOSTFOUND_DB", str(path))
    db.init_db(path)
    return path


def _prepare(path):
    conn = db.connect(path)
    service.register_bag(
        conn, "B-001", {"lining_color": "酒红", "exterior_color": "藏青"}
    )
    claim, _ = service.create_claim(
        conn,
        "甲",
        {"lining_color": "酒红", "exterior_color": "藏青"},
    )
    service.issue_ticket(conn, claim["claim_no"])
    conn.close()
    return claim["claim_no"]


def test_concurrent_handover_only_one_wins(desk):
    claim_no = _prepare(desk)
    results: list[tuple[str, str]] = []
    barrier = threading.Barrier(4)

    def worker(name: str):
        conn = db.connect(desk)
        try:
            barrier.wait()
            service.handover(conn, claim_no, name)
            results.append(("ok", name))
        except service.DeskError as exc:
            results.append((exc.code, name))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(f"柜台{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 4
    assert sum(1 for code, _ in results if code == "ok") == 1, results
    conn = db.connect(desk)
    assert conn.execute("SELECT COUNT(*) AS n FROM handovers").fetchone()["n"] == 1
    assert conn.execute(
        "SELECT status FROM bags WHERE code = 'B-001'"
    ).fetchone()["status"] == "handed_over"
    conn.close()


def test_concurrent_ticket_issue_creates_one_ticket(desk):
    conn = db.connect(desk)
    service.register_bag(conn, "B-001", {"lining_color": "酒红", "exterior_color": "藏青"})
    claim, _ = service.create_claim(
        conn, "甲", {"lining_color": "酒红", "exterior_color": "藏青"}
    )
    claim_no = claim["claim_no"]
    conn.close()

    barrier = threading.Barrier(4)
    ticket_nos: list[str] = []
    errors: list[str] = []

    def worker():
        conn = db.connect(desk)
        try:
            barrier.wait()
            result = service.issue_ticket(conn, claim_no)
            ticket_nos.append(result["ticket"]["ticket_no"])
        except Exception as exc:  # pragma: no cover - surfaced in assertion
            errors.append(repr(exc))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert len(set(ticket_nos)) == 1, ticket_nos
    conn = db.connect(desk)
    assert conn.execute("SELECT COUNT(*) AS n FROM tickets").fetchone()["n"] == 1
    conn.close()
