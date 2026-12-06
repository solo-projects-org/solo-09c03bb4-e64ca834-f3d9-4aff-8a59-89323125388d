"""SQLite 持久化层。

每次核算只引用一份生效证据（evidence 表中 effective=1 的版本），
换报成功则原子地切换生效版本；换报冲突只登记尝试记录，不动生效证据。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .ranking import QuerySpec

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id        TEXT PRIMARY KEY,
    screen_size     INTEGER NOT NULL,
    branch_doc_ids  TEXT NOT NULL,
    all_docs        TEXT NOT NULL,
    created_at      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS queries (
    batch_id   TEXT NOT NULL REFERENCES batches(batch_id),
    query_id   TEXT NOT NULL,
    position   INTEGER NOT NULL,
    candidates TEXT NOT NULL,
    PRIMARY KEY (batch_id, query_id)
);

CREATE TABLE IF NOT EXISTS evidence (
    batch_id     TEXT NOT NULL REFERENCES batches(batch_id),
    version      INTEGER NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('original', 'replacement')),
    intake_order TEXT,
    source       TEXT,
    note         TEXT,
    effective    INTEGER NOT NULL,
    created_at   REAL NOT NULL,
    PRIMARY KEY (batch_id, version)
);

CREATE TABLE IF NOT EXISTS computations (
    batch_id     TEXT NOT NULL REFERENCES batches(batch_id),
    evidence_v   INTEGER NOT NULL,
    bound        TEXT NOT NULL CHECK (bound IN ('min', 'max', 'exact')),
    hit_count    INTEGER NOT NULL,
    intake_order TEXT NOT NULL,
    per_query    TEXT NOT NULL,
    created_at   REAL NOT NULL,
    PRIMARY KEY (batch_id, evidence_v, bound)
);

CREATE TABLE IF NOT EXISTS replacement_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    TEXT NOT NULL REFERENCES batches(batch_id),
    accepted    INTEGER NOT NULL,
    reason      TEXT,
    submitted_order TEXT,
    source      TEXT,
    note        TEXT,
    created_at  REAL NOT NULL
);

-- 复原卷：卷号与复原产生的核算批次 1:1 一同入库。
-- material_hash 为复原材料（卷号/行数/首屏/分馆档号/片段批号与可能起行）
-- 的规范化指纹，用于并发重送幂等与“同卷改报材料”退回。
CREATE TABLE IF NOT EXISTS restored_volumes (
    volume_no      TEXT PRIMARY KEY,
    batch_id       TEXT NOT NULL UNIQUE REFERENCES batches(batch_id),
    material_hash  TEXT NOT NULL,
    material_json  TEXT NOT NULL,
    assembly_json  TEXT,
    total_lines    INTEGER NOT NULL,
    created_at     REAL NOT NULL
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


# --------------------------------------------------------------------------- #
# 写入
# --------------------------------------------------------------------------- #
def insert_batch(
    conn: sqlite3.Connection,
    screen_size: int,
    branch_docs: frozenset[str],
    all_docs: list[str],
    queries: list[QuerySpec],
    min_result: dict,
    max_result: dict,
    per_query_min: dict[str, list[str]],
    per_query_max: dict[str, list[str]],
) -> str:
    """整批原始证据落库，并写入最小/最大两份核算（单个事务）。"""
    batch_id = uuid.uuid4().hex[:12]
    now = time.time()
    with conn:  # 事务：任何一步失败整体回滚
        _insert_batch_contents(
            conn, batch_id, now, screen_size, branch_docs, all_docs,
            queries, min_result, max_result, per_query_min, per_query_max,
        )
    return batch_id


def _insert_batch_contents(
    conn: sqlite3.Connection,
    batch_id: str,
    now: float,
    screen_size: int,
    branch_docs: frozenset[str],
    all_docs: list[str],
    queries: list[QuerySpec],
    min_result: dict,
    max_result: dict,
    per_query_min: dict[str, list[str]],
    per_query_max: dict[str, list[str]],
) -> None:
    """在调用方事务内写入批次、查询、原始证据与 min/max 核算。"""
    conn.execute(
        "INSERT INTO batches VALUES (?, ?, ?, ?, ?)",
        (
            batch_id,
            screen_size,
            json.dumps(sorted(branch_docs), ensure_ascii=False),
            json.dumps(all_docs, ensure_ascii=False),
            now,
        ),
    )
    for pos, q in enumerate(queries):
        conn.execute(
            "INSERT INTO queries (batch_id, query_id, position, candidates) "
            "VALUES (?, ?, ?, ?)",
            (
                batch_id,
                q.query_id,
                pos,
                json.dumps([list(c) for c in q.candidates], ensure_ascii=False),
            ),
        )
    # 原始证据：未知全局顺序，intake_order 为 NULL，默认生效
    conn.execute(
        "INSERT INTO evidence (batch_id, version, kind, intake_order, source, "
        "note, effective, created_at) VALUES (?, 1, 'original', NULL, NULL, "
        "'原始检索证据：仅候选档号与整数分，同分顺序未知', 1, ?)",
        (batch_id, now),
    )
    _insert_computation(
        conn, batch_id, 1, "min", min_result, per_query_min, now
    )
    _insert_computation(
        conn, batch_id, 1, "max", max_result, per_query_max, now
    )


def insert_restored_batch(
    conn: sqlite3.Connection,
    *,
    volume_no: str,
    material_hash: str,
    material_json: str,
    assembly_json: str,
    total_lines: int,
    screen_size: int,
    branch_docs: frozenset[str],
    all_docs: list[str],
    queries: list[QuerySpec],
    min_result: dict,
    max_result: dict,
    per_query_min: dict[str, list[str]],
    per_query_max: dict[str, list[str]],
) -> str:
    """复原成功：卷号映射与核算批次在**同一个事务**内写入。

    任一写入失败（含卷号主键冲突）整体回滚，调用方可安全重试；并发重送时
    落败方会收到 ``sqlite3.IntegrityError``，由 API 层改为读回既有卷记录。
    """
    batch_id = uuid.uuid4().hex[:12]
    now = time.time()
    with conn:
        _insert_batch_contents(
            conn, batch_id, now, screen_size, branch_docs, all_docs,
            queries, min_result, max_result, per_query_min, per_query_max,
        )
        conn.execute(
            "INSERT INTO restored_volumes (volume_no, batch_id, material_hash, "
            "material_json, assembly_json, total_lines, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                volume_no,
                batch_id,
                material_hash,
                material_json,
                assembly_json,
                total_lines,
                now,
            ),
        )
    return batch_id


def get_restored_volume(
    conn: sqlite3.Connection, volume_no: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM restored_volumes WHERE volume_no = ?", (volume_no,)
    ).fetchone()


def _insert_computation(conn, batch_id, evidence_v, bound, result, per_query, now):
    conn.execute(
        "INSERT INTO computations (batch_id, evidence_v, bound, hit_count, "
        "intake_order, per_query, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            batch_id,
            evidence_v,
            bound,
            result["hit_count"],
            json.dumps(result["intake_order"], ensure_ascii=False),
            json.dumps(per_query, ensure_ascii=False),
            now,
        ),
    )


def record_attempt(
    conn: sqlite3.Connection,
    batch_id: str,
    accepted: bool,
    reason: str | None,
    order: list[str] | None,
    source: str | None,
    note: str | None,
) -> None:
    conn.execute(
        "INSERT INTO replacement_attempts (batch_id, accepted, reason, "
        "submitted_order, source, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            batch_id,
            1 if accepted else 0,
            reason,
            json.dumps(order, ensure_ascii=False) if order is not None else None,
            source,
            note,
            time.time(),
        ),
    )
    conn.commit()


def apply_replacement(
    conn: sqlite3.Connection,
    batch_id: str,
    order: list[str],
    exact_count: int,
    per_query: dict[str, list[str]],
    source: str | None,
    note: str | None,
    attempt_reason: str,
) -> int:
    """换报成功：登记新版本并原子切换生效证据，返回新版本号。"""
    now = time.time()
    with conn:
        record_attempt(
            conn, batch_id, True, attempt_reason, order, source, note
        )
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM evidence WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        new_version = row["v"] + 1
        conn.execute(
            "UPDATE evidence SET effective = 0 WHERE batch_id = ?", (batch_id,)
        )
        conn.execute(
            "INSERT INTO evidence (batch_id, version, kind, intake_order, source, "
            "note, effective, created_at) VALUES (?, ?, 'replacement', ?, ?, ?, 1, ?)",
            (batch_id, new_version, json.dumps(order, ensure_ascii=False),
             source, note, now),
        )
        _insert_computation(
            conn,
            batch_id,
            new_version,
            "exact",
            {"hit_count": exact_count, "intake_order": order},
            per_query,
            now,
        )
    return new_version


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def get_batch_row(conn: sqlite3.Connection, batch_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
    ).fetchone()


def load_queries(conn: sqlite3.Connection, batch_id: str) -> list[QuerySpec]:
    rows = conn.execute(
        "SELECT query_id, candidates FROM queries WHERE batch_id = ? "
        "ORDER BY position",
        (batch_id,),
    ).fetchall()
    return [
        QuerySpec(
            query_id=row["query_id"],
            candidates=tuple(tuple(x) for x in json.loads(row["candidates"])),
        )
        for row in rows
    ]


def get_effective_evidence(
    conn: sqlite3.Connection, batch_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM evidence WHERE batch_id = ? AND effective = 1",
        (batch_id,),
    ).fetchone()


def list_evidence(conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM evidence WHERE batch_id = ? ORDER BY version",
        (batch_id,),
    ).fetchall()


def list_computations(
    conn: sqlite3.Connection, batch_id: str, evidence_v: int
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM computations WHERE batch_id = ? AND evidence_v = ? "
        "ORDER BY bound",
        (batch_id, evidence_v),
    ).fetchall()


def list_attempts(conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM replacement_attempts WHERE batch_id = ? ORDER BY id",
        (batch_id,),
    ).fetchall()


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}
