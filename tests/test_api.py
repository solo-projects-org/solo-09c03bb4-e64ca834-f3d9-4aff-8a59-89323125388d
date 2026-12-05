"""API 端到端自测：试算、落库、换报成功/冲突退回、持久化与校验。"""
from __future__ import annotations

import importlib
import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = os.path.join(tmpdir, "test.db")
    monkeypatch.setenv("ARCHIVE_DB_PATH", db_path)
    import app.main as main
    importlib.reload(main)  # 让模块级连接指向临时库
    with TestClient(main.app) as c:
        yield c, main, db_path


SAMPLE = {
    "screen_size": 2,
    "branch_doc_ids": ["A", "B"],
    "queries": [
        {"query_id": "q1", "candidates": [
            {"doc_id": "A", "score": 9},
            {"doc_id": "C", "score": 9},
            {"doc_id": "B", "score": 5},
        ]},
        {"query_id": "q2", "candidates": [
            {"doc_id": "B", "score": 7},
            {"doc_id": "C", "score": 7},
            {"doc_id": "D", "score": 7},
        ]},
        {"query_id": "q3", "candidates": [
            {"doc_id": "D", "score": 10},
            {"doc_id": "C", "score": 1},
        ]},
    ],
}


def test_health(client):
    c, _, _ = client
    assert c.get("/health").json() == {"status": "ok"}


def test_dry_run_does_not_persist(client):
    c, main, db_path = client
    resp = c.post("/batches/dry-run", json=SAMPLE)
    assert resp.status_code == 200
    body = resp.json()
    assert body["persisted"] is False
    assert 0 <= body["min"]["hit_count"] <= body["max"]["hit_count"] <= 3
    # 两份顺序都是涉及档号的全排列
    all_docs = set(body["all_doc_ids"])
    assert set(body["min"]["intake_order"]) == all_docs
    assert set(body["max"]["intake_order"]) == all_docs
    assert len(body["min"]["intake_order"]) == len(all_docs)
    # 试算不落库
    assert main._conn.execute(
        "SELECT COUNT(*) AS n FROM batches"
    ).fetchone()["n"] == 0


def test_create_and_get_batch_persistence(client):
    c, main, _ = client
    resp = c.post("/batches", json=SAMPLE)
    assert resp.status_code == 201
    body = resp.json()
    batch_id = body["batch_id"]
    assert body["persisted"] is True
    assert body["effective_evidence"] == {
        "version": 1, "kind": "original", "intake_order": None
    }

    got = c.get(f"/batches/{batch_id}").json()
    assert got["screen_size"] == 2
    assert got["branch_doc_ids"] == ["A", "B"]
    assert got["effective_evidence"]["version"] == 1
    bounds = {x["bound"]: x["hit_count"] for x in got["computations"]}
    assert bounds["min"] == body["min"]["hit_count"]
    assert bounds["max"] == body["max"]["hit_count"]
    # 每次查询都给出可复算的首屏明细
    for comp in got["computations"]:
        assert len(comp["per_query_top_screen"]) == 3
        for item in comp["per_query_top_screen"]:
            assert len(item["top_screen"]) <= 2


