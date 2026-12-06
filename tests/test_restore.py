"""复原 API 与拼装算法自测。

覆盖：
* 唯一拼法成功（边界、重叠一致、候选排列/片内查询号忽略、按行号编 q1..qN、
  沿用原建批核算、卷号-批号同事务入库）；
* 同卷同材料幂等重放、别名路径、服务重启后同批号；
* 同卷改材料 409 退回；重叠冲突 409；双日志歧义 409；同日志多拼法成功；
* 相同内容行各算一次查询；上限/未知批号/重复批号校验；
* 写入失败整体回滚且可重试；真实 uvicorn 线程下并发重送只产生一个批号；
* 拼装算法与全组合暴力枚举在随机小例上逐一对照。
"""
from __future__ import annotations

import importlib
import itertools
import os
import random
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.restore import FragmentSpec, RestoreRejection, assemble, canonical_line


# --------------------------------------------------------------------------- #
# 夹具与数据构造
# --------------------------------------------------------------------------- #
@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = os.path.join(tmpdir, "test-restore.db")
    monkeypatch.setenv("ARCHIVE_DB_PATH", db_path)
    import app.main as main

    importlib.reload(main)  # 模块级连接指向临时库
    with TestClient(main.app) as c:
        yield c, main, db_path


def cand(*pairs):
    return [{"doc_id": str(d), "score": int(s)} for d, s in pairs]


def canon(line):
    return tuple(sorted((str(x["doc_id"]), int(x["score"])) for x in line))


def canon_pairs(pairs):
    """canon 用于 API 形态的候选字典；本函数用于 QuerySpec 的 (档号, 分) 元组。"""
    return tuple(sorted((str(d), int(s)) for d, s in pairs))


