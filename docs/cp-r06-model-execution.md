# CP-R06 离线模型协议与异步调用

## 在工作台复验

仅使用合成合同。需要 Python 3.12、锁定依赖、Node、项目 Playwright 对应的 Chromium 和本地 PostgreSQL 16。按 [README 第二层](../README.md#运行三个后端可靠性案例) 启动并保持专属测试容器运行，使用已配置的测试密码环境变量 CP_PG_PASSWORD。只使用 127.0.0.1 的 55432 和 clauseproof_test。不要在开发库运行这些用例。先停用旧版 Worker，避免旧版进程绕过新增的领取条件。

在项目根目录运行以下测试入口。它会创建随机 cp_test_ schema、迁移至当前仓库 head `r07_controlled`（本阶段原版本为 `r06_model_execution`），在 8015 启动本地 API 和独立 Worker。Ctrl+C 时停止子进程，仅移除本次 schema。

```sh
export CP_JUDGE_MODE=simulated CP_SIM_CALL_LIMIT=6 CP_SIM_SCENARIO=failure
uv run python frontend/e2e/serve.py
```

另开终端运行工作台。

```sh
cd frontend
npm ci
CP_TEST_PROXY=1 npm run dev -- --port 5175
```

访问 http://127.0.0.1:5175，选择「演示预算不足」并创建任务。适用法律可以定位原文，责任上限模拟 HTTP 503。将新总名额设为 1，追加后选择责任上限，按合成合同第 3 条选中原文，添加证据、填写说明并纠正。完成报告会显示 6 个已占名额、已知模拟输入 500、输出 100、未知 1 项。调整人工预算和复核均不重跑模型。

关闭手动 Vite 后，在 frontend 目录可执行以下浏览器测试。Playwright 自行管理 Vite。默认演示可在两个终端均改用 CP_JUDGE_MODE=mock 后重启测试入口。

```sh
CP_R05_E2E=1 CP_JUDGE_MODE=simulated CP_SIM_SCENARIO=failure npm run test:e2e
```

测试服务默认 mock。simulated 默认 normal，责任上限返回模糊判定。failure 只让这一条返回 503。CP_SIM_CALL_LIMIT 由服务端指定 0–6，默认 6。其他失败、缺失用量、混合和无效引用等由测试注入确定性协议夹具。API 不接受模式、额度、供应商或重试配置。工作台中的「本地离线」表示服务范围，新建页标当前服务模式，历史工作台和报告使用任务自己的身份。

## 执行身份与发送边界

- 业务幂等摘要仍只取标题、合同原文、人工预算。复用键时校验业务摘要并返回原任务。配置变更不会改变旧任务。review_jobs.execution 用 JSONB 保存模式、模型、协议、调用上限、配置版本和模板摘要，数据库触发器拒绝更改。历史默认值与 mock Worker 一致。
- 配置版本包含模拟规则版本、协议参数、场景、额度与无重试策略。Prompt 模板摘要覆盖全部六类模板，每项单独保存实际 system 与 user 的摘要。调整模拟规则时需要递增版本。Worker 在排序、LIMIT 与 SKIP LOCKED 前按完整身份筛选。缺少兼容 Worker 的任务保持排队或等待过期接管。比对任务和 /health 的 execution，启动匹配配置的 Worker。健康端点仅反映 API 和数据库，不能证明有在线 Worker。
- 复用 review_items 的任务与条款联合主键。发送前锁任务，按数据库时钟检查有效租约、持有者、claim_version、执行身份和原文。只允许 PENDING 且 NONE。逐行统计非空 call_id 占用量，未超限时写入唯一调用 ID、申请版本、时间和 Prompt 摘要。提交成功后才离开事务执行一次 MockTransport。模型等待期间没有持有会话或行锁。
- 复用 build_prompt、OpenAIBackend.request/parse、LLMJudge 和原文定位逻辑。OfflineClient 只接受显式 HTTPX MockTransport，直接在内存中处理指向 .invalid 的请求。无网络客户端、凭据加载、重试、磁盘缓存或价格表。历史实验 CLI 保持原行为。
- 保存时再次锁任务并核对身份、版本、租约、条款、调用 ID、申请版本、查询 ID 和 Prompt 摘要。判定、错误和用量一次提交。数据库异常回滚并由原 Worker 主循环处理，不记作模型成功或普通模型异常。

## 恢复行为

| 现场 | 后续处理 |
|---|---|
| 申请事务回滚 | NONE，无占用，可重新申请 |
| 已提交 RESERVED，发送前崩溃、等待中失租、结果事务回滚 | 新 claim 将旧记录改为 UNKNOWN，保留占用，禁止重发 |
| 合法协议响应 | RESPONSE，业务解析失败仍保留合法用量，条款记失败 |
| HTTP 错误、超时、连接错误、非法协议 | ERROR，稳定分类，不记录底层异常或响应 |
| 额度耗尽 | SKIPPED，CALL_LIMIT，不占用 |
| 模拟任务尝试耗尽 | 已申请未完成转 UNKNOWN，剩余未申请转 SKIPPED，进入预算规划 |
| 默认 mock | NONE，无协议发送，沿用原尝试上限处理 |

每条款申请时刷新有限租约，默认 30 秒。历史客户端 180 秒超时不用于本路径。没有持续续租线程，迟到结果被丢弃。应用层发送至多一次，可能牺牲尚未发出的一次机会或一份有效响应。没有外部 exactly-once 保证。恢复需要兼容 Worker 继续运行。

证据路由与严格人工名额沿用 R01/R02。失败、混合证据、无效证据、模糊和未知结果不可自动放行。强制量超出人工预算时保留 BUDGET_INFEASIBLE，通过 R04 一次追加后复核。模型调用名额与人工名额独立。

## 用量与复验

reserved 统计持久化资格，responses 统计已保存的合法协议响应。实际 MockTransport 发送次数仅由实验探针统计。known_input 和 known_output 只加总同时为非负 32 位整数的计数，布尔值、负数、缺字段或无有效响应时，两项均为空，unknown 增加。未取得资格与 mock 不计 unknown。每次正常夹具返回合成 100/20 Token。费用为零，无实际模型性能、准确率或价格推断。

在根目录执行下列命令，测试仍使用专用库与随机 schema。实验目录须为空，每个命名实验写入一份 JSON，重复运行请换新目录。

```sh
make check
uv run python -m pytest -m slow tests/test_dataset.py::test_real_cuad_end_to_end -ra
export CP_R06_EVIDENCE="$(mktemp -d)"
uv run python -m pytest -m integration -vv -s tests/test_service_pg.py tests/test_resolution_pg.py tests/test_execution_pg.py
```

新迁移从 r04_human_review 升级，历史任务、人工记录和已完成报告保留。降级只允许专用测试库的隔离 schema，且拒绝包含模拟任务的库。降级会移除新增执行身份和审计字段。
