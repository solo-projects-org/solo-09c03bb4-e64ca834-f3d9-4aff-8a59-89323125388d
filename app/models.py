"""请求模型与语义校验。"""
from __future__ import annotations

from typing import Union

from pydantic import BaseModel, Field

from .ranking import QuerySpec, RankingError

DocId = Union[str, int]

MAX_QUERIES = 50
MAX_DOCS = 14


class CandidateIn(BaseModel):
    doc_id: DocId
    score: int


class QueryIn(BaseModel):
    query_id: str | None = None
    candidates: list[CandidateIn] = Field(min_length=1)


class BatchIn(BaseModel):
    screen_size: int = Field(ge=1)
    branch_doc_ids: list[DocId] = Field(min_length=1)
    queries: list[QueryIn] = Field(min_length=1, max_length=MAX_QUERIES)


class ReplacementIn(BaseModel):
    intake_order: list[DocId] = Field(min_length=1)
    source: str | None = None
    note: str | None = None


def normalize_batch(payload: BatchIn) -> tuple[list[QuerySpec], frozenset[str], int, list[str]]:
    """校验并归一化整批输入，返回 (查询, 分馆档号集合, 首屏条数, 全部档号)。"""
    queries: list[QuerySpec] = []
    seen_query_ids: set[str] = set()
    all_docs: set[str] = set()

    for index, q in enumerate(payload.queries, start=1):
        qid = q.query_id if q.query_id is not None else f"q{index}"
        if qid in seen_query_ids:
            raise RankingError(f"查询编号重复: {qid}")
        seen_query_ids.add(qid)

        candidates: list[tuple[str, int]] = []
        local_docs: set[str] = set()
        for cand in q.candidates:
            doc = str(cand.doc_id)
            if doc in local_docs:
                raise RankingError(f"查询 {qid} 中档号重复: {doc}")
            local_docs.add(doc)
            all_docs.add(doc)
            candidates.append((doc, cand.score))
        queries.append(QuerySpec(query_id=qid, candidates=tuple(candidates)))

    if len(queries) > MAX_QUERIES:
        raise RankingError(f"单批查询数 {len(queries)} 超过上限 {MAX_QUERIES}")
    if len(all_docs) > MAX_DOCS:
        raise RankingError(f"涉及档号共 {len(all_docs)} 个，超过上限 {MAX_DOCS} 个")

    branch: set[str] = set()
    for raw in payload.branch_doc_ids:
        doc = str(raw)
        if doc in branch:
            raise RankingError(f"分馆档号重复: {doc}")
        if doc not in all_docs:
            raise RankingError(f"分馆档号 {doc} 未出现在任何查询候选中")
        branch.add(doc)

    return queries, frozenset(branch), payload.screen_size, sorted(all_docs)


def validate_order(order_raw: list[DocId], all_docs: list[str]) -> list[str]:
    """校验换报入库顺序：必须是全部涉及档号的一个无重复全排列。"""
    order = [str(x) for x in order_raw]
    if len(order) != len(set(order)):
        raise RankingError("换报入库顺序存在重复档号")
    if set(order) != set(all_docs):
        missing = sorted(set(all_docs) - set(order))
        extra = sorted(set(order) - set(all_docs))
        detail = []
        if missing:
            detail.append(f"缺少档号 {missing}")
        if extra:
            detail.append(f"出现台账外档号 {extra}")
        raise RankingError("换报入库顺序不是本批涉及档号的全排列：" + "；".join(detail))
    return order
