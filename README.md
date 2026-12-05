# 档案首屏命中核算服务

旧检索只保留了各次查询的**候选档号与整数分**，没有保留同分档号之间的先后
顺序。本服务基于这些证据，核算**某分馆的档案至少 / 至多出现在多少次查询的
首屏**，并各给出一份可复算的完整入库顺序；同时支持档案员按台账**整批换报**
入库顺序，换报冲突则退回并继续按原生效证据出数。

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

## 目录结构

```
app/
  main.py       FastAPI 端点（试算/建批/查询/换报）
  ranking.py    排序复算、状态压缩 DP、最小/最大界
  models.py     Pydantic 模型与入参语义校验
  db.py         SQLite 表结构、事务化写入与读取
tests/          78 项自测（DP 对暴力枚举、API 端到端、持久化、冲突退回）
examples/api-requests.http   可直接执行的 curl 请求示例
Dockerfile / docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000，SQLite 落在命名卷 archive-data 的
# /data/archive.db；健康检查 GET /health
```

## 本地（无 Docker）运行与自测

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
pip install pytest httpx
ARCHIVE_DB_PATH=./archive.db uvicorn app.main:app --port 8000
python -I -m pytest tests/ -q
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/batches/dry-run` | 试算：完整核算但不落库 |
| POST | `/batches` | 建批：核算并整批写入 SQLite（201） |
| GET | `/batches/{batch_id}` | 批次详情：生效证据、核算明细、证据历史、换报尝试 |
| POST | `/batches/{batch_id}/replacement` | 整批换报；冲突返回 409 并按原证据出数 |

完整请求体见 `examples/api-requests.http`。核心载荷示例：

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
- 换报顺序不是全排列（缺号/多号/重号）：HTTP 409，登记尝试并退回。
