#!/usr/bin/env bash
# 复原 API 关键流程自动演示/核对脚本。
# 用法：
#   1) 先启动服务：docker compose up --build   （或本地 uvicorn app.main:app --port 8000）
#   2) bash examples/restore-demo.sh
# 可用 BASE=http://127.0.0.1:8000 覆盖服务地址。
# 脚本使用带时间戳的卷号，可对同一个运行中的服务反复执行。
set -u

BASE="${BASE:-http://127.0.0.1:8000}"
TAG="$(date +%m%d%H%M%S)"
PASS=0; FAIL=0

ok()   { printf '  \033[32mPASS\033[0m %s\n' "$1"; PASS=$((PASS+1)); }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$1"; FAIL=$((FAIL+1)); }

# req METHOD PATH BODY -> 输出 "HTTP_STATUS<TAB>BODY"
req() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -s -w '\n__HTTP__%{http_code}' -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$body"
  else
    curl -s -w '\n__HTTP__%{http_code}' -X "$method" "$BASE$path"
  fi
}
# 把 req 结果拆成状态码与 JSON
split_resp() {
  local raw="$1"
  STATUS="$(printf '%s' "$raw" | sed -n 's/^__HTTP__//p' | tail -1)"
  BODY="$(printf '%s' "$raw" | sed '/^__HTTP__/d')"
}

create_batch() {  # $1 = JSON 载荷，回显 batch_id
  local raw bid
  raw="$(req POST /batches "$1")"
  split_resp "$raw"
  bid="$(printf '%s' "$BODY" | jq -r '.batch_id // empty')"
  if [ -z "$bid" ]; then
    echo "片段建批失败: $BODY" >&2
    return 1
  fi
  echo "$bid"
}

echo "== 健康检查 =="
h="$(req GET /health)"; split_resp "$h"
[ "$STATUS" = "200" ] && [ "$(printf '%s' "$BODY" | jq -r .status)" = "ok" ] \
  && ok "GET /health 200" || bad "health: $STATUS $BODY"

echo "== 准备三段片段（各自 POST /batches 单独入库） =="
F1="$(create_batch '{
  "screen_size": 2, "branch_doc_ids": ["A"],
  "queries": [
    {"query_id": "f1-q1", "candidates": [{"doc_id":"A","score":9},{"doc_id":"C","score":5}]},
    {"query_id": "f1-q2", "candidates": [{"doc_id":"A","score":8},{"doc_id":"B","score":7},{"doc_id":"C","score":3}]},
    {"query_id": "f1-q3", "candidates": [{"doc_id":"B","score":6},{"doc_id":"C","score":6},{"doc_id":"D","score":2}]}
  ]}')" && ok "F1 片段批号=$F1"
F2="$(create_batch '{
  "screen_size": 2, "branch_doc_ids": ["B"],
  "queries": [
    {"query_id": "f2-q1", "candidates": [{"doc_id":"C","score":6},{"doc_id":"B","score":6},{"doc_id":"D","score":2}]},
    {"query_id": "f2-q2", "candidates": [{"doc_id":"A","score":4},{"doc_id":"D","score":10}]},
    {"query_id": "f2-q3", "candidates": [{"doc_id":"D","score":2},{"doc_id":"C","score":2},{"doc_id":"E","score":1}]},
    {"query_id": "f2-q4", "candidates": [{"doc_id":"A","score":1},{"doc_id":"B","score":1}]}
  ]}')" && ok "F2 片段批号=$F2"
F3="$(create_batch '{
  "screen_size": 2, "branch_doc_ids": ["B"],
  "queries": [
    {"query_id": "f3-q1", "candidates": [{"doc_id":"A","score":1},{"doc_id":"B","score":1}]},
    {"query_id": "f3-q2", "candidates": [{"doc_id":"D","score":8},{"doc_id":"E","score":8},{"doc_id":"F","score":3}]},
    {"query_id": "f3-q3", "candidates": [{"doc_id":"B","score":5},{"doc_id":"C","score":5},{"doc_id":"A","score":0}]}
  ]}')" && ok "F3 片段批号=$F3"

