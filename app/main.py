"""FastAPI 应用：首屏命中次数核算与换报。"""
from __future__ import annotations

import json
import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from . import db
from .models import BatchIn, ReplacementIn, normalize_batch, validate_order
from .ranking import RankingError, count_hits, simulate, solve_bounds

DB_PATH = os.environ.get("ARCHIVE_DB_PATH", "/data/archive.db")

_write_lock = threading.Lock()
_conn: db.sqlite3.Connection | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _conn
    _conn = db.connect(DB_PATH)
    db.init_db(_conn)
    yield
    if _conn is not None:
        _conn.close()


app = FastAPI(
    title="档案首屏命中核算服务",
    version="1.0.0",
    description=(
        "基于仅含候选档号与整数分的旧检索证据，核算某分馆档案在首屏"
        "出现查询次数的最小/最大界，并支持按台账整批换报入库顺序。"
    ),
    lifespan=lifespan,
)


def _bound_payload(bound: str, result: dict, per_query: dict, branch_docs) -> dict:
    return {
        "bound": bound,
        "hit_count": result["hit_count"],
        "intake_order": result["intake_order"],
        "per_query_top_screen": [
            {
                "query_id": qid,
                "top_screen": docs,
                "branch_hit": bool(frozenset(branch_docs) & frozenset(docs)),
            }
            for qid, docs in per_query.items()
        ],
    }


def _compute_payload(payload: BatchIn) -> dict:
    try:
        queries, branch_docs, screen_size, all_docs = normalize_batch(payload)
    except RankingError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    solved = solve_bounds(queries, screen_size, branch_docs)
    per_min = simulate(
        queries, solved["min"]["intake_order"], screen_size, branch_docs
    )
    per_max = simulate(
        queries, solved["max"]["intake_order"], screen_size, branch_docs
    )
    return {
        "screen_size": screen_size,
        "branch_doc_ids": sorted(branch_docs),
        "all_doc_ids": all_docs,
        "query_count": len(queries),
        "min": _bound_payload("min", solved["min"], per_min, branch_docs),
        "max": _bound_payload("max", solved["max"], per_max, branch_docs),
    }


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/batches/dry-run")
def dry_run(payload: BatchIn) -> dict:
    """试算：执行完整核算但不落库。"""
    return {"persisted": False, **_compute_payload(payload)}


@app.post("/batches", status_code=201)
def create_batch(payload: BatchIn) -> dict:
    """接收查询清单、首屏条数与分馆档号，核算后整批存入 SQLite。"""
    try:
        queries, branch_docs, screen_size, all_docs = normalize_batch(payload)
    except RankingError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    solved = solve_bounds(queries, screen_size, branch_docs)
    per_min = simulate(
        queries, solved["min"]["intake_order"], screen_size, branch_docs
    )
    per_max = simulate(
        queries, solved["max"]["intake_order"], screen_size, branch_docs
    )

    with _write_lock:
        batch_id = db.insert_batch(
            _conn,
            screen_size=screen_size,
            branch_docs=branch_docs,
            all_docs=all_docs,
            queries=queries,
            min_result=solved["min"],
            max_result=solved["max"],
            per_query_min=per_min,
            per_query_max=per_max,
        )

    return {
        "persisted": True,
        "batch_id": batch_id,
        "screen_size": screen_size,
        "branch_doc_ids": sorted(branch_docs),
        "all_doc_ids": all_docs,
        "query_count": len(queries),
        "effective_evidence": {"version": 1, "kind": "original", "intake_order": None},
        "min": _bound_payload("min", solved["min"], per_min, branch_docs),
        "max": _bound_payload("max", solved["max"], per_max, branch_docs),
    }


