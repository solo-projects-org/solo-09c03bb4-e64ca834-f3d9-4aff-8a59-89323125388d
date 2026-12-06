"""请求模型与语义校验。"""
from __future__ import annotations

from typing import Annotated, Union

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from .ranking import QuerySpec, RankingError
from .restore import MAX_FRAGMENTS, MAX_START_CHOICES, MAX_VOLUME_LINES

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


# --------------------------------------------------------------------------- #
# 旧卷片段复原
# --------------------------------------------------------------------------- #
class RestoreFragmentIn(BaseModel):
    """一个片段：已单独入库的片段批号 + 台账上的至多 8 个可能起行。"""

    model_config = ConfigDict(populate_by_name=True)

    batch_id: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "batch_id", "fragment_batch_id", "fragment_id"
        ),
    )
    possible_starts: list[Annotated[int, Field(ge=1)]] = Field(
        min_length=1,
        max_length=MAX_START_CHOICES,
        validation_alias=AliasChoices(
            "possible_starts",
            "start_lines",
            "possible_start_lines",
            "candidate_starts",
        ),
    )

    @field_validator("batch_id")
    @classmethod
    def _strip_batch_id(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("片段批号不能为空")
        return v


class RestoreIn(BaseModel):
    """复原请求：卷号、整卷行数（<=50）、首屏条数、分馆档号、<=8 个片段。"""

    model_config = ConfigDict(populate_by_name=True)

    volume_no: DocId = Field(
        validation_alias=AliasChoices("volume_no", "volume_id", "volume")
    )
    total_lines: int = Field(
        ge=1,
        le=MAX_VOLUME_LINES,
        validation_alias=AliasChoices(
            "total_lines", "line_count", "total_line_count", "volume_lines"
        ),
    )
    screen_size: int = Field(ge=1)
    branch_doc_ids: list[DocId] = Field(min_length=1)
    fragments: list[RestoreFragmentIn] = Field(
        min_length=1, max_length=MAX_FRAGMENTS
    )

    @field_validator("volume_no")
    @classmethod
    def _volume_no_nonblank(cls, v):
        text = str(v).strip()
        if not text:
            raise ValueError("卷号不能为空")
        return text

    @field_validator("branch_doc_ids")
    @classmethod
    def _branch_nonblank(cls, v: list[DocId]) -> list[DocId]:
        for raw in v:
            if not str(raw).strip():
                raise ValueError("分馆档号不能为空")
        return v

    def normalized_material(self) -> dict:
        """返回用于幂等指纹的规范化材料（集合语义，与列表次序无关）。"""
        branch = sorted({str(x).strip() for x in self.branch_doc_ids})
        frags = sorted(
            (f.batch_id, sorted({int(s) for s in f.possible_starts}))
            for f in self.fragments
        )
        return {
            "volume_no": str(self.volume_no).strip(),
            "total_lines": int(self.total_lines),
            "screen_size": int(self.screen_size),
            "branch_doc_ids": branch,
            "fragments": [
                {"batch_id": bid, "possible_starts": starts}
                for bid, starts in frags
            ],
        }


def build_restored_batch_in(payload: RestoreIn, log_keys: list[tuple[tuple[str, int], ...]]) -> BatchIn:
    """把复原确定的整卷日志按行号编成查询（q1..qN），构造原建批入参。

    内容相同的行各自成为一条查询（行号不同即查询号不同），不做去重。
    """
    queries = [
        QueryIn(
            query_id=f"q{line_no}",
            candidates=[
                CandidateIn(doc_id=doc, score=score) for doc, score in line
            ],
        )
        for line_no, line in enumerate(log_keys, start=1)
    ]
    return BatchIn(
        screen_size=payload.screen_size,
        branch_doc_ids=list(payload.branch_doc_ids),
        queries=queries,
    )
