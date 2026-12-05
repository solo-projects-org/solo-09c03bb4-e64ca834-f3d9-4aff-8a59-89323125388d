"""核心算法自测：状态压缩 DP 的最小/最大界与全排列暴力枚举对照。"""
from __future__ import annotations

import itertools
import random

import pytest

from app.ranking import (
    QuerySpec,
    RankingError,
    count_hits,
    query_top_screen,
    simulate,
    solve_bounds,
)


def brute_force(queries, screen_size, branch_docs):
    docs = sorted(frozenset().union(*(q.docs for q in queries)))
    lo, hi = None, None
    lo_order = hi_order = None
    for order in map(list, itertools.permutations(docs)):
        hits = count_hits(queries, order, screen_size, branch_docs)
        if lo is None or hits < lo:
            lo, lo_order = hits, order[:]
        if hi is None or hits > hi:
            hi, hi_order = hits, order[:]
    return lo, hi, lo_order, hi_order

def make_queries(seed, n_docs, n_queries, score_choices=(-1, 0, 3, 5, 10)):
    rng = random.Random(seed)
    docs = [f"D{i}" for i in range(n_docs)]
    queries = []
    for i in range(n_queries):
        k = rng.randint(1, n_docs)
        chosen = rng.sample(docs, k)
        cands = tuple((d, rng.choice(score_choices)) for d in chosen)
        queries.append(QuerySpec(query_id=f"q{i+1}", candidates=cands))
    return queries


@pytest.mark.parametrize("seed", range(60))
def test_bounds_match_bruteforce(seed):
    rng = random.Random(seed)
    n_docs = rng.randint(2, 8)
    n_queries = rng.randint(1, 12)
    screen_size = rng.randint(1, n_docs)
    queries = make_queries(seed * 7 + 1, n_docs, n_queries)
    used_docs = sorted(frozenset().union(*(q.docs for q in queries)))
    branch = frozenset(rng.sample(used_docs, rng.randint(1, len(used_docs))))

    result = solve_bounds(queries, screen_size, branch)
    lo, hi, lo_order, hi_order = brute_force(queries, screen_size, branch)

    assert result["min"]["hit_count"] == lo
    assert result["max"]["hit_count"] == hi
    # 给出的顺序必须是全排列且可复算出同样的命中数
    assert sorted(result["min"]["intake_order"]) == sorted(
        frozenset().union(*(q.docs for q in queries))
    )
    assert (
        count_hits(queries, result["min"]["intake_order"], screen_size, branch)
        == lo
    )
    assert (
        count_hits(queries, result["max"]["intake_order"], screen_size, branch)
        == hi
    )


def test_single_score_group_screen_size_one():
    # 所有档号同分、首屏 1 条：命中次数等于分馆档号在入库顺序中的最前位
    queries = [
        QuerySpec(query_id=f"q{i}", candidates=tuple(
            (f"D{j}", 5) for j in range(5)
        ))
        for i in range(3)
    ]
    branch = frozenset({"D0", "D4"})
    result = solve_bounds(queries, 1, branch)
    assert result["min"]["hit_count"] == 0
    assert result["max"]["hit_count"] == 3
    assert result["min"]["intake_order"][0] not in branch
    assert result["max"]["intake_order"][0] in branch


def test_screen_larger_than_candidates_all_admitted():
    queries = [
        QuerySpec(query_id="q1", candidates=(("A", 1), ("B", 2))),
        QuerySpec(query_id="q2", candidates=(("A", 9), ("C", 9))),
    ]
    branch = frozenset({"A"})
    result = solve_bounds(queries, 10, branch)
    # 候选不足首屏条数，全部入选，两次查询都必命中，与顺序无关
    assert result["min"]["hit_count"] == 2
    assert result["max"]["hit_count"] == 2
    assert result["constant_hits"] == 2


def test_strict_score_order_overrides_intake_order():
    # 高分档号无论入库顺序如何都在前面
    queries = [
        QuerySpec(query_id="q1", candidates=(("A", 1), ("B", 2), ("C", 2))),
    ]
    branch = frozenset({"B", "C"})
    result = solve_bounds(queries, 1, branch)
    # B/C 同分且与 A 之间跨线：s=1，组内最先者决定唯一首屏名额
    assert result["min"]["hit_count"] == 1  # A 不在分馆，B/C 必占首屏
    assert result["max"]["hit_count"] == 1
    top = query_top_screen(queries[0], result["min"]["intake_order"], 1)
    assert top == ["B"] or top == ["C"]