@app.get("/batches/{batch_id}")
def get_batch(batch_id: str) -> dict:
    """读取批次、当前生效证据及其核算结果。"""
    row = db.get_batch_row(_conn, batch_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"批次不存在: {batch_id}")

    branch_docs = frozenset(json.loads(row["branch_doc_ids"]))
    all_docs = json.loads(row["all_docs"])
    evidence = db.get_effective_evidence(_conn, batch_id)
    computations = [
        {
            "bound": c["bound"],
            "hit_count": c["hit_count"],
            "intake_order": json.loads(c["intake_order"]),
            "per_query_top_screen": [
                {
                    "query_id": qid,
                    "top_screen": docs,
                    "branch_hit": bool(branch_docs & frozenset(docs)),
                }
                for qid, docs in json.loads(c["per_query"]).items()
            ],
        }
        for c in db.list_computations(_conn, batch_id, evidence["version"])
    ]
    return {
        "batch_id": batch_id,
        "screen_size": row["screen_size"],
        "branch_doc_ids": sorted(branch_docs),
        "all_doc_ids": all_docs,
        "created_at": row["created_at"],
        "effective_evidence": {
            "version": evidence["version"],
            "kind": evidence["kind"],
            "intake_order": (
                json.loads(evidence["intake_order"])
                if evidence["intake_order"] is not None
                else None
            ),
            "source": evidence["source"],
            "note": evidence["note"],
        },
        "computations": computations,
        "evidence_history": [
            {
                "version": e["version"],
                "kind": e["kind"],
                "effective": bool(e["effective"]),
                "intake_order": (
                    json.loads(e["intake_order"])
                    if e["intake_order"] is not None
                    else None
                ),
                "source": e["source"],
                "note": e["note"],
            }
            for e in db.list_evidence(_conn, batch_id)
        ],
        "replacement_attempts": [
            {
                "id": a["id"],
                "accepted": bool(a["accepted"]),
                "reason": a["reason"],
                "submitted_order": (
                    json.loads(a["submitted_order"])
                    if a["submitted_order"] is not None
                    else None
                ),
                "source": a["source"],
                "note": a["note"],
                "created_at": a["created_at"],
            }
            for a in db.list_attempts(_conn, batch_id)
        ],
    }


@app.post("/batches/{batch_id}/replacement")
def replace_evidence(batch_id: str, payload: ReplacementIn) -> JSONResponse:
    """整批换报台账查到的档号先后。

    顺序必须是本批全部涉及档号的无重复全排列；冲突（缺号、多号、重号）
    则退回：登记尝试、保留原生效证据，按原证据出数，HTTP 409 返回。
    """
    row = db.get_batch_row(_conn, batch_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"批次不存在: {batch_id}")

    all_docs = json.loads(row["all_docs"])
    branch_docs = frozenset(json.loads(row["branch_doc_ids"]))
    screen_size = row["screen_size"]

    try:
        order = validate_order(payload.intake_order, all_docs)
    except RankingError as exc:
        with _write_lock:
            db.record_attempt(
                _conn, batch_id, False, str(exc),
                [str(x) for x in payload.intake_order],
                payload.source, payload.note,
            )
        return JSONResponse(
            status_code=409,
            content={
                "accepted": False,
                "batch_id": batch_id,
                "reason": str(exc),
                "rollback": "已退回，生效证据保持不变，以下仍按原证据出数",
                "effective_result": _effective_result(batch_id, branch_docs),
            },
        )

    queries = db.load_queries(_conn, batch_id)
    exact = count_hits(queries, order, screen_size, branch_docs)
    per_query = simulate(queries, order, screen_size, branch_docs)
    reason = "换报顺序通过校验，已切换为新生效证据"

    with _write_lock:
        new_version = db.apply_replacement(
            _conn, batch_id, order, exact, per_query,
            payload.source, payload.note, reason,
        )

    return JSONResponse(
        status_code=200,
        content={
            "accepted": True,
            "batch_id": batch_id,
            "effective_evidence": {
                "version": new_version,
                "kind": "replacement",
                "intake_order": order,
                "source": payload.source,
                "note": payload.note,
            },
            "exact": _bound_payload("exact",
                                    {"hit_count": exact, "intake_order": order},
                                    per_query, branch_docs),
        },
    )


def _effective_result(batch_id: str, branch_docs: frozenset[str]) -> dict:
    evidence = db.get_effective_evidence(_conn, batch_id)
    return {
        "version": evidence["version"],
        "kind": evidence["kind"],
        "computations": [
            {
                "bound": c["bound"],
                "hit_count": c["hit_count"],
                "intake_order": json.loads(c["intake_order"]),
            }
            for c in db.list_computations(_conn, batch_id, evidence["version"])
        ],
    }
