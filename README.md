# 档案首屏命中核算服务

旧检索只保留了各次查询的**候选档号与整数分**，没有保留同分档号之间的先后
顺序。本服务基于这些证据，核算**某分馆的档案至少 / 至多出现在多少次查询的
首屏**，并各给出一份可复算的完整入库顺序；同时支持档案员按台账**整批换报**
入库顺序，换报冲突则退回并继续按原生效证据出数。

此外，本服务提供**旧检索日志卷复原 API**：档案员找回的若干卷片段已分别作为
批次单独入库，复原接口按台账给出的每片“可能起行”做约束拼装，校验重叠行
一致性与整卷覆盖/日志唯一性，唯一确定后按行号编查询号、沿用同一套建批规则
核算入库，并以卷号维度保证并发重送/重启幂等、同卷改材料退回。

## 业务规则与建模

1. 检索排序：高分优先；同一次查询内分数相同的档号，按**全馆同一份入库
   顺序**取舍；首屏只取前 `screen_size` 个。
2. 所有查询共用同一份入库顺序（涉及档号的一个全排列，档号总数 ≤ 14）。
3. 命中按“查询”计：同一次查询首屏内出现多个该分馆档号，仍只算 1 次。
4. 单批最多 50 次查询、至多涉及 14 个档号（入参强校验）。

### 核算思路（`app/ranking.py`）

- 对每个查询按分数分组，从高到低消费首屏名额：
  - 整组能进首屏的档号记为“高分入选档号”（结论与入库顺序无关）；
  - 遇到装不下的同分组即**跨线组**，组内只有 `s` 个名额，由入库顺序决定；
  - 跨线组内若无分馆档号，该查询结论同样与顺序无关。
- 对仍与顺序有关的查询，用**状态压缩 DP** 枚举 14 个档号的全排列
  （2^14 个子集）：一个跨线组在“组内已落位档号数恰好达到 `s`”的那一步
  完成判定，首屏 = 高分入选档号 + 组内前 `s` 个已落位档号。转换奖励只
  依赖子集掩码、与到达路径无关，子集 DP 严格成立，同时求出最小/最大界
  并通过父指针重建两份完整入库顺序。
- 每份 DP 结果都用独立的确定性复算（`count_hits`）交叉验证，不一致直接
  报错，保证返回的顺序一定能复算出所报数字。
- 自测中 DP 与“全排列暴力枚举”在 60 组随机场景上逐一对照（见
  `tests/test_ranking.py`）。

## 证据与换报（“每次核算只用同一份生效证据”）

SQLite 中每个批次保存证据版本链（`evidence` 表，同一时刻恰有一个
`effective=1`）：

- **v1 original**：只有候选档号与整数分，入库顺序未知；附带 min/max 两份
  核算，每份都带完整入库顺序与逐查询首屏明细，可直接复算。
- 档案员整批换报（`POST /batches/{id}/replacement`）：提交的顺序必须是本批
  全部涉及档号的**无重复全排列**。通过则在单个事务内写入新版本
  （replacement，含台账来源/备注）、原子切换生效标记，并按新顺序做确定性
  复算，保存一份 `exact` 核算。
- 换报冲突（缺号、台账外多号、重号）：登记尝试记录后**退回**，HTTP 409
  响应中原样返回当前生效证据的核算结果，生效证据不变。

## 旧卷片段复原（`POST /volumes/restore`）

档案员只找回一卷旧检索日志的至多 8 段备份，每段已通过 `POST /batches` 单独
入库（片段批号即批次号，段内行序取 `queries.position`）。复原请求体：

```json
{
  "volume_no": "VOL-2026-001",
  "total_lines": 8,
  "screen_size": 2,
  "branch_doc_ids": ["A", "B"],
  "fragments": [
    {"batch_id": "f123...", "possible_starts": [1, 2]},
    {"batch_id": "f456...", "possible_starts": [2, 3, 4]}
  ]
}
```

约束与算法（`app/restore.py`，纯函数、可独立自测）：

