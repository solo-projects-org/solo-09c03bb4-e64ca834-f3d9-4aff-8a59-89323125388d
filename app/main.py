"""FastAPI 应用：首屏命中次数核算、换报与旧检索日志卷复原。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from . import db
from .models import (
    BatchIn,
    ReplacementIn,
    RestoreIn,
    build_restored_batch_in,
    normalize_batch,
    validate_order,
)
from .ranking import RankingError, count_hits, simulate, solve_bounds
from .restore import (
    FragmentSpec,
    RestoreRejection,
    assemble,
    canonical_line,
    line_log_payload,
)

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


# --------------------------------------------------------------------------- #
# 旧检索日志卷复原
# --------------------------------------------------------------------------- #
def _material_hash(material: dict) -> str:
    blob = json.dumps(
        material, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _restore_rejection_response(
    exc: RestoreRejection, volume_no: str
) -> JSONResponse:
    """拼法无解/歧义：说明原因与结构化诊断，HTTP 409 退回且不落库。"""
    return JSONResponse(
        status_code=409,
        content={
            "accepted": False,
            "restored": False,
            "volume_no": volume_no,
            "code": exc.code,
            "reason": exc.reason,
            "diagnostics": exc.details,
            "retryable": True,
        },
    )


def _material_conflict_response(
    volume_no: str, material_hash: str, existing: sqlite3.Row
) -> JSONResponse:
    """同卷已入库但材料不同：退回，不覆盖既有核算批次。"""
    return JSONResponse(
        status_code=409,
        content={
            "accepted": False,
            "restored": False,
            "code": "volume_material_conflict",
            "volume_no": volume_no,
            "reason": (
                f"卷 {volume_no} 已按另一套复原材料入库"
                f"（核算批次 {existing['batch_id']}）；已入库的卷改报材料"
                "一律退回，原批次与证据保持不变"
            ),
            "existing_batch_id": existing["batch_id"],
            "existing_material_hash": existing["material_hash"],
            "submitted_material_hash": material_hash,
            "retryable": False,
        },
    )


def _replay_volume_response(row: sqlite3.Row) -> JSONResponse:
    """同卷同材料重送/重启后：原样读回既有批号与核算结果（HTTP 200）。"""
    batch_id = row["batch_id"]
    batch_row = db.get_batch_row(_conn, batch_id)
    branch_docs = frozenset(json.loads(batch_row["branch_doc_ids"]))
    all_docs = json.loads(batch_row["all_docs"])
    evidence = db.get_effective_evidence(_conn, batch_id)

    bounds: dict[str, dict] = {}
    for c in db.list_computations(_conn, batch_id, evidence["version"]):
        result = {
            "hit_count": c["hit_count"],
            "intake_order": json.loads(c["intake_order"]),
        }
        bounds[c["bound"]] = _bound_payload(
            c["bound"], result, json.loads(c["per_query"]), branch_docs
        )

    queries = db.load_queries(_conn, batch_id)
    line_log = [
        {
            "line": i + 1,
            "query_id": q.query_id,
            "candidates": [
                {"doc_id": doc, "score": score} for doc, score in q.candidates
            ],
        }
        for i, q in enumerate(queries)
    ]
    assembly_meta = (
        json.loads(row["assembly_json"]) if row["assembly_json"] else {}
    )
    return JSONResponse(
        status_code=200,
        content={
            "persisted": True,
            "restored": True,
            "idempotent_replay": True,
            "volume_no": row["volume_no"],
            "material_hash": row["material_hash"],
            "batch_id": batch_id,
            "total_lines": row["total_lines"],
            "query_count": len(queries),
            "screen_size": batch_row["screen_size"],
            "branch_doc_ids": sorted(branch_docs),
            "all_doc_ids": all_docs,
            "assembly": {"status": "unique", "line_log": line_log, **assembly_meta},
            "effective_evidence": {
                "version": evidence["version"],
                "kind": evidence["kind"],
                "intake_order": (
                    json.loads(evidence["intake_order"])
                    if evidence["intake_order"] is not None
                    else None
                ),
            },
            "min": bounds.get("min"),
            "max": bounds.get("max"),
            "exact": bounds.get("exact"),
        },
    )


@app.post("/volumes/restore")
@app.post("/restore")
@app.post("/api/volumes/restore")
@app.post("/api/restore")
def restore_volume(payload: RestoreIn) -> JSONResponse:
    """复原一卷旧检索日志。

    入参：卷号、整卷行数(<=50)、首屏条数、分馆档号、至多 8 个片段批号；
    每片随批号提交台账上至多 8 个可能起行。拼法唯一确定后按行号编查询号，
    沿用原建批规则校验/核算，并把卷号与核算批次在同一事务入库。

    成功首次返回 201；同卷同材料重放返回 200 与同一批号；拼法无解/歧义或
    同卷改报材料返回 409 并说明原因。
    """
    material = payload.normalized_material()
    volume_no = material["volume_no"]
    material_hash = _material_hash(material)

    # 快路径：同卷已有复原记录 —— 同材料幂等回放，异材料退回
    existing = db.get_restored_volume(_conn, volume_no)
    if existing is not None:
        if existing["material_hash"] == material_hash:
            return _replay_volume_response(existing)
        return _material_conflict_response(volume_no, material_hash, existing)

    # 读取片段内容：片段即“已单独入库”的批次，行序取 queries.position
    frag_specs: list[FragmentSpec] = []
    frag_lengths: dict[str, int] = {}
    seen_batch_ids: set[str] = set()
    for frag_in in payload.fragments:
        bid = frag_in.batch_id
        if bid in seen_batch_ids:
            raise HTTPException(
                status_code=422, detail=f"复原请求中片段批号重复: {bid}"
            )
        seen_batch_ids.add(bid)
        if db.get_batch_row(_conn, bid) is None:
            raise HTTPException(
                status_code=404,
                detail=f"片段批号不存在（该段尚未单独入库）: {bid}",
            )
        frag_queries = db.load_queries(_conn, bid)
        lines = [canonical_line(q.candidates) for q in frag_queries]
        frag_lengths[bid] = len(lines)
        frag_specs.append(
            FragmentSpec(
                batch_id=bid,
                lines=lines,
                possible_starts=list(frag_in.possible_starts),
            )
        )

    # 约束拼装：选起行、校验边界/重叠一致/全覆盖/日志唯一性
    try:
        assembly = assemble(frag_specs, payload.total_lines)
    except RestoreRejection as exc:
        return _restore_rejection_response(exc, volume_no)

    variant = assembly.unique_variant
    log_keys = list(variant.log)

    # 整卷内容确定：按行号编 q1..qN，沿用原建批规则校验与核算
    batch_in: BatchIn = build_restored_batch_in(payload, log_keys)
    try:
        queries, branch_docs, screen_size, all_docs = normalize_batch(batch_in)
    except RankingError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    solved = solve_bounds(queries, screen_size, branch_docs)
    per_min = simulate(
        queries, solved["min"]["intake_order"], screen_size, branch_docs
    )
    per_max = simulate(
        queries, solved["max"]["intake_order"], screen_size, branch_docs
    )

    placements = [
        {
            "fragment_batch_id": bid,
            "start_line": start,
            "fragment_lines": frag_lengths[bid],
            "end_line": start + frag_lengths[bid] - 1,
        }
        for bid, start in variant.placements.items()
    ]
    placements.sort(key=lambda p: (p["start_line"], p["fragment_batch_id"]))
    assembly_meta = {
        "status": "unique",
        "distinct_log_count": 1,
        "states_visited": assembly.states_visited,
        "placements_tried": assembly.placements_tried,
        "placements": placements,
    }
    assembly_info = {**assembly_meta, "line_log": line_log_payload(variant.log)}

    material_json = json.dumps(material, ensure_ascii=False, sort_keys=True)
    assembly_json = json.dumps(assembly_meta, ensure_ascii=False)

    # 卷号 + 核算批次同一事务写入；锁内双重检查以处理并发重送
    with _write_lock:
        existing = db.get_restored_volume(_conn, volume_no)
        if existing is not None:
            if existing["material_hash"] == material_hash:
                return _replay_volume_response(existing)
            return _material_conflict_response(volume_no, material_hash, existing)
        try:
            batch_id = db.insert_restored_batch(
                _conn,
                volume_no=volume_no,
                material_hash=material_hash,
                material_json=material_json,
                assembly_json=assembly_json,
                total_lines=payload.total_lines,
                screen_size=screen_size,
                branch_docs=branch_docs,
                all_docs=all_docs,
                queries=queries,
                min_result=solved["min"],
                max_result=solved["max"],
                per_query_min=per_min,
                per_query_max=per_max,
            )
        except sqlite3.IntegrityError:
            # 卷号主键竞争落败（并发/多进程）：读回赢家记录判定幂等或冲突
            existing = db.get_restored_volume(_conn, volume_no)
            if existing is None:
                raise
            if existing["material_hash"] == material_hash:
                return _replay_volume_response(existing)
            return _material_conflict_response(volume_no, material_hash, existing)

    return JSONResponse(
        status_code=201,
        content={
            "persisted": True,
            "restored": True,
            "idempotent_replay": False,
            "volume_no": volume_no,
            "material_hash": material_hash,
            "batch_id": batch_id,
            "total_lines": payload.total_lines,
            "query_count": len(queries),
            "screen_size": screen_size,
            "branch_doc_ids": sorted(branch_docs),
            "all_doc_ids": all_docs,
            "assembly": assembly_info,
            "effective_evidence": {
                "version": 1,
                "kind": "original",
                "intake_order": None,
            },
            "min": _bound_payload("min", solved["min"], per_min, branch_docs),
            "max": _bound_payload("max", solved["max"], per_max, branch_docs),
        },
    )


@app.get("/volumes/{volume_no}")
def get_restored_volume(volume_no: str) -> dict:
    """读取复原卷的卷号-批号链接、复原材料指纹与选定拼法。"""
    row = db.get_restored_volume(_conn, volume_no)
    if row is None:
        raise HTTPException(status_code=404, detail=f"复原卷不存在: {volume_no}")
    return {
        "volume_no": row["volume_no"],
        "batch_id": row["batch_id"],
        "material_hash": row["material_hash"],
        "total_lines": row["total_lines"],
        "created_at": row["created_at"],
        "material": json.loads(row["material_json"]),
        "assembly": (
            json.loads(row["assembly_json"]) if row["assembly_json"] else None
        ),
        "batch_url": f"/batches/{row['batch_id']}",
    }