def test_hit_counts_query_not_occurrences():
    # 同一查询首屏出现两个分馆档号也只计 1 次
    queries = [
        QuerySpec(query_id="q1", candidates=(
            ("A", 9), ("B", 9), ("C", 1), ("D", 1)
        )),
    ]
    branch = frozenset({"A", "B"})
    result = solve_bounds(queries, 2, branch)
    assert result["max"]["hit_count"] == 1
    assert result["min"]["hit_count"] == 1
    assert result["constant_hits"] == 1


def test_max_docs_limit():
    queries = [
        QuerySpec(query_id="q1", candidates=tuple(
            (f"D{i}", 1) for i in range(15)
        ))
    ]
    with pytest.raises(RankingError):
        solve_bounds(queries, 3, frozenset({"D0"}))


def test_simulate_is_deterministic_and_consistent():
    queries = make_queries(3, 6, 5)
    branch = frozenset({"D0", "D1"})
    order = [f"D{i}" for i in range(6)]
    first = simulate(queries, order, 2, branch)
    second = simulate(queries, order, 2, branch)
    assert first == second
    total = count_hits(queries, order, 2, branch)
    assert total == sum(
        1 for docs in first.values() if branch.intersection(docs)
    )


def test_max_scale_14_docs_50_queries():
    rng = random.Random(7)
    docs = [f"D{i:02d}" for i in range(14)]
    queries = []
    for i in range(50):
        k = rng.randint(1, 14)
        chosen = rng.sample(docs, k)
        queries.append(
            QuerySpec(
                f"q{i+1}",
                tuple((d, rng.randint(0, 100)) for d in chosen),
            )
        )
    branch = frozenset(docs[:4])
    result = solve_bounds(queries, 5, branch)
    assert result["doc_count"] == 14
    for bound in ("min", "max"):
        order = result[bound]["intake_order"]
        assert sorted(order) == sorted(docs)
        assert (
            count_hits(queries, order, 5, branch)
            == result[bound]["hit_count"]
        )
    assert result["min"]["hit_count"] <= result["max"]["hit_count"]


def test_all_same_score_worst_case_bounds():
    docs = [f"D{i}" for i in range(14)]
    queries = [
        QuerySpec(f"q{i+1}", tuple((d, 1) for d in docs))
        for i in range(50)
    ]
    branch = frozenset(docs[:3])
    result = solve_bounds(queries, 6, branch)
    # 全部同分时首屏即入库顺序前 6 位：分馆全置后得 0，
    # 任一馆档号进入前 6 位则 50 次查询全部命中（按查询计，布尔）
    assert result["min"]["hit_count"] == 0
    assert result["max"]["hit_count"] == 50
    assert not (set(result["min"]["intake_order"][:6]) & branch)
    assert set(result["max"]["intake_order"][:6]) & branch


def test_crossing_group_lower_scored_docs_still_admitted():
    # 跨线组只取部分名额时，更低分档号不可能挤入首屏；但要确认
    # 预处理不会把跨线组之后的档号错误纳入（回归 seed=30 类缺陷）
    queries = [
        QuerySpec("q1", (
            ("D4", 10), ("D2", 5), ("D1", 3), ("D3", 3), ("D0", 0),
        )),
    ]
    branch = frozenset({"D3"})
    result = solve_bounds(queries, 3, branch)
    # 首屏 = D4、D2 + {D1,D3} 中的一个；D3 可进可不进
    assert result["min"]["hit_count"] == 0
    assert result["max"]["hit_count"] == 1
    top_max = query_top_screen(
        queries[0], result["max"]["intake_order"], 3
    )
    assert "D3" in top_max


def test_integer_doc_ids_handled_as_strings_at_api_boundary():
    # 算法层直接以字符串档号工作；整数档号的归一化在 models 层测试
    queries = [QuerySpec(query_id="q1", candidates=(("1", 0), ("2", 0)))]
    result = solve_bounds(queries, 1, frozenset({"1"}))
    assert result["min"]["hit_count"] == 0
    assert result["max"]["hit_count"] == 1