1. 卷号任意字符串/整数；`total_lines` 1..50；`screen_size ≥ 1`；
   `branch_doc_ids` 非空；`fragments` 1..8 片，每片 `possible_starts` 1..8
   个正整数（形状/上限不符 HTTP 422；片段批号不存在 HTTP 404）。
2. 每片选一个台账候选起行 `s`，片内第 `i` 行落在卷第 `s+i` 行；越界候选
   （`s + 片长 - 1 > total_lines`）自动剔除；一片无任何可行起行即退回
   `no_feasible_start`。
3. 重叠行一致性按**规范化内容键** `sorted((档号, 分数))` 比较：忽略片内查询号
   与候选排列；档号或任一分数不同即冲突，诊断给出卷行、两片批号/起行与双方
   内容。
4. 完整拼法必须覆盖第 1..N 行且无冲突。求解为带剪枝的 DFS：MRV 片段排序、
   增量放置/撤销、覆盖可达性剪枝、`(深度, 行状态)` 记忆化去重，并把不同日志
   截到 2 种。最坏规模 8 片 × 8 起行 × 50 行在本机毫秒级完成；算法结论与
   全组合暴力枚举在 2000 组随机小例（另含 pytest 内 60 组参数对照）上逐一
   一致。
5. **无解**（含容量不足 `coverage_capacity`、行不可达 `coverage_unreachable`、
   重叠冲突 `no_complete_assembly`）或**两种完整无冲突拼法得到不同日志**
   （`ambiguous_log`，响应附 `differing_lines` 与两套候选日志）均 HTTP 409
   退回，`reason` 为中文原因、`diagnostics` 为结构化证据，且不落任何卷/批次
   数据；材料更正后可直接重试。
6. 日志唯一确定后，按行号编 `q1..qN`（**内容相同的行仍是不同查询**，不做
   去重），构造标准 `BatchIn` 走 `normalize_batch` 与 `solve_bounds`：
   查询数 ≤ 50、档号 ≤ 14、分馆档号须在候选中等原规则全部生效（不符 422）。
7. 卷号与核算批次在**同一个 SQLite 事务**写入 `restored_volumes` 与
   `batches/queries/evidence/computations`（`db.insert_restored_batch`）；
   任一步失败整体回滚，可安全重试。

幂等与并发（`restored_volumes.volume_no` 主键、`batch_id` 唯一）：

- 材料指纹 = 规范化请求（卷号/行数/首屏/分馆档号集合/各片批号与起行集合，
  与列表次序无关）的 SHA-256。
- 同卷**同材料**重送、并发重送或服务重启后重放：返回 HTTP 200
  `idempotent_replay=true` 与**同一批号**及同一核算结果；首次为 HTTP 201。
  进程内写锁 + 锁内双重检查 + 主键 `IntegrityError` 兜底，保证多线程/多进程
  竞争下只产生一个批次（已用 12/16 线程并发实测）。
- 同卷**改报材料**：HTTP 409 `volume_material_conflict`，响应带
  `existing_batch_id`，原批次与生效证据不变。
- `GET /volumes/{volume_no}` 读回卷号-批号链接、材料指纹、选定拼法；核算
  结果仍走 `GET /batches/{batch_id}`，复原批次与普通批次完全同构，可继续
  换报。
- 路径别名：`POST /restore`、`POST /api/volumes/restore`、`POST /api/restore`
  与主路径 `/volumes/restore` 等价。

可直接执行的请求（含成功、幂等重放、改材料/冲突/歧义三类退回与 422 校验）：

- `examples/restore-api-requests.http`：逐段 curl + jq  walkthrough；
- `examples/restore-demo.sh`：带断言的端到端脚本（`bash examples/restore-demo.sh`，
  可用 `BASE=...` 指定服务，卷号带时间戳可反复执行）；已在本机对真实
  uvicorn 跑通 21 项断言。

## 目录结构