VOL="VOL-DEMO-$TAG"
HAPPY_BODY="$(jq -n \
  --arg v "$VOL" --arg f1 "$F1" --arg f2 "$F2" --arg f3 "$F3" \
  '{volume_no:$v, total_lines:8, screen_size:2, branch_doc_ids:["A","B"],
    fragments:[
      {batch_id:$f1, possible_starts:[1,2]},
      {batch_id:$f2, possible_starts:[2,3,4]},
      {batch_id:$f3, possible_starts:[5,6,7]}]}')"

echo "== 1) 复原成功（首次应 201） =="
raw="$(req POST /volumes/restore "$HAPPY_BODY")"; split_resp "$raw"
[ "$STATUS" = "201" ] && ok "首次复原 HTTP 201（实际 $STATUS）" || bad "首次复原状态 $STATUS: $BODY"
BATCH1="$(printf '%s' "$BODY" | jq -r '.batch_id // empty')"
[ -n "$BATCH1" ] && ok "返回核算批号 batch_id=$BATCH1" || bad "响应缺少 batch_id: $BODY"
QC="$(printf '%s' "$BODY" | jq -r '.query_count')"
[ "$QC" = "8" ] && ok "整卷 8 行全部编查询号（query_count=8）" || bad "query_count=$QC"
PLACEMENTS="$(printf '%s' "$BODY" | jq -c '.assembly.placements | map({(.fragment_batch_id): .start_line}) | add')"
[ "$PLACEMENTS" = "{\"$F1\":1,\"$F2\":3,\"$F3\":6}" ] \
  && ok "选定起行正确 F1@1 F2@3 F3@6（$PLACEMENTS）" \
  || bad "起行拼法不符: $PLACEMENTS"
LINE2="$(printf '%s' "$BODY" | jq -c '.assembly.line_log[1].candidates')"
[ "$LINE2" = '[{"doc_id":"A","score":8},{"doc_id":"B","score":7},{"doc_id":"C","score":3}]' ] \
  && ok "第 2 行内容正确" || bad "第2行内容异常: $LINE2"
MINH="$(printf '%s' "$BODY" | jq -r '.min.hit_count')"; MAXH="$(printf '%s' "$BODY" | jq -r '.max.hit_count')"
[ "$MINH" != "null" ] && [ "$MAXH" != "null" ] && [ "$MINH" -le "$MAXH" ] \
  && ok "沿用原建批规则核算 min=$MINH max=$MAXH" || bad "核算结果异常: $MINH/$MAXH"

echo "== 2) 同卷同材料重送 -> 200 同一批号（幂等） =="
raw="$(req POST /volumes/restore "$HAPPY_BODY")"; split_resp "$raw"
BATCH2="$(printf '%s' "$BODY" | jq -r '.batch_id // empty')"
REPLAY="$(printf '%s' "$BODY" | jq -r '.idempotent_replay // false')"
[ "$STATUS" = "200" ] && [ "$REPLAY" = "true" ] && [ "$BATCH2" = "$BATCH1" ] \
  && ok "重放返回同一批号 $BATCH2（HTTP $STATUS, replay=$REPLAY）" \
  || bad "幂等重放异常 status=$STATUS replay=$REPLAY b1=$BATCH1 b2=$BATCH2"

echo "== 3) 别名路径 POST /restore 同样幂等 =="
raw="$(req POST /restore "$HAPPY_BODY")"; split_resp "$raw"
BATCH3="$(printf '%s' "$BODY" | jq -r '.batch_id // empty')"
[ "$STATUS" = "200" ] && [ "$BATCH3" = "$BATCH1" ] && ok "别名 /restore 返回同一批号" \
  || bad "别名路径异常 status=$STATUS batch=$BATCH3"

