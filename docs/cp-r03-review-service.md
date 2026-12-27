# CP-R03 本地合同审阅服务

仅用于单用户、本机、英文纯文本的合成演示。没有认证或多租户隔离。合同明文保存在本地开发卷，勿提交真实合同，勿对公网开放。所有任务标记 `judge_mode=mock`，无模型配置、付费请求或 CUAD 依赖。

## 启动

从项目根目录执行，使用 Python 3.12、uv 和 Docker Compose v2 以上。若使用本次创建的独立 Colima，先在本终端执行 `export DOCKER_CONTEXT=colima-clauseproof-r03`。其他机器可使用其本地 Docker。Compose 显式跳过项目的 .env。

```bash
uv sync --locked
mkdir -p .cache
if [ ! -f .cache/clauseproof-r03.pgpass ]; then
  (umask 077 && uv run python -c 'import secrets; print(secrets.token_hex(24))' > .cache/clauseproof-r03.pgpass)
fi
export CP_PG_PASSWORD="$(cat .cache/clauseproof-r03.pgpass)"
docker compose --env-file /dev/null up -d --wait db
uv run alembic upgrade head
uv run alembic current
uv run uvicorn clauseproof.service.api:create_app --factory --host 127.0.0.1 --port 8030
```

开发库固定在 127.0.0.1:55431。新库和已有库均使用 upgrade head，保留本地密码文件和开发卷配对，不要随意清除。打开 [Swagger](http://127.0.0.1:8030/docs) 或 [OpenAPI](http://127.0.0.1:8030/openapi.json)。数据库或必要表不可用时健康检查返回 503。

在第二个终端进入项目根目录，启动独立轮询进程。也可在提交后追加 `--once` 单次处理。

```bash
export CP_PG_PASSWORD="$(cat .cache/clauseproof-r03.pgpass)"
uv run python -m clauseproof.service.worker --owner demo-1 --lease 30 --attempts 3
```

## HTTP 演示

在第三个终端运行。演示文本前有两个空格，字符偏移使用 Python 左闭右开区间。默认 FakeJudge 只识别示例中的预设管辖法律句，责任上限恒为 uncertain，其余条款用固定合成判定。失败和混合无效引用通过测试依赖注入，HTTP 请求无法设置。

```bash
base=http://127.0.0.1:8030
jobs=$base/api/v1/review-jobs
curl -sS "$base/health"
demo_submit() {
  curl -sS -X POST "$jobs" -H "Idempotency-Key: $1" -H 'Content-Type: application/json' \
    -d '{"title":"Synthetic license","contract_text":"  This agreement is governed by the laws of California.","max_reviews":'"$2"'}'
}
id=$(demo_submit demo-a 2 | uv run python -c 'import json,sys;print(json.load(sys.stdin)["job_id"])')
curl -sS "$jobs/$id"
curl -sS "$jobs/$id/results"
demo_submit demo-a 2
demo_submit demo-a 0
short=$(demo_submit demo-b 0 | uv run python -c 'import json,sys;print(json.load(sys.stdin)["job_id"])')
curl -sS "$jobs/$short/results"
```

提交返回 202、Location 和 Idempotency-Replayed。相同键相同参数返回原任务，改变预算返回 409。新键独立创建。标题 1–200 字符，正文 1–100000 字符，均保留原文，拒绝纯空白和 NUL。Key 必填且非空白，上限 128。名额为 0–6 的严格整数。未知字段或输入错误返回 422。正文上限只是演示限制。

任务不存在返回 404，尚未结束时结果接口返回 409，稍后重复 GET。首例强制 1、额外 1、自动 4。第二例缺口 1，所有最终路由为空。initial_route 是零阈值证据判定，review_route 是最终分配。PLANNED 仅表示计划生成，人工尚未完成复核。

## 事务与恢复

1. review_jobs 以 UUID 标识任务。幂等键有唯一约束，摘要基于排序键的 JSON，覆盖标题、原始正文及名额。INSERT ON CONFLICT DO NOTHING 后核对摘要。主任务与六条 PENDING 同事务提交。review_items 的复合主键为 (job_id, clause)，外键指向主任务。进度用单条 JOIN 读取一致快照。
2. QUEUED 或租约过期的 RUNNING 按创建时间和 UUID 排序，以 FOR UPDATE SKIP LOCKED 锁住一个任务。正常认领递增版本及尝试次数，使用数据库 clock_timestamp() 设置到期时间并提交。不同 Worker 要使用相同的尝试上限。
3. 条款调用前续租并释放连接。每次保存、续租、失败和规划均先锁主行，在同一事务核对 RUNNING、owner、版本和数据库时间。单次调用超时会丢弃过期返回值。没有独立心跳。仅 PENDING 可写。SUCCEEDED 和预期模型 FAILED 均可复用。预期失败强制人工，意外执行异常进入任务 FAILED。
4. 六条齐全后，服务把结构化结果临时适配成 Record，使用原有 locate、route.decide 和 CP-R02 CONFIDENCE 策略，seed 42。服务标识不写入实验文件。所有最终路由、摘要、终态及租约清理一次提交。强制超过预算时进入 BUDGET_INFEASIBLE，仅保留复核需求和缺口。
5. 进程失联后由轮询 Worker 接手。最后一次尝试过期时，在同一锁内建立仅清理用的新版本，不增加模型尝试。已齐全则只规划，有未完成项则 FAILED / ATTEMPTS_EXHAUSTED。终态不再认领。没有 Worker 运行时不会主动回收租约。调用后落库前崩溃可能重复调用，不保证 exactly-once。

## 验证与停止

在已导出 CP_PG_PASSWORD 的终端执行。普通测试无需数据库。集成测试缺少测试服务会失败，使用独立的 55432 测试容器和逐例新建的随机 schema。降级仅允许在专用测试库的测试 schema。CUAD 测试另需已有本地数据。

```bash
make check
docker compose --env-file /dev/null --profile test up -d --wait testdb
uv run python -m pytest -m integration tests/test_service_pg.py -vs
uv run python -m pytest -m slow tests/test_dataset.py::test_real_cuad_end_to_end -ra
```

先在 API 和 Worker 终端分别 Ctrl+C，再运行下列命令，仅停止本项目容器。开发卷保留，测试实例为临时存储。

```bash
docker compose --env-file /dev/null --profile test stop db testdb
```

现阶段没有人工最终修正闭环、生产用户、线上吞吐量或真实法律审阅效果数据。FakeJudge 的合成置信度不代表模型效果。