```
app/
  main.py       FastAPI 端点（试算/建批/查询/换报/卷复原/卷读回）
  ranking.py    排序复算、状态压缩 DP、最小/最大界
  restore.py    片段约束拼装：起行选择、重叠一致性、全覆盖与日志唯一性
  models.py     Pydantic 模型与入参语义校验
  db.py         SQLite 表结构、事务化写入与读取（含 restored_volumes）
tests/          152 项自测（DP 对暴力枚举、API 端到端、持久化、冲突退回、
                复原拼装/幂等/重启/并发/随机暴力对照）
examples/api-requests.http        原建批/换报 curl 示例
examples/restore-api-requests.http 复原与各类退回 curl 示例
examples/restore-demo.sh          复原关键流程带断言的端到端脚本
Dockerfile / docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000，SQLite 落在命名卷 archive-data 的
# /data/archive.db；健康检查 GET /health
# 新表 restored_volumes 在启动 init_db 时 CREATE TABLE IF NOT EXISTS，
# 旧数据卷升级后自动补表，卷号-批号链接与批次一同持久化。
```

启动后可执行复原全流程演示（先在另一个终端确保服务已起）：

```bash
bash examples/restore-demo.sh                 # 默认 BASE=http://127.0.0.1:8000
# 或按 examples/restore-api-requests.http 逐段执行 curl
```

## 本地（无 Docker）运行与自测

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
pip install pytest httpx
ARCHIVE_DB_PATH=./archive.db uvicorn app.main:app --port 8000
python -m pytest tests/ -q
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/batches/dry-run` | 试算：完整核算但不落库 |
| POST | `/batches` | 建批：核算并整批写入 SQLite（201）；片段备份也走此接口单独入库 |
| GET | `/batches/{batch_id}` | 批次详情：生效证据、核算明细、证据历史、换报尝试 |
| POST | `/batches/{batch_id}/replacement` | 整批换报；冲突返回 409 并按原证据出数 |
| POST | `/volumes/restore` | 旧卷片段复原：拼装→唯一日志→按行建批核算→卷号与批号同事务入库（201/200 重放）；别名 `/restore`、`/api/volumes/restore`、`/api/restore` |
| GET | `/volumes/{volume_no}` | 读回复原卷的卷号-批号链接、材料指纹与选定拼法 |

完整请求体见 `examples/api-requests.http` 与 `examples/restore-api-requests.http`。核心载荷示例：

```json
{
  "screen_size": 2,
  "branch_doc_ids": ["A", "B"],
  "queries": [
    {"query_id": "q1", "candidates": [
      {"doc_id": "A", "score": 9},
      {"doc_id": "C", "score": 9},
      {"doc_id": "B", "score": 5}]}
  ]
}
```

响应中每个界（min/max/exact）都包含：

- `hit_count`：命中的查询次数；
- `intake_order`：完整入库顺序（涉及档号的全排列）；
- `per_query_top_screen`：逐查询首屏档号与是否命中，可按规则手工复算。

## 校验与错误码

- 查询数 > 50、档号数 > 14、查询内档号重复、分馆档号不在候选中、
  `screen_size < 1` 等：HTTP 422；
- 批次不存在：HTTP 404；
- 换报顺序不是全排列（缺号/多号/重号）：HTTP 409，登记尝试并退回；
- 复原请求形状/上限不符（`total_lines` 越界、片段 > 8、每片起行 > 8、
  起行 < 1、片段批号重复等）：HTTP 422；引用的片段批号不存在：HTTP 404；
- 复原拼法不成立：HTTP 409，`code` 取值：
  - `no_feasible_start`：某片的台账起行无一能使整片落在卷内；
  - `coverage_capacity` / `coverage_unreachable`：片段行数容量或放置区间
    并集无法覆盖全卷；
  - `no_complete_assembly`：存在重叠冲突或缺口，无完整无冲突拼法
    （`diagnostics.overlap_conflicts` / `uncovered_line_examples` 给证据）；
  - `ambiguous_log`：两种完整无冲突拼法得到不同日志
    （`diagnostics.differing_lines` 与两套候选日志）；
  - `volume_material_conflict`：同卷号已按另一套材料入库，退回并指向既有
    批号（幂等重放同材料则为 HTTP 200 + `idempotent_replay=true`）。
