"""旧检索日志卷的片段复原（约束拼装）。

场景：一卷共 ``total_lines`` 行的旧检索日志只找回至多 8 段备份，每段已作为
一个批次（``batches`` 表）单独入库，段内各行按 ``queries.position`` 保持原行序。
档案员为每片提交台账上的至多 8 个“可能起行”。

复原规则（与任务约定逐条对应）：

* 每片从候选起行中选一个 ``s``，片内第 ``i`` 行（0 基）落在全卷第 ``s+i`` 行；
  整片必须落在 ``1..total_lines`` 内；
* 任意两片在同一卷行上重叠时，该行的档号集合与各档分数必须完全相同；
  比较使用规范化内容键（``(档号, 分数)`` 排序元组），因此忽略片内查询号与
  候选排列；
* 内容相同的两行仍是两行（位置数组保留重复行，最终各编一个查询号）；
* 完整拼法必须覆盖全卷每一行（无缺口）且无冲突；
* 若不存在完整无冲突拼法，或两种完整无冲突拼法得到不同日志，给出可解释的
  退回诊断。

求解规模上限：片数 <= 8、每片起行候选 <= 8、卷行数 <= 50，最坏组合
``8**8``。本模块用“行内容键编号 + 增量放置/撤销 + 覆盖可达性剪枝 +
``(深度, 行状态)`` 记忆化去重 + 不同日志截到 2 种”的 DFS，保证在上限内
快速且结论完备：唯一日志时穷尽所有完整拼法仍只得到同一日志，歧义时找到
两种不同日志即返回。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# 与 models.py 的入参上限保持一致（这里独立定义以便纯算法层使用）
MAX_FRAGMENTS = 8
MAX_START_CHOICES = 8
MAX_VOLUME_LINES = 50

# 行内容键：规范化后的 (档号, 整数分) 序列；与候选顺序、片内查询号无关
LineKey = tuple[tuple[str, int], ...]


class RestoreRejection(ValueError):
    """复原拼法不成立：调用方应退回（HTTP 409）并附上原因与诊断。"""

    def __init__(self, code: str, reason: str, details: dict | None = None):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.details = details or {}


def canonical_line(candidates) -> LineKey:
    """把一行候选规范化为可比较的内容键。

    忽略候选排列：同一行无论候选以何种顺序存储，键都相同。
    """
    return tuple(sorted((str(doc), int(score)) for doc, score in candidates))


@dataclass(frozen=True)
class FragmentSpec:
    """一个已入库片段的复原输入。"""

    batch_id: str
    lines: list[LineKey]                 # 片内各行的规范化内容键（原行序）
    possible_starts: list[int]           # 台账可能起行（原始候选，可能含越界值）

    @property
    def length(self) -> int:
        return len(self.lines)


@dataclass(frozen=True)
class AssemblyVariant:
    """一种完整拼法及其得到的日志（行键序列，长度 = 卷行数）。"""

    log: tuple[LineKey, ...]
    placements: dict[str, int]           # 片段批号 -> 选定起行（1 基）


@dataclass
class AssemblyResult:
    """拼装结果：``unique`` / ``ambiguous``；``rejected`` 直接抛
    :class:`RestoreRejection`，不会出现在返回值中。"""

    status: str                          # "unique" | "ambiguous"
    total_lines: int
    variants: list[AssemblyVariant] = field(default_factory=list)
    states_visited: int = 0
    placements_tried: int = 0

    @property
    def unique_variant(self) -> AssemblyVariant:
        if self.status != "unique" or not self.variants:
            raise RuntimeError("AssemblyResult 非 unique 状态")
        return self.variants[0]


def _dedupe_starts(starts: list[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for s in starts:
        s = int(s)
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def assemble(fragments: list[FragmentSpec], total_lines: int) -> AssemblyResult:
    """枚举并校验所有完整无冲突拼法，返回唯一日志或两种不同日志。

    任何“无解”情形都抛 :class:`RestoreRejection`，``details`` 中带结构化诊断。
    """
    n = int(total_lines)
    if not (1 <= n <= MAX_VOLUME_LINES):
        raise RestoreRejection(
            "bad_volume_lines",
            f"整卷行数 {n} 超出允许范围 1..{MAX_VOLUME_LINES}",
        )
    if not (1 <= len(fragments) <= MAX_FRAGMENTS):
        raise RestoreRejection(
            "bad_fragment_count",
            f"片段数 {len(fragments)} 超出允许范围 1..{MAX_FRAGMENTS}",
        )

    # ---- 1. 每片可行起行（整片落在 1..n） -------------------------------
    feasible: list[list[int]] = []
    for frag in fragments:
        if frag.length < 1:
            raise RestoreRejection(
                "empty_fragment",
                f"片段 {frag.batch_id} 没有任何日志行，无法参与复原",
                {"fragment_batch_id": frag.batch_id},
            )
        max_start = n - frag.length + 1
        opts = [s for s in _dedupe_starts(frag.possible_starts) if 1 <= s <= max_start]
        if not opts:
            raw = _dedupe_starts(frag.possible_starts)
            raise RestoreRejection(
                "no_feasible_start",
                "片段 "
                f"{frag.batch_id} 共 {frag.length} 行，台账候选起行 {raw} "
                f"无一能使整片落在全卷 1..{n} 行内（该片合法起行范围为 "
                f"1..{max_start}）",
                {
                    "fragment_batch_id": frag.batch_id,
                    "fragment_lines": frag.length,
                    "total_lines": n,
                    "feasible_start_range": [1, max_start],
                    "submitted_starts": raw,
                },
            )
        feasible.append(sorted(opts))

    # 覆盖容量的必要条件：所有片段行数之和（含重叠）都小于卷行数时，
    # 任何拼法都不可能覆盖全卷。
    total_fragment_lines = sum(f.length for f in fragments)
    if total_fragment_lines < n:
        raise RestoreRejection(
            "coverage_capacity",
            f"全部 {len(fragments)} 个片段共 {total_fragment_lines} 行，"
            f"少于整卷 {n} 行；即使互不重叠也无法覆盖全卷，不存在完整拼法",
            {
                "total_lines": n,
                "total_fragment_lines": total_fragment_lines,
                "fragment_line_counts": [f.length for f in fragments],
            },
        )

    # 全局可达性：每一卷行都必须至少能被某个片段的某个可行起行覆盖，
    # 否则无论如何选择都有行永远空缺。
    full_mask = (1 << n) - 1
    global_reach = 0
    for frag, opts in zip(fragments, feasible):
        mask = 0
        for s in opts:
            for j in range(frag.length):
                mask |= 1 << (s + j - 1)
        global_reach |= mask
    unreachable_rows = [r + 1 for r in range(n) if not (global_reach & (1 << r))]
    if unreachable_rows:
        raise RestoreRejection(
            "coverage_unreachable",
            "卷行 "
            f"{unreachable_rows} 无法被任何片段的任何台账候选起行覆盖"
            "（各片可行放置区间的并集未覆盖全卷），不存在完整拼法",
            {
                "total_lines": n,
                "unreachable_lines": unreachable_rows,
                "placement_ranges": [
                    {
                        "fragment_batch_id": frag.batch_id,
                        "feasible_starts": opts,
                        "coverable_rows": sorted(
                            {
                                s + j
                                for s in opts
                                for j in range(frag.length)
                            }
                        ),
                    }
                    for frag, opts in zip(fragments, feasible)
                ],
            },
        )

    # ---- 2. 行内容键编号（跨片段共享同一编号空间） -------------------------
    key_to_id: dict[LineKey, int] = {}
    id_to_key: list[LineKey] = []

    def kid(key: LineKey) -> int:
        if key not in key_to_id:
            key_to_id[key] = len(id_to_key) + 1  # 0 保留给“未覆盖”
            id_to_key.append(key)
        return key_to_id[key]

    frag_key_ids: list[list[int]] = [
        [kid(line) for line in frag.lines] for frag in fragments
    ]

    # ---- 3. 搜索顺序：可行选项少、片行长的片段优先（MRV，减少分支） --------
    order = sorted(
        range(len(fragments)),
        key=lambda i: (len(feasible[i]), -fragments[i].length, i),
    )

    # 每个搜索序片段在其任意可行起行下能覆盖到的卷行位掩码（0 基）
    reach_mask: list[int] = []
    options_in_order: list[list[int]] = []
    keys_in_order: list[list[int]] = []
    for oi in order:
        mask = 0
        for s in feasible[oi]:
            for j in range(fragments[oi].length):
                mask |= 1 << (s + j - 1)
        reach_mask.append(mask)
        options_in_order.append(feasible[oi])
        keys_in_order.append(frag_key_ids[oi])

    # ---- 4. 增量 DFS -------------------------------------------------------
    rows = [0] * n            # 卷行 -> 内容键编号；0 = 未覆盖
    row_owner = [-1] * n      # 卷行 -> 首次覆盖它的搜索序片段
    chosen_start: dict[int, int] = {}   # 搜索序片段下标 -> 起行
    solutions: dict[tuple[int, ...], dict[str, int]] = {}  # 日志编号元组 -> 代表拼法
    visited: set[tuple[int, tuple[int, ...]]] = set()

    conflict_samples: list[dict] = []
    gap_samples: list[list[int]] = []
    states_visited = 0
    placements_tried = 0
    STOP = object()

    def record_conflict(oi: int, s: int, local_j: int, row0: int,
                        old_id: int, new_id: int) -> None:
        owner_oi = row_owner[row0]
        sample = {
            "volume_line": row0 + 1,
            "fragment_a": fragments[order[owner_oi]].batch_id,
            "fragment_a_start": chosen_start.get(owner_oi),
            "fragment_b": fragments[order[oi]].batch_id,
            "fragment_b_start": s,
            "line_in_fragment_b": local_j + 1,
            "line_a": [
                {"doc_id": d, "score": sc} for d, sc in id_to_key[old_id - 1]
            ],
            "line_b": [
                {"doc_id": d, "score": sc} for d, sc in id_to_key[new_id - 1]
            ],
        }
        if sample not in conflict_samples and len(conflict_samples) < 5:
            conflict_samples.append(sample)

    def dfs(depth: int) -> object | None:
        nonlocal states_visited, placements_tried
        if len(solutions) >= 2:
            return STOP

        state_key = (depth, tuple(rows))
        if state_key in visited:
            return None
        visited.add(state_key)
        states_visited += 1

        if depth == len(order):
            uncovered = [r + 1 for r, v in enumerate(rows) if v == 0]
            if uncovered:
                if uncovered not in gap_samples and len(gap_samples) < 5:
                    gap_samples.append(uncovered)
                return None  # 拼法不完整（有缺口）
            log_tuple = tuple(rows)
            if log_tuple not in solutions:
                solutions[log_tuple] = {
                    fragments[order[oi]].batch_id: chosen_start[oi]
                    for oi in range(len(order))
                }
            return STOP if len(solutions) >= 2 else None

        # 覆盖可达性剪枝：仍未覆盖的行必须至少能被某个剩余片段的某种
        # 可行放置覆盖，否则本分支不可能完整。
        uncovered_mask = 0
        for r, v in enumerate(rows):
            if v == 0:
                uncovered_mask |= 1 << r
        remaining_reach = 0
        for d in range(depth, len(order)):
            remaining_reach |= reach_mask[d]
        if uncovered_mask & ~remaining_reach:
            return None

        oi = depth
        frag = fragments[order[oi]]
        line_ids = keys_in_order[oi]
        for s in options_in_order[oi]:
            placements_tried += 1
            affected: list[int] = []  # 本次新覆盖、撤销时需复位的卷行（0 基）
            ok = True
            for j, kid_value in enumerate(line_ids):
                r = s + j - 1
                old = rows[r]
                if old != 0:
                    if old != kid_value:
                        record_conflict(oi, s, j, r, old, kid_value)
                        ok = False
                        break
                    # 同一内容键重叠：一致，不改动
                else:
                    rows[r] = kid_value
                    row_owner[r] = oi
                    affected.append(r)
            if ok:
                chosen_start[oi] = s
                stop = dfs(depth + 1)
                if stop is STOP:
                    return STOP
            # 撤销本次放置
            for r in affected:
                rows[r] = 0
                row_owner[r] = -1
            chosen_start.pop(oi, None)
        return None

    dfs(0)

    # ---- 5. 汇总 -----------------------------------------------------------
    if not solutions:
        details: dict = {
            "total_lines": n,
            "fragment_count": len(fragments),
            "states_visited": states_visited,
            "placements_tried": placements_tried,
        }
        if conflict_samples:
            details["overlap_conflicts"] = conflict_samples
        if gap_samples:
            details["uncovered_line_examples"] = gap_samples

        parts = ["不存在完整且无冲突的拼法"]
        if conflict_samples:
            c = conflict_samples[0]
            parts.append(
                f"第 {c['volume_line']} 行重叠内容不一致："
                f"片段 {c['fragment_a']}（起行 {c['fragment_a_start']}）"
                f"与片段 {c['fragment_b']}（起行 {c['fragment_b_start']}）"
                f"在该行的档号/分数不同"
            )
        if gap_samples:
            parts.append(
                "仍有卷行无任何片段覆盖，例如未覆盖行 "
                f"{gap_samples[0]}"
            )
        if not conflict_samples and not gap_samples:
            parts.append("所有候选起行组合均不满足约束")
        raise RestoreRejection(
            "no_complete_assembly",
            "；".join(parts) + "。请核对片段批号、台账可能起行与各段备份内容。",
            details,
        )

    variants = [
        AssemblyVariant(
            log=tuple(id_to_key[k - 1] for k in log_ids),
            placements=placements,
        )
        for log_ids, placements in solutions.items()
    ]

    if len(variants) >= 2:
        # 找到两种不同日志即歧义退回（搜索已在截到 2 种时提前停止）
        diffs = _diff_logs(variants[0].log, variants[1].log)
        raise RestoreRejection(
            "ambiguous_log",
            "存在两种无冲突的完整拼法，但拼出的整卷日志不同，无法唯一复原；"
            f"差异行（卷行号）：{[d['line'] for d in diffs]}。"
            "请档案员核对台账起行后重新提交。",
            {
                "total_lines": n,
                "distinct_logs_found": len(variants),
                "differing_lines": diffs,
                "candidate_assemblies": [
                    {
                        "placements": v.placements,
                        "log": [
                            [{"doc_id": d, "score": sc} for d, sc in line]
                            for line in v.log
                        ],
                    }
                    for v in variants
                ],
                "states_visited": states_visited,
            },
        )

    return AssemblyResult(
        status="unique",
        total_lines=n,
        variants=variants,
        states_visited=states_visited,
        placements_tried=placements_tried,
    )


def _diff_logs(log_a: tuple[LineKey, ...], log_b: tuple[LineKey, ...]) -> list[dict]:
    diffs: list[dict] = []
    for idx, (a, b) in enumerate(zip(log_a, log_b), start=1):
        if a != b:
            diffs.append(
                {
                    "line": idx,
                    "log_a": [{"doc_id": d, "score": sc} for d, sc in a],
                    "log_b": [{"doc_id": d, "score": sc} for d, sc in b],
                }
            )
    return diffs


def line_log_payload(log: tuple[LineKey, ...]) -> list[dict]:
    """把复原日志转成 API 友好的逐行载荷（行号即查询号）。"""
    return [
        {
            "line": line_no,
            "query_id": f"q{line_no}",
            "candidates": [
                {"doc_id": doc, "score": score} for doc, score in line
            ],
        }
        for line_no, line in enumerate(log, start=1)
    ]
