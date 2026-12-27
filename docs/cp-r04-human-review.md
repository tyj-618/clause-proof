# CP-R04 人工复核与最终报告

本地单用户 Mock 演示，沿用 [CP-R03 启动指南](cp-r03-review-service.md) 的 PostgreSQL、API 和独立 Worker。服务没有身份认证，工作区会返回合同原文，请只用合成文本并保持本机绑定。CP-R03 的“尚无人工最终修正闭环”仅描述上一阶段。

## 迁移与复现

应用与 Worker 使用同一版本，先停进程再升级。已有 r03_jobs 数据或空库均可通过 uv run alembic upgrade head 升级至 r04_human_review。该命令面向开发环境。本轮测试只在专用测试库内迁移，无需先升级开发库。新开发库和已有开发卷的密码管理遵循 CP-R03 说明。

外审机器在源码根目录可独立运行以下命令。使用全新的专属测试容器和未占用的本地端口 55432，需有 Docker、Python 3.12 和 uv。若复用本机原有测试服务，请先按 CP-R03 指南导出原有专用密码，省略临时密码生成。请使用专用 Docker 上下文。

```bash
uv sync --locked
export CP_PG_PASSWORD="$(uv run python -c 'import secrets; print(secrets.token_hex(24))')"
docker compose --env-file /dev/null --profile test up -d --no-deps --wait testdb
uv run python -m pytest tests/test_resolution.py
uv run python -m pytest -m integration tests/test_service_pg.py tests/test_resolution_pg.py -vs
docker compose --env-file /dev/null --profile test stop testdb
```

测试在 clauseproof_test 下逐例创建 cp_test_ 随机 schema，清理限本次 schema。降级只允许在该测试范围执行。降级会丢弃人工决定、操作回执、预算调整与复核版本，并将追加过预算的任务恢复为原始不可行计划。生产数据不可用于降级测试。

## HTTP 演示

按 CP-R03 说明启动已升级的本地服务和 Worker。下列请求创建一个合成任务，取得任务地址和机器证据。若仍为 NOT_READY，等待 Worker 完成后重复 GET。

```bash
root=http://127.0.0.1:8030/api/v1/review-jobs
post_review() {
  curl -sS -H 'Content-Type: application/json' -H "Idempotency-Key: $2" -d "$3" "$1"
}
id=$(post_review "$root" r04-demo '{"title":"Example","contract_text":"Cap is 100.","max_reviews":2}' |
  uv run python -c 'import json,sys;print(json.load(sys.stdin)["job_id"])')
job="$root/$id"
curl -sS "$job/review"
post_review "$job/items/ANTI_ASSIGNMENT/resolution" confirm-a '{"expected_version":0,"action":"CONFIRM"}'
post_review "$job/items/CAP_ON_LIABILITY/resolution" correct-b '{"expected_version":1,"action":"CORRECT","present":"PRESENT","evidence":[{"start":0,"end":11,"quote":"Cap is 100."}],"note":"Explicit cap in synthetic text"}'
curl -sS "$job/final-report"
```

若需演示预算不足，使用新建任务键并将 max_reviews 改为 0。等待 BUDGET_REQUIRED 后执行以下请求，其中 job 指向新任务。再以版本 1 和 2 提交两条决定。

```bash
post_review "$job/budget-adjustments" increase '{"expected_version":0,"max_reviews":2}'
```

## 读写约定

- GET review 返回工作区的 contract_text、条款机器结果、当前版本、权限提示与已有决定。普通进度使用单条投影和聚合查询，不选择正文和 judgment。results 保留机器视图，max_reviews 始终为原始预算，effective_max_reviews 显示生效预算。
- QUEUED、RUNNING 对应 NOT_READY，FAILED 对应 UNAVAILABLE，BUDGET_INFEASIBLE 对应 BUDGET_REQUIRED，此时没有可执行人工清单。PLANNED 还有人工项时为 PENDING_REVIEW。全部处理或合法零人工时为 COMPLETED。GET final-report 只在完整完成时返回六条，缺条款、路线或统计不一致返回 409。读工作区和报告期间持有父任务 FOR SHARE 锁，避免拼接不同版本。
- POST budget-adjustments 只允许从不可行状态一次提高至至少强制数且不超过 6。锁内复用已保存结果和 CP-R02 CONFIDENCE、seed 42，原创建参数、摘要、机器结果和 claim_version 不变。无 Judge 调用。成功后仍由人工处理，无需 Worker 重跑。
- POST items/{clause}/resolution 使用条款枚举名。CONFIRM 只接受明确且证据完整的人工项，仅提交 action、expected_version。CORRECT 需提供 PRESENT 或 ABSENT 及 1–2000 字符非空白说明。PRESENT 提交 1–10 条不重复区间，每条 quote 1–4000 字符，ABSENT 不带引用。禁止 NUL、非法 Unicode、未知字段和非严格整数。
- 人工引用必须逐字符等于原文 [start,end)，索引按 Python Unicode 码点计算。浏览器 JavaScript 采用 UTF-16 码元，遇到 emoji 等补充平面字符时客户端需先换算。机器 normalized 引用分别显示 quote 和 original_text，人工引用不做归一化。
- 两个写接口共享 (job_id, Idempotency-Key) 键空间。任务创建使用独立键空间。事务先锁父任务 FOR UPDATE，优先比较回执摘要，再校验版本和状态。摘要覆盖动作、目标条款、expected_version 与经结构校验的业务内容。成功回执保存在 review_operations，按不可变字段还原。首次及重放均为 200，Idempotency-Replayed 为 false 或 true。即使版本变化也可用原参数重试。冲突返回 409，刷新工作区后以新版本和新键继续。输入错误 422，未知任务 404，数据库错误 503。失败不会占用键。
- 复核版本由 0 起，每个成功操作递增一次。操作表以任务和键为主键，任务与版本、任务与条款分别唯一。预算动作限制在版本 1，条款动作通过复合外键关联原有条款。版本、路由、摘要和回执同事务提交。没有撤销、二次审批或操作者认证。
- 最终来源为 AUTO、HUMAN_CONFIRMED、HUMAN_CORRECTED。机器置信度只属于原判定，纠正次数不等于模型错误数。无 gold 或准确率。报告按当前规则动态校验和生成，未冻结历史策略版本。共享锁和任务级版本会串行化同任务写入，本轮未测生产吞吐量。