echo "== 4) GET /volumes/$VOL 卷号-批号链接 =="
raw="$(req GET "/volumes/$VOL")"; split_resp "$raw"
LINK_B="$(printf '%s' "$BODY" | jq -r '.batch_id // empty')"
[ "$STATUS" = "200" ] && [ "$LINK_B" = "$BATCH1" ] && ok "卷记录链接到批次 $LINK_B" \
  || bad "卷读回异常 $STATUS $BODY"

echo "== 5) 同卷改报材料（screen_size 2->3）-> 409 退回 =="
CHANGED="$(printf '%s' "$HAPPY_BODY" | jq '.screen_size=3')"
raw="$(req POST /volumes/restore "$CHANGED")"; split_resp "$raw"
CODE="$(printf '%s' "$BODY" | jq -r '.code // empty')"
EXIST="$(printf '%s' "$BODY" | jq -r '.existing_batch_id // empty')"
[ "$STATUS" = "409" ] && [ "$CODE" = "volume_material_conflict" ] && [ "$EXIST" = "$BATCH1" ] \
  && ok "改材料被 409 退回并指向原批次 $EXIST" \
  || bad "材料冲突异常 status=$STATUS code=$CODE exist=$EXIST"

echo "== 6) 重叠行分数冲突 -> 409 no_complete_assembly =="
CF1="$(create_batch '{
  "screen_size": 1, "branch_doc_ids": ["X"],
  "queries": [{"candidates": [{"doc_id":"X","score":1}]},
              {"candidates": [{"doc_id":"Y","score":2}]}]}')"
CF2="$(create_batch '{
  "screen_size": 1, "branch_doc_ids": ["Y"],
  "queries": [{"candidates": [{"doc_id":"Y","score":9}]},
              {"candidates": [{"doc_id":"Z","score":3}]}]}')"
CONFLICT_BODY="$(jq -n --arg v "VOL-CONF-$TAG" --arg c1 "$CF1" --arg c2 "$CF2" \
  '{volume_no:$v, total_lines:3, screen_size:1, branch_doc_ids:["Y"],
    fragments:[{batch_id:$c1,possible_starts:[1]},{batch_id:$c2,possible_starts:[2]}]}')"
raw="$(req POST /volumes/restore "$CONFLICT_BODY")"; split_resp "$raw"
CODE="$(printf '%s' "$BODY" | jq -r '.code // empty')"
HAS_CONF="$(printf '%s' "$BODY" | jq -r '.diagnostics.overlap_conflicts[0].volume_line // empty')"
[ "$STATUS" = "409" ] && [ "$CODE" = "no_complete_assembly" ] && [ "$HAS_CONF" = "2" ] \
  && ok "重叠冲突 409，诊断定位第 2 行（code=$CODE）" \
  || bad "冲突退回异常 status=$STATUS code=$CODE $BODY"

echo "== 7) 两种完整拼法得到不同日志 -> 409 ambiguous_log =="
AM1="$(create_batch '{
  "screen_size": 1, "branch_doc_ids": ["A"],
  "queries": [{"candidates": [{"doc_id":"A","score":1}]},
              {"candidates": [{"doc_id":"B","score":2}]}]}')"
AM2="$(create_batch '{
  "screen_size": 1, "branch_doc_ids": ["B"],
  "queries": [{"candidates": [{"doc_id":"B","score":2}]},
              {"candidates": [{"doc_id":"A","score":1}]}]}')"
AMBIG_BODY="$(jq -n --arg v "VOL-AMB-$TAG" --arg a1 "$AM1" --arg a2 "$AM2" \
  '{volume_no:$v, total_lines:3, screen_size:1, branch_doc_ids:["A","B"],
    fragments:[{batch_id:$a1,possible_starts:[1,2]},{batch_id:$a2,possible_starts:[1,2]}]}')"