def create_fragment(c, lines, branch=None, screen_size=2):
    """把一个片段作为既有批次 POST /batches 单独入库，返回片段批号。"""
    if branch is None:
        branch = str(lines[0][0]["doc_id"])
    payload = {
        "screen_size": screen_size,
        "branch_doc_ids": [branch],
        "queries": [{"candidates": line} for line in lines],
    }
    resp = c.post("/batches", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()["batch_id"]


# 8 行真卷（L1..L8），三段备份：
#   F1 = L1..L3 真起行 1（候选 [1,2]，2 为诱导致冲突）
#   F2 = L3..L6 真起行 3（候选 [2,3,4]）
#   F3 = L6..L8 真起行 6（候选 [5,6,7]，7 越界）
L1 = cand(("A", 9), ("C", 5))
L2 = cand(("A", 8), ("B", 7), ("C", 3))
L3 = cand(("B", 6), ("C", 6), ("D", 2))
L4 = cand(("A", 4), ("D", 10))
L5 = cand(("C", 2), ("D", 2), ("E", 1))
L6 = cand(("A", 1), ("B", 1))
L7 = cand(("D", 8), ("E", 8), ("F", 3))
L8 = cand(("B", 5), ("C", 5), ("A", 0))
VOLUME = [L1, L2, L3, L4, L5, L6, L7, L8]

F1_LINES = [L1, L2, L3]
F2_LINES = [L3, L4, L5, L6]
F3_LINES = [L6, L7, L8]


def happy_payload(f1, f2, f3, volume_no="VOL-TEST-001", screen_size=2):
    return {
        "volume_no": volume_no,
        "total_lines": 8,
        "screen_size": screen_size,
        "branch_doc_ids": ["A", "B"],
        "fragments": [
            {"batch_id": f1, "possible_starts": [1, 2]},
            {"batch_id": f2, "possible_starts": [2, 3, 4]},
            {"batch_id": f3, "possible_starts": [5, 6, 7]},
        ],
    }


# --------------------------------------------------------------------------- #
# API 成功路径
# --------------------------------------------------------------------------- #
def test_restore_happy_path_builds_and_persists_batch(client):
    c, main, _ = client
    f1 = create_fragment(c, F1_LINES, branch="A")
    f2 = create_fragment(c, F2_LINES, branch="B")
    f3 = create_fragment(c, F3_LINES, branch="B")

    resp = c.post("/volumes/restore", json=happy_payload(f1, f2, f3))
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["persisted"] is True
    assert body["restored"] is True
    assert body["idempotent_replay"] is False
    assert body["volume_no"] == "VOL-TEST-001"
    batch_id = body["batch_id"]
    assert len(batch_id) == 12
    assert body["query_count"] == 8
    assert body["total_lines"] == 8
    assert body["branch_doc_ids"] == ["A", "B"]

    # 选定拼法与真卷一致
    placements = {
        p["fragment_batch_id"]: p["start_line"]
        for p in body["assembly"]["placements"]
    }
    assert placements == {f1: 1, f2: 3, f3: 6}
    assert [p["end_line"] for p in body["assembly"]["placements"]] == [3, 6, 8]

    # 响应中的逐行日志就是 L1..L8（行号即查询号 q1..q8）
    assert [item["line"] for item in body["assembly"]["line_log"]] == list(range(1, 9))
    assert [item["query_id"] for item in body["assembly"]["line_log"]] == [
        f"q{i}" for i in range(1, 9)
    ]
    assert [canon(item["candidates"]) for item in body["assembly"]["line_log"]] == [
        canon(line) for line in VOLUME
    ]

    # 落库的查询按 position=行号 排列，内容一致
    from app.db import load_queries

    queries = load_queries(main._conn, batch_id)
    assert [q.query_id for q in queries] == [f"q{i}" for i in range(1, 9)]
    assert [canon_pairs(q.candidates) for q in queries] == [
        canon(line) for line in VOLUME
    ]

    # 核算结果与独立复算/DP 一致
    from app.ranking import QuerySpec, solve_bounds

    specs = [
        QuerySpec(f"q{i}", tuple((d["doc_id"], d["score"]) for d in line))
        for i, line in enumerate(VOLUME, start=1)
    ]
    solved = solve_bounds(specs, 2, frozenset({"A", "B"}))
    assert body["min"]["hit_count"] == solved["min"]["hit_count"]
    assert body["max"]["hit_count"] == solved["max"]["hit_count"]
    assert body["min"]["hit_count"] <= body["max"]["hit_count"]
    for bound in ("min", "max"):
        order = body[bound]["intake_order"]
        assert sorted(order) == sorted(body["all_doc_ids"])
        assert len(order) == len(set(order))

    # 卷号与批次在同一行链接中
    row = main._conn.execute(
        "SELECT volume_no, batch_id, material_hash, total_lines "
        "FROM restored_volumes WHERE volume_no=?",
        ("VOL-TEST-001",),
    ).fetchone()
    assert row is not None and row["batch_id"] == batch_id
    assert row["total_lines"] == 8 and len(row["material_hash"]) == 64

    # 批次详情接口可读，且与普通建批产物同构
    got = c.get(f"/batches/{batch_id}")
    assert got.status_code == 200
    gj = got.json()
    assert gj["effective_evidence"]["version"] == 1
    assert {x["bound"] for x in gj["computations"]} == {"min", "max"}
    assert all(len(x["per_query_top_screen"]) == 8 for x in gj["computations"])


def test_restore_idempotent_same_material_and_alias(client):
    c, main, _ = client
    f1 = create_fragment(c, F1_LINES, branch="A")
    f2 = create_fragment(c, F2_LINES, branch="B")
    f3 = create_fragment(c, F3_LINES, branch="B")
    payload = happy_payload(f1, f2, f3)

    first = c.post("/volumes/restore", json=payload)
    assert first.status_code == 201
    batch_id = first.json()["batch_id"]

    # 同材料重送：200 + 同一批号 + replay 标记
    second = c.post("/volumes/restore", json=payload)
    assert second.status_code == 200, second.text
    b2 = second.json()
    assert b2["idempotent_replay"] is True
    assert b2["batch_id"] == batch_id

    # 别名路径行为一致
    alias = c.post("/restore", json=payload)
    assert alias.status_code == 200
    assert alias.json()["batch_id"] == batch_id

    # 排序/次序无关的材料写法（片段顺序、起行顺序、分馆顺序）仍判同材料
    reordered = {
        **payload,
        "branch_doc_ids": ["B", "A"],
        "fragments": [
            {"batch_id": f3, "possible_starts": [7, 6, 5]},
            {"batch_id": f1, "possible_starts": [2, 1]},
            {"batch_id": f2, "possible_starts": [4, 3, 2]},
        ],
    }
    third = c.post("/volumes/restore", json=reordered)
    assert third.status_code == 200, third.text
    assert third.json()["batch_id"] == batch_id

    # 库里只有一个卷链接、一个核算批次
    assert main._conn.execute("SELECT COUNT(*) FROM restored_volumes").fetchone()[0] == 1
    assert main._conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 4
    # （3 个片段批次 + 1 个复原批次）

    # GET /volumes/{no}
    vol = c.get("/volumes/VOL-TEST-001")
    assert vol.status_code == 200
    assert vol.json()["batch_id"] == batch_id
    assert vol.json()["batch_url"] == f"/batches/{batch_id}"
    assert c.get("/volumes/does-not-exist").status_code == 404


def test_restore_same_volume_changed_material_rejected(client):
    c, main, _ = client
    f1 = create_fragment(c, F1_LINES, branch="A")
    f2 = create_fragment(c, F2_LINES, branch="B")
    f3 = create_fragment(c, F3_LINES, branch="B")
    payload = happy_payload(f1, f2, f3)
    batch_id = c.post("/volumes/restore", json=payload).json()["batch_id"]

    changed = {**payload, "screen_size": 3}
    resp = c.post("/volumes/restore", json=changed)
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "volume_material_conflict"
    assert body["accepted"] is False
    assert body["existing_batch_id"] == batch_id
    assert body["submitted_material_hash"] != body["existing_material_hash"]

    # 原批次与卷链接不变，没有新增批次
    assert main._conn.execute("SELECT COUNT(*) FROM restored_volumes").fetchone()[0] == 1
    assert main._conn.execute(
        "SELECT batch_id FROM restored_volumes WHERE volume_no='VOL-TEST-001'"
    ).fetchone()["batch_id"] == batch_id

    # 改别的材料维度（候选起行集合）同样退回
    changed_starts = {
        **payload,
        "fragments": [
            {"batch_id": f1, "possible_starts": [1, 2, 3]},
            payload["fragments"][1],
            payload["fragments"][2],
        ],
    }
    resp2 = c.post("/volumes/restore", json=changed_starts)
    assert resp2.status_code == 409
    assert resp2.json()["code"] == "volume_material_conflict"


def test_restore_after_service_restart_returns_same_batch(monkeypatch):
    """重新加载应用、重开同一 SQLite 文件，等同服务重启。"""
    tmpdir = tempfile.mkdtemp()
    db_path = os.path.join(tmpdir, "restart.db")
    monkeypatch.setenv("ARCHIVE_DB_PATH", db_path)
    import app.main as main

    importlib.reload(main)
    f1_id = f2_id = None
    payload = None
    with TestClient(main.app) as c1:
        f1 = create_fragment(c1, F1_LINES, branch="A")
        f2 = create_fragment(c1, F2_LINES, branch="B")
        f3 = create_fragment(c1, F3_LINES, branch="B")
        payload = happy_payload(f1, f2, f3, volume_no="VOL-RESTART")
        r1 = c1.post("/volumes/restore", json=payload)
        assert r1.status_code == 201, r1.text
        batch_id = r1.json()["batch_id"]

    # “重启”：重新导入模块并启动新的应用生命周期，数据库文件不变
    importlib.reload(main)
    with TestClient(main.app) as c2:
        r2 = c2.post("/volumes/restore", json=payload)
        assert r2.status_code == 200, r2.text
        body = r2.json()
        assert body["idempotent_replay"] is True
        assert body["batch_id"] == batch_id
        got = c2.get(f"/batches/{batch_id}")
        assert got.status_code == 200
        assert len(got.json()["computations"]) == 2


# --------------------------------------------------------------------------- #
# 退回路径
# --------------------------------------------------------------------------- #
def test_overlap_conflict_rejected_with_diagnostics_and_retry(client):
    c, main, _ = client
    cf1 = create_fragment(
        c,
        [
            [{"doc_id": "X", "score": 1}],
            [{"doc_id": "Y", "score": 2}],
        ],
        branch="X",
    )
    cf2 = create_fragment(
        c,
        [[{"doc_id": "Y", "score": 9}], [{"doc_id": "Z", "score": 3}]],
        branch="Y",
    )
    payload = {
        "volume_no": "VOL-CONFLICT",
        "total_lines": 3,
        "screen_size": 1,
        "branch_doc_ids": ["Y"],
        "fragments": [
            {"batch_id": cf1, "possible_starts": [1]},
            {"batch_id": cf2, "possible_starts": [2]},
        ],
    }
    resp = c.post("/volumes/restore", json=payload)
    assert resp.status_code == 409
    body = resp.json()
    assert body["accepted"] is False
    assert body["code"] == "no_complete_assembly"
    assert "冲突" in body["reason"]
    conflicts = body["diagnostics"]["overlap_conflicts"]
    assert conflicts[0]["volume_line"] == 2
    assert conflicts[0]["fragment_a"] == cf1
    assert conflicts[0]["fragment_b"] == cf2
    assert conflicts[0]["line_a"] == [{"doc_id": "Y", "score": 2}]
    assert conflicts[0]["line_b"] == [{"doc_id": "Y", "score": 9}]

    # 退回不落任何卷/批次（片段批次本身 2 个仍在）
    assert main._conn.execute("SELECT COUNT(*) FROM restored_volumes").fetchone()[0] == 0
    assert main._conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 2

    # 材料更正（分数一致）后重试成功
    cf2_fixed = create_fragment(
        c,
        [[{"doc_id": "Y", "score": 2}], [{"doc_id": "Z", "score": 3}]],
        branch="Y",
    )
    payload_fixed = {
        **payload,
        "fragments": [
            {"batch_id": cf1, "possible_starts": [1]},
            {"batch_id": cf2_fixed, "possible_starts": [2]},
        ],
    }
    ok = c.post("/volumes/restore", json=payload_fixed)
    assert ok.status_code == 201, ok.text
    assert ok.json()["assembly"]["line_log"][1]["candidates"] == [
        {"doc_id": "Y", "score": 2}
    ]


def test_ambiguous_two_logs_rejected_with_both_candidates(client):
    c, _, _ = client
    # N=3：AM1=[A1,B2]，AM2=[B2,A1]，起行均可 1/2
    am1 = create_fragment(c, [[{"doc_id": "A", "score": 1}],
                              [{"doc_id": "B", "score": 2}]], branch="A")
    am2 = create_fragment(c, [[{"doc_id": "B", "score": 2}],
                              [{"doc_id": "A", "score": 1}]], branch="B")
    payload = {
        "volume_no": "VOL-AMBIG",
        "total_lines": 3,
        "screen_size": 1,
        "branch_doc_ids": ["A", "B"],
        "fragments": [
            {"batch_id": am1, "possible_starts": [1, 2]},
            {"batch_id": am2, "possible_starts": [1, 2]},
        ],
    }
    resp = c.post("/volumes/restore", json=payload)
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "ambiguous_log"
    diff_lines = [d["line"] for d in body["diagnostics"]["differing_lines"]]
    assert diff_lines == [1, 2, 3]
    assemblies = body["diagnostics"]["candidate_assemblies"]
    assert len(assemblies) == 2
    logs = [
        tuple(tuple((x["doc_id"], x["score"]) for x in line) for line in a["log"])
        for a in assemblies
    ]
    assert (
        (
            logs[0]
            == (
                (("A", 1),),
                (("B", 2),),
                (("A", 1),),
            )
            and logs[1]
            == (
                (("B", 2),),
                (("A", 1),),
                (("B", 2),),
            )
        )
        or (
            logs[1]
            == (
                (("A", 1),),
                (("B", 2),),
                (("A", 1),),
            )
            and logs[0]
            == (
                (("B", 2),),
                (("A", 1),),
                (("B", 2),),
            )
        )
    )
    assert c.get("/volumes/VOL-AMBIG").status_code == 404


def test_same_log_from_different_placements_succeeds(client):
    """两种拼法起行不同但拼出的日志逐行相同 -> 唯一日志，应成功。"""
    c, _, _ = client
    k = [[{"doc_id": "A", "score": 5}], [{"doc_id": "A", "score": 5}]]
    k1 = create_fragment(c, k, branch="A")
    k2 = create_fragment(c, k, branch="A")
    payload = {
        "volume_no": "VOL-SAME-LOG",
        "total_lines": 3,
        "screen_size": 1,
        "branch_doc_ids": ["A"],
        "fragments": [
            {"batch_id": k1, "possible_starts": [1, 2]},
            {"batch_id": k2, "possible_starts": [1, 2]},
        ],
    }
    resp = c.post("/volumes/restore", json=payload)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["query_count"] == 3
    assert [item["candidates"] for item in body["assembly"]["line_log"]] == [
        [{"doc_id": "A", "score": 5}]
    ] * 3
    # screen_size=1 且每行首屏都是 A：三次查询全部命中（按查询计，不去重行）
    assert body["min"]["hit_count"] == 3
    assert body["max"]["hit_count"] == 3


def test_identical_content_lines_each_count_as_query(client):
    """N=4 由两片不重叠的同内容片段拼成；4 行内容相同仍是 4 条查询。"""
    c, main, _ = client
    line = [[{"doc_id": "A", "score": 5}]]
    f1 = create_fragment(c, [line[0], line[0]], branch="A")
    f2 = create_fragment(c, [line[0], line[0]], branch="A")
    payload = {
        "volume_no": "VOL-DUP-LINES",
        "total_lines": 4,
        "screen_size": 1,
        "branch_doc_ids": ["A"],
        "fragments": [
            {"batch_id": f1, "possible_starts": [1]},
            {"batch_id": f2, "possible_starts": [3]},
        ],
    }
    resp = c.post("/volumes/restore", json=payload)
    assert resp.status_code == 201, resp.text
    batch_id = resp.json()["batch_id"]
    got = c.get(f"/batches/{batch_id}").json()
    assert len(got["computations"][0]["per_query_top_screen"]) == 4
    queries = main._conn.execute(
        "SELECT query_id FROM queries WHERE batch_id=? ORDER BY position",
        (batch_id,),
    ).fetchall()
    assert [r["query_id"] for r in queries] == ["q1", "q2", "q3", "q4"]
    assert resp.json()["max"]["hit_count"] == 4


def test_overlap_comparison_ignores_candidate_order_and_qid(client):
    """重叠行候选排列不同、片内查询号不同，但档号+分数相同 -> 一致。

    几何（N=4）：F1 两行 @1 覆盖 1-2（第 2 行同分档号按 B,C 存储）；
    F2 三行候选起行 [1,2]，真拼法 @2 覆盖 2-4，其第 1 行与 F1 第 2 行
    重叠且按 C,B 反序存储；@1 诱饵会在第 1 行冲突。
    """
    c, _, _ = client
    f1 = create_fragment(
        c,
        [
            [{"doc_id": "A", "score": 9}],
            [{"doc_id": "B", "score": 6}, {"doc_id": "C", "score": 6}],
        ],
        branch="A",
    )
    f2 = create_fragment(
        c,
        [
            [{"doc_id": "C", "score": 6}, {"doc_id": "B", "score": 6}],
            [{"doc_id": "D", "score": 1}],
            [{"doc_id": "E", "score": 2}],
        ],
        branch="D",
    )
    payload = {
        "volume_no": "VOL-PERM",
        "total_lines": 4,
        "screen_size": 2,
        "branch_doc_ids": ["A", "B", "C", "D", "E"],
        "fragments": [
            {"batch_id": f1, "possible_starts": [1]},
            {"batch_id": f2, "possible_starts": [1, 2]},
        ],
    }
    resp = c.post("/volumes/restore", json=payload)
    assert resp.status_code == 201, resp.text
    line2 = resp.json()["assembly"]["line_log"][1]["candidates"]
    # 规范化后按档号排序，与候选排列无关
    assert line2 == [
        {"doc_id": "B", "score": 6},
        {"doc_id": "C", "score": 6},
    ]
    placements = {
        p["fragment_batch_id"]: p["start_line"]
        for p in resp.json()["assembly"]["placements"]
    }
    assert placements == {f1: 1, f2: 2}


def test_validation_limits_and_unknown_batch(client):
    c, _, _ = client
    f1 = create_fragment(c, F1_LINES, branch="A")

    def post(payload):
        return c.post("/volumes/restore", json=payload)

    base_frag = {"batch_id": f1, "possible_starts": [1]}
    # 整卷行数超过 50
    r = post({
        "volume_no": "V-BAD-N", "total_lines": 51, "screen_size": 1,
        "branch_doc_ids": ["A"], "fragments": [base_frag],
    })
    assert r.status_code == 422
    # 整卷行数为 0
    r = post({
        "volume_no": "V-BAD-0", "total_lines": 0, "screen_size": 1,
        "branch_doc_ids": ["A"], "fragments": [base_frag],
    })
    assert r.status_code == 422
    # 9 个片段
    r = post({
        "volume_no": "V-BAD-K", "total_lines": 10, "screen_size": 1,
        "branch_doc_ids": ["A"],
        "fragments": [
            {"batch_id": f"f{i}", "possible_starts": [1]} for i in range(9)
        ],
    })
    assert r.status_code == 422
    # 每片 9 个可能起行
    r = post({
        "volume_no": "V-BAD-S", "total_lines": 10, "screen_size": 1,
        "branch_doc_ids": ["A"],
        "fragments": [{"batch_id": f1, "possible_starts": list(range(1, 10))}],
    })
    assert r.status_code == 422
    # 空片段列表
    r = post({
        "volume_no": "V-BAD-E", "total_lines": 10, "screen_size": 1,
        "branch_doc_ids": ["A"], "fragments": [],
    })
    assert r.status_code == 422
    # 起行含 0 / 负数
    r = post({
        "volume_no": "V-BAD-Z", "total_lines": 10, "screen_size": 1,
        "branch_doc_ids": ["A"],
        "fragments": [{"batch_id": f1, "possible_starts": [0, 1]}],
    })
    assert r.status_code == 422
    # 重复片段批号（语义校验）
    r = post({
        "volume_no": "V-BAD-DUP", "total_lines": 8, "screen_size": 2,
        "branch_doc_ids": ["A"],
        "fragments": [
            {"batch_id": f1, "possible_starts": [1]},
            {"batch_id": f1, "possible_starts": [2]},
        ],
    })
    assert r.status_code == 422
    assert "重复" in r.json()["detail"]
    # 未知片段批号 -> 404
    r = post({
        "volume_no": "V-BAD-404", "total_lines": 3, "screen_size": 1,
        "branch_doc_ids": ["A"],
        "fragments": [{"batch_id": "no-such-batch", "possible_starts": [1]}],
    })
    assert r.status_code == 404
    assert "片段批号不存在" in r.json()["detail"]


def test_out_of_range_start_only_option_rejected(client):
    """片段 5 行、卷 4 行，唯一候选起行 4 越界（合法范围 1..0 不可能）-> 409。"""
    c, _, _ = client
    big = create_fragment(
        c, [[{"doc_id": "A", "score": 1}] for _ in range(5)], branch="A"
    )
    r = c.post("/volumes/restore", json={
        "volume_no": "V-RANGE", "total_lines": 4, "screen_size": 1,
        "branch_doc_ids": ["A"],
        "fragments": [{"batch_id": big, "possible_starts": [4]}],
    })
    assert r.status_code == 409
    assert r.json()["code"] == "no_feasible_start"
    assert "合法起行范围" in r.json()["reason"]


def test_branch_doc_absent_in_assembled_volume_422(client):
    """复原拼法成立但分馆档号不在整卷候选中 -> 沿用建批规则 422 且不入库。"""
    c, main, _ = client
    f1 = create_fragment(c, [[{"doc_id": "A", "score": 1}]], branch="A")
    r = c.post("/volumes/restore", json={
        "volume_no": "V-NOBRANCH", "total_lines": 1, "screen_size": 1,
        "branch_doc_ids": ["ZZZ"],
        "fragments": [{"batch_id": f1, "possible_starts": [1]}],
    })
    assert r.status_code == 422
    assert "ZZZ" in r.json()["detail"]
    assert main._conn.execute("SELECT COUNT(*) FROM restored_volumes").fetchone()[0] == 0


def test_write_failure_rolls_back_and_retry_succeeds(client, monkeypatch):
    """写入途中失败：事务整体回滚，无卷链接残留；修复后重试成功。"""
    c, main, _ = client
    import app.db as db_module

    f1 = create_fragment(c, F1_LINES, branch="A")
    f2 = create_fragment(c, F2_LINES, branch="B")
    f3 = create_fragment(c, F3_LINES, branch="B")
    payload = happy_payload(f1, f2, f3, volume_no="VOL-RETRY")

    real_insert_contents = db_module._insert_batch_contents

    def flaky_contents(conn, *args, **kwargs):
        real_insert_contents(conn, *args, **kwargs)
        raise sqlite3.OperationalError("simulated write failure")

    monkeypatch.setattr(db_module, "_insert_batch_contents", flaky_contents)
    with pytest.raises(sqlite3.OperationalError):
        c.post("/volumes/restore", json=payload)

    # 回滚干净：没有卷链接，也没有半截批次（片段 3 个 + 0）
    assert main._conn.execute("SELECT COUNT(*) FROM restored_volumes").fetchone()[0] == 0
    assert main._conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 3

    monkeypatch.undo()
    resp = c.post("/volumes/restore", json=payload)
    assert resp.status_code == 201, resp.text
    assert resp.json()["volume_no"] == "VOL-RETRY"
    assert main._conn.execute("SELECT COUNT(*) FROM restored_volumes").fetchone()[0] == 1


# --------------------------------------------------------------------------- #
# 真实 uvicorn + 线程并发
# --------------------------------------------------------------------------- #
def _free_port() -> int:
    s = __import__("socket").socket(__import__("socket").AF_INET,
                                   __import__("socket").SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_concurrent_identical_resubmission_one_batch(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = os.path.join(tmpdir, "concurrency.db")
    monkeypatch.setenv("ARCHIVE_DB_PATH", db_path)
    import app.main as main

    importlib.reload(main)
    port = _free_port()
    config = uvicorn.Config(main.app, host="127.0.0.1", port=port,
                           log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 25
        while time.time() < deadline:
            try:
                if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("uvicorn 未在测试时间内启动")

        with httpx.Client(base_url=base, timeout=30) as http:
            f1 = http.post("/batches", json={
                "screen_size": 2, "branch_doc_ids": ["A"],
                "queries": [{"candidates": line} for line in F1_LINES],
            }).json()["batch_id"]
            f2 = http.post("/batches", json={
                "screen_size": 2, "branch_doc_ids": ["B"],
                "queries": [{"candidates": line} for line in F2_LINES],
            }).json()["batch_id"]
            payload = happy_payload(f1, f2,
                                    http.post("/batches", json={
                                        "screen_size": 2, "branch_doc_ids": ["B"],
                                        "queries": [{"candidates": line}
                                                    for line in F3_LINES],
                                    }).json()["batch_id"],
                                    volume_no="VOL-CONC-PYTEST")
            # 12 个完全相同的并发重送
            with ThreadPoolExecutor(max_workers=12) as pool:
                futs = [pool.submit(http.post, "/volumes/restore", json=payload)
                        for _ in range(12)]
                responses = [f.result() for f in futs]

            statuses = [r.status_code for r in responses]
            batch_ids = {r.json().get("batch_id") for r in responses}
            created = sum(1 for r in responses if r.status_code == 201)
            replays = sum(
                1 for r in responses if r.json().get("idempotent_replay") is True
            )
            assert set(statuses) <= {200, 201}, statuses
            assert len(batch_ids) == 1
            assert created == 1
            assert replays == 11

        conn = sqlite3.connect(db_path)
        nvol = conn.execute(
            "SELECT COUNT(*) FROM restored_volumes WHERE volume_no=?",
            ("VOL-CONC-PYTEST",),
        ).fetchone()[0]
        nb = conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
        conn.close()
        assert nvol == 1
        assert nb == 4  # 3 个片段 + 1 个复原批次
    finally:
        server.should_exit = True
        thread.join(timeout=10)


# --------------------------------------------------------------------------- #
# 算法 vs 全组合暴力枚举（随机对照）
# --------------------------------------------------------------------------- #
def _brute_force_logs(specs: list[FragmentSpec], n: int) -> set:
    option_lists = []
    for f in specs:
        max_start = n - f.length + 1
        option_lists.append(
            sorted({s for s in f.possible_starts if 1 <= s <= max_start})
        )
    logs: set[tuple] = set()
    for combo in itertools.product(*option_lists):
        rows: list = [None] * n
        ok = True
        for f, s in zip(specs, combo):
            for j, key in enumerate(f.lines):
                r = s + j - 1
                if rows[r] is None:
                    rows[r] = key
                elif rows[r] != key:
                    ok = False
                    break
            if not ok:
                break
        if ok and all(r is not None for r in rows):
            logs.add(tuple(rows))
    return logs


def _random_specs(rng: random.Random, case: int):
    n = rng.randint(1, 8)
    k = rng.randint(1, 4)
    docs = [f"D{i}" for i in range(rng.randint(1, 5))]
    specs = []
    for fi in range(k):
        length = rng.randint(1, n)
        if rng.random() < 0.5:
            lines = [
                canonical_line([
                    (rng.choice(docs), rng.randint(0, 5))
                    for _ in range(rng.randint(1, 4))
                ])
                for _ in range(length)
            ]
        else:
            pool = [
                canonical_line([
                    (rng.choice(docs), rng.randint(0, 5))
                    for _ in range(rng.randint(1, 4))
                ])
                for _ in range(n)
            ]
            start_true = rng.randint(0, n - length)
            lines = pool[start_true:start_true + length]
        max_start = n - length + 1
        nopts = rng.randint(1, min(4, max_start))
        starts = (
            sorted(rng.sample(range(1, max_start + 1), nopts))
            if max_start >= nopts
            else list(range(1, max_start + 1))
        )
        if rng.random() < 0.3:
            starts = starts + [max_start + rng.randint(1, 3)]
        specs.append(FragmentSpec(f"F{fi}", lines, starts))
    return specs, n


@pytest.mark.parametrize("seed", range(60))
def test_assemble_matches_bruteforce(seed):
    rng = random.Random(seed * 104729 + 7)
    specs, n = _random_specs(rng, seed)
    brute_logs = _brute_force_logs(specs, n)
    try:
        result = assemble(specs, n)
    except RestoreRejection as exc:
        if exc.code == "ambiguous_log":
            assert len(brute_logs) >= 2
        else:
            assert brute_logs == set(), (
                f"seed={seed} solver rejected {exc.code} but brute found "
                f"{len(brute_logs)} complete logs"
            )
        return
    assert result.status == "unique"
    assert len(brute_logs) == 1, f"seed={seed}: brute logs={len(brute_logs)}"
    assert result.unique_variant.log == next(iter(brute_logs))
    # 给出的代表拼法确实合法
    placements = result.unique_variant.placements
    assert set(placements) == {f.batch_id for f in specs}
    for f in specs:
        s = placements[f.batch_id]
        assert 1 <= s <= n - f.length + 1
