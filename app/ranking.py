"""核心核算：首屏命中次数的最小/最大界与完整入库顺序。

旧检索只保留了每次查询的候选档号与整数分，没有保留任何同分档号的
先后顺序。检索排序规则为：

1. 高分优先（分数从高到低）；
2. 同一次查询内分数相同的档号，按全馆同一份入库顺序取舍；
3. 首屏只取前 ``screen_size`` 个档号。

给定全部查询后，任意档号的相对先后可以自由选择，但所有查询共用同一
份入库顺序。本模块用状态压缩 DP（档号总数 <= 14）求：

* 目标分馆档号至少 / 至多出现在多少次查询的首屏（命中按“查询”计，
  同一次查询首屏内出现多个该分馆档号仍只算 1 次）；
* 各给出一份可复算的完整入库顺序（涉及档号的全排列）。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class QuerySpec:
    """一次查询的候选档号与整数分。"""

    query_id: str
    candidates: tuple[tuple[str, int], ...]  # (档号, 整数分)，去重后的原始顺序

    @property
    def docs(self) -> frozenset[str]:
        return frozenset(doc for doc, _ in self.candidates)


class RankingError(ValueError):
    """输入数据不满足核算前提。"""


# --------------------------------------------------------------------------- #
# 单份固定入库顺序下的确定性复算
# --------------------------------------------------------------------------- #
def query_top_screen(query: QuerySpec, order: list[str], screen_size: int) -> list[str]:
    """按固定入库顺序复算一次查询的首屏档号（高分优先，同分按入库顺序）。"""
    rank = {doc: i for i, doc in enumerate(order)}
    ordered = sorted(
        query.candidates,
        key=lambda item: (-item[1], rank[item[0]]),
    )
    return [doc for doc, _ in ordered[:screen_size]]


def simulate(
    queries: list[QuerySpec],
    order: list[str],
    screen_size: int,
    branch_docs: frozenset[str],
) -> dict[str, list[str]]:
    """返回每次查询在给定入库顺序下的首屏档号清单。"""
    return {
        q.query_id: query_top_screen(q, order, screen_size)
        for q in queries
    }


def count_hits(
    queries: list[QuerySpec],
    order: list[str],
    screen_size: int,
    branch_docs: frozenset[str],
) -> int:
    """固定入库顺序下，分馆档号出现在首屏的查询次数。"""
    top = simulate(queries, order, screen_size, branch_docs)
    return sum(1 for docs in top.values() if branch_docs.intersection(docs))


# --------------------------------------------------------------------------- #
# 预处理：把每个查询拆成“已定档号组 / 跨线组 / 组外档号”
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _Plan:
    query: QuerySpec
    kind: str          # "fixed"（结论与入库顺序无关）或 "variable"
    fixed_hit: bool = False
    # variable 情形：
    higher_mask: int = 0   # 严格高于跨线组分数且必进首屏的档号
    group_mask: int = 0    # 跨线同分档号集合
    slots: int = 0         # 跨线组能进首屏的名额 s


def _build_plans(
    queries: list[QuerySpec],
    doc_index: dict[str, int],
    branch_mask: int,
    screen_size: int,
) -> list[_Plan]:
    plans: list[_Plan] = []
    for query in queries:
        groups: dict[int, list[str]] = {}
        for doc, score in query.candidates:
            groups.setdefault(score, []).append(doc)

        higher_mask = 0
        remaining = screen_size
        crossing_group: list[str] | None = None
        slots = 0
        for score in sorted(groups, reverse=True):
            group = groups[score]
            gmask = _mask_of(group, doc_index)
            if remaining <= 0:
                # 首屏已被更高分档号占满，本组及更低分组全部出局
                break
            if len(group) <= remaining:
                # 整组进首屏
                higher_mask |= gmask
                remaining -= len(group)
                continue
            # 跨线组：组内只有 remaining 个名额；更低分的档号必然出局，
            # 无需再向下遍历
            crossing_group = group
            slots = remaining
            break

        if crossing_group is None:
            # 没有跨线组：首屏名单完全由分数决定，与入库顺序无关
            plans.append(
                _Plan(
                    query=query,
                    kind="fixed",
                    fixed_hit=bool(higher_mask & branch_mask),
                )
            )
            continue

        group_mask = _mask_of(crossing_group, doc_index)
        if not (group_mask & branch_mask):
            # 跨线组内没有任何分馆档号：组内名额无论给谁都不可能命中，
            # 是否命中只取决于高分入选档号，与入库顺序无关
            plans.append(
                _Plan(
                    query=query,
                    kind="fixed",
                    fixed_hit=bool(higher_mask & branch_mask),
                )
            )
            continue
        plans.append(
            _Plan(
                query=query,
                kind="variable",
                higher_mask=higher_mask,
                group_mask=group_mask,
                slots=slots,
            )
        )
    return plans


def _mask_of(docs, doc_index: dict[str, int]) -> int:
    mask = 0
    for doc in docs:
        mask |= 1 << doc_index[doc]
    return mask


# --------------------------------------------------------------------------- #
# 状态压缩 DP：枚举入库顺序（档号全排列），求命中查询数的最小/最大值
# --------------------------------------------------------------------------- #
def solve_bounds(
    queries: list[QuerySpec],
    screen_size: int,
    branch_docs: frozenset[str],
) -> dict:
    """核算至少/至多命中次数，并给出各自的完整入库顺序。

    返回::

        {
          "min": {"hit_count": int, "intake_order": [档号...]},
          "max": {"hit_count": int, "intake_order": [档号...]},
        }
    """
    all_docs = sorted(frozenset().union(*(q.docs for q in queries)))
    n = len(all_docs)
    if n > 14:
        raise RankingError(f"涉及档号共 {n} 个，超过上限 14 个")
    doc_index = {doc: i for i, doc in enumerate(all_docs)}
    branch_mask = _mask_of(sorted(branch_docs), doc_index)
    full_mask = (1 << n) - 1

    plans = _build_plans(queries, doc_index, branch_mask, screen_size)
    constant_hits = sum(1 for p in plans if p.kind == "fixed" and p.fixed_hit)
    variables = [p for p in plans if p.kind == "variable"]

    size = 1 << n
    # 与入库顺序无关的固定命中直接计入初值
    dp_min = [None] * size
    dp_max = [None] * size
    parent_min = [-1] * size
    parent_max = [-1] * size
    dp_min[0] = dp_max[0] = constant_hits

    # 预计算各子集的位计数，转换内反复使用
    popcount = [mask.bit_count() for mask in range(size)]

    # 每个 variable 查询的 (跨线组掩码, 组内名额, 高分入选掩码) 三元组
    plan_specs = [
        (p.group_mask, p.slots, p.higher_mask) for p in variables
    ]

    def transition_reward(mask: int, prev: int) -> int:
        """从 prev 加一个档号到 mask 时，恰好在本步判定的查询命中数。

        一个跨线组在“组内已落位数恰好达到 slots”的那一步判定；组内
        首屏名额就是这 slots 个已落位档号。一步可能同时满足多个查询
        （即便新落位档号不属于某个组，该组也可能因别的组先落满而在
        同一步达到 slots），所以必须逐个检查全部 variable 查询。
        奖励只依赖 mask/prev，与到达路径无关，子集 DP 严格成立。
        """
        reward = 0
        for group_mask, slots, higher_mask in plan_specs:
            if popcount[mask & group_mask] != slots:
                continue  # 本步尚未落满组内名额
            if popcount[prev & group_mask] >= slots:
                continue  # 该组在更早的转换已经判定过
            # 首屏 = 高分入选档号 + 组内前 slots 个已落位档号；
            # 任一为分馆档号即命中
            if (higher_mask | (mask & group_mask)) & branch_mask:
                reward += 1
        return reward

    for mask in range(1, size):
        best_lo: int | None = None
        best_hi: int | None = None
        best_parent_lo = -1
        best_parent_hi = -1
        bits = mask
        while bits:
            bit = bits & -bits
            bits -= bit
            prev = mask ^ bit
            base_lo = dp_min[prev]
            base_hi = dp_max[prev]
            if base_lo is None:
                continue
            reward = transition_reward(mask, prev)
            lo = base_lo + reward
            hi = base_hi + reward
            if best_lo is None or lo < best_lo:
                best_lo, best_parent_lo = lo, prev
            if best_hi is None or hi > best_hi:
                best_hi, best_parent_hi = hi, prev
        dp_min[mask] = best_lo
        dp_max[mask] = best_hi
        parent_min[mask] = best_parent_lo
        parent_max[mask] = best_parent_hi

    order_min = _reconstruct(all_docs, parent_min, full_mask)
    order_max = _reconstruct(all_docs, parent_max, full_mask)

    # 用确定性复算交叉验证 DP 结论，保证两份顺序可复算
    verify_min = count_hits(queries, order_min, screen_size, branch_docs)
    verify_max = count_hits(queries, order_max, screen_size, branch_docs)
    if verify_min != dp_min[full_mask] or verify_max != dp_max[full_mask]:
        raise AssertionError(
            f"DP 与复算不一致: dp=({dp_min[full_mask]},{dp_max[full_mask]}) "
            f"verify=({verify_min},{verify_max})"
        )

    return {
        "min": {"hit_count": verify_min, "intake_order": order_min},
        "max": {"hit_count": verify_max, "intake_order": order_max},
        "doc_count": n,
        "constant_hits": constant_hits,
    }


def _reconstruct(docs: list[str], parent: list[int], full_mask: int) -> list[str]:
    order: list[str] = []
    mask = full_mask
    while mask:
        prev = parent[mask]
        bit = mask ^ prev
        index = bit.bit_length() - 1
        order.append(docs[index])
        mask = prev
    order.reverse()
    return order