raw="$(req POST /volumes/restore "$AMBIG_BODY")"; split_resp "$raw"
CODE="$(printf '%s' "$BODY" | jq -r '.code // empty')"
DIFFS="$(printf '%s' "$BODY" | jq -r '.diagnostics.differing_lines | length // 0')"
[ "$STATUS" = "409" ] && [ "$CODE" = "ambiguous_log" ] && [ "$DIFFS" -ge 1 ] \
  && ok "歧义 409 并给出 $DIFFS 个差异行与两套候选日志" \
  || bad "歧义退回异常 status=$STATUS code=$CODE diffs=$DIFFS $BODY"

echo "== 8) 同构拼法但日志相同（重复内容行）-> 201 且 3 条查询都核算 =="
K1="$(create_batch '{
  "screen_size": 1, "branch_doc_ids": ["A"],
  "queries": [{"candidates": [{"doc_id":"A","score":5}]},
              {"candidates": [{"doc_id":"A","score":5}]}]}')"
K2="$(create_batch '{
  "screen_size": 1, "branch_doc_ids": ["A"],
  "queries": [{"candidates": [{"doc_id":"A","score":5}]},
              {"candidates": [{"doc_id":"A","score":5}]}]}')"
SAME_BODY="$(jq -n --arg v "VOL-SAME-$TAG" --arg k1 "$K1" --arg k2 "$K2" \
  '{volume_no:$v, total_lines:3, screen_size:1, branch_doc_ids:["A"],
    fragments:[{batch_id:$k1,possible_starts:[1,2]},{batch_id:$k2,possible_starts:[1,2]}]}')"
raw="$(req POST /volumes/restore "$SAME_BODY")"; split_resp "$raw"
QC="$(printf '%s' "$BODY" | jq -r '.query_count // 0')"
HIT="$(printf '%s' "$BODY" | jq -r '.max.hit_count // -1')"
[ "$STATUS" = "201" ] && [ "$QC" = "3" ] && [ "$HIT" = "3" ] \
  && ok "相同内容两行仍各算查询：query_count=3, max_hits=3" \
  || bad "同日志拼法异常 status=$STATUS qc=$QC hit=$HIT $BODY"

echo "== 9) 入参上限/未知批号 -> 422 / 404 =="
raw="$(req POST /volumes/restore '{"volume_no":"V-BAD","total_lines":51,"screen_size":1,"branch_doc_ids":["A"],"fragments":[{"batch_id":"x","possible_starts":[1]}]}')"; split_resp "$raw"
[ "$STATUS" = "422" ] && ok "total_lines=51 -> 422" || bad "51 行状态 $STATUS"
NINE_FRAGS="$(jq -n '{volume_no:"V-BAD2",total_lines:10,screen_size:1,branch_doc_ids:["A"],fragments:[range(9) as $i | {batch_id:("f"+($i|tostring)),possible_starts:[1]}]}')"
raw="$(req POST /volumes/restore "$NINE_FRAGS")"; split_resp "$raw"
[ "$STATUS" = "422" ] && ok "9 个片段 -> 422" || bad "9 片段状态 $STATUS"
NINE_STARTS="$(jq -n '{volume_no:"V-BAD4",total_lines:10,screen_size:1,branch_doc_ids:["A"],fragments:[{batch_id:"f",possible_starts:[1,2,3,4,5,6,7,8,9]}]}')"
raw="$(req POST /volumes/restore "$NINE_STARTS")"; split_resp "$raw"
[ "$STATUS" = "422" ] && ok "每片 9 个起行 -> 422" || bad "9 起行状态 $STATUS"
raw="$(req POST /volumes/restore '{"volume_no":"V-BAD3","total_lines":3,"screen_size":1,"branch_doc_ids":["A"],"fragments":[{"batch_id":"nope","possible_starts":[1]}]}')"; split_resp "$raw"
[ "$STATUS" = "404" ] && ok "未知片段批号 -> 404" || bad "未知批号状态 $STATUS"

echo
echo "==== 结果：PASS=$PASS FAIL=$FAIL ===="
[ "$FAIL" -eq 0 ]