def test_replacement_success_switches_effective_evidence(client):
    c, main, _ = client
    batch_id = c.post("/batches", json=SAMPLE).json()["batch_id"]
    order = ["D", "C", "B", "A"]  # 台账顺序

    resp = c.post(
        f"/batches/{batch_id}/replacement",
        json={"intake_order": order, "source": "台账2026", "note": "整批换报"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["accepted"] is True
    assert body["effective_evidence"]["version"] == 2
    assert body["exact"]["hit_count"] == body["exact"]["hit_count"]

    # 用同一顺序独立复算一次，核对 exact 命中数
    from app.db import load_queries
    from app.ranking import count_hits
    queries = load_queries(main._conn, batch_id)
    expected = count_hits(queries, order, 2, frozenset({"A", "B"}))
    assert body["exact"]["hit_count"] == expected

    got = c.get(f"/batches/{batch_id}").json()
    assert got["effective_evidence"]["version"] == 2
    assert got["effective_evidence"]["intake_order"] == order
    assert got["evidence_history"][0]["effective"] is False
    assert got["evidence_history"][1]["effective"] is True
    # 新版本只有一份 exact 核算
    assert [x["bound"] for x in got["computations"]] == ["exact"]
    assert got["replacement_attempts"][-1]["accepted"] is True


def test_replacement_conflict_rolls_back_and_serves_original(client):
    c, main, _ = client
    create = c.post("/batches", json=SAMPLE).json()
    batch_id = create["batch_id"]
    original_max = create["max"]["hit_count"]

    # 冲突 1：缺少档号且有多余档号
    resp = c.post(
        f"/batches/{batch_id}/replacement",
        json={"intake_order": ["A", "B", "C", "Z"]},
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["accepted"] is False
    assert "全排列" in body["reason"]
    assert body["effective_result"]["version"] == 1
    rollback_bounds = {
        x["bound"]: x["hit_count"]
        for x in body["effective_result"]["computations"]
    }
    assert rollback_bounds["max"] == original_max

    # 冲突 2：重复档号
    resp2 = c.post(
        f"/batches/{batch_id}/replacement",
        json={"intake_order": ["A", "A", "B", "C", "D"]},
    )
    assert resp2.status_code == 409
    assert "重复" in resp2.json()["reason"]

    # 生效证据未变，按原证据出数
    got = c.get(f"/batches/{batch_id}").json()
    assert got["effective_evidence"]["version"] == 1
    assert got["effective_evidence"]["kind"] == "original"
    assert len(got["replacement_attempts"]) == 2
    assert all(a["accepted"] is False for a in got["replacement_attempts"])

    # 冲突后仍可正常换报成功
    resp3 = c.post(
        f"/batches/{batch_id}/replacement",
        json={"intake_order": ["A", "B", "C", "D"]},
    )
    assert resp3.status_code == 200
    assert resp3.json()["effective_evidence"]["version"] == 2


def test_integer_doc_ids_and_validation_errors(client):
    c, _, _ = client
    payload = {
        "screen_size": 1,
        "branch_doc_ids": [1],
        "queries": [
            {"candidates": [
                {"doc_id": 1, "score": 5},
                {"doc_id": 2, "score": 5},
            ]},
        ],
    }
    resp = c.post("/batches", json=payload)
    assert resp.status_code == 201
    assert resp.json()["branch_doc_ids"] == ["1"]

    # 分馆档号不在候选中
    bad = {
        "screen_size": 1,
        "branch_doc_ids": ["X"],
        "queries": [{"candidates": [{"doc_id": "A", "score": 1}]}],
    }
    assert c.post("/batches", json=bad).status_code == 422

    # 查询内档号重复
    bad2 = {
        "screen_size": 1,
        "branch_doc_ids": ["A"],
        "queries": [{"candidates": [
            {"doc_id": "A", "score": 1},
            {"doc_id": "A", "score": 2},
        ]}],
    }
    assert c.post("/batches", json=bad2).status_code == 422

    # 超过 50 次查询
    big = {
        "screen_size": 1,
        "branch_doc_ids": ["A"],
        "queries": [
            {"candidates": [{"doc_id": "A", "score": 1}]} for _ in range(51)
        ],
    }
    assert c.post("/batches", json=big).status_code == 422


def test_unknown_batch_404(client):
    c, _, _ = client
    assert c.get("/batches/nope").status_code == 404
    assert c.post(
        "/batches/nope/replacement", json={"intake_order": ["A"]}
    ).status_code == 404


def test_persistence_survives_new_connection(client, monkeypatch):
    c, main, db_path = client
    batch_id = c.post("/batches", json=SAMPLE).json()["batch_id"]
    c.post(
        f"/batches/{batch_id}/replacement",
        json={"intake_order": ["D", "C", "B", "A"], "source": "台账"},
    )

    # 重新打开同一个 SQLite 文件，数据仍在且生效证据仍是换报版本
    import sqlite3
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT version, kind, effective FROM evidence WHERE batch_id = ? "
        "ORDER BY version", (batch_id,)
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        (1, "original", 0),
        (2, "replacement", 1),
    ]
    conn.close()
