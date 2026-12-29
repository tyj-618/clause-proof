# ClauseProof

ClauseProof 是一个英文合同审阅工作台。它把六类条款的判定指回合同原文，在有限的人工名额内分配复核任务，并保留从机器判定到人工纠正的记录。

![本地 Mock 工作台，左侧为六类条款，中间高亮适用法律原文，右侧为引用及位置](docs/assets/machine-evidence.png)

*合成软件许可合同 · 本地 Mock。点击「定位原文」，可对照第 4 节和机器引用的字符区间 `[621, 674)`。*

## 两个复核名额，应该先看哪两条？

这份示例合同有六个问题。除了适用法律，还要核对禁止转让、责任上限、无限责任、任意终止权和终止续约通知期。

- **先处理无法自动放行的条款。** 第 3 节有责任限制，但模拟判定为「无法确定」。它必须交给人看。调用失败、空白引用、部分或全部引用无效也会触发强制复核。
- **再分配剩余名额。** 在剩余五条候选中，「禁止转让」的置信度最低（72%），得到第二个名额。若强制需求已经超出预算，系统显示缺口，等待追加名额，不会把多出来的任务自动放行。
- **保留纠正依据。** 审阅人可以确认判定，或选取原文并说明纠正理由。最终报告同时保留机器结果、最终结论和判定来源。

## 同样的复核预算，自动通过还剩多少错？

用历史 CLI 的 GLM-5.3 预测做**开发集离线重放**。50 份 CUAD 合同共 300 条查询，按合同五折划分。每折评估 60 条，人工预算 25%，共分配 75 条人工、225 条自动。三个策略都先保留 32 条强制复核，再排序选择 43 条。

| 剩余名额排序 | 自动错误数（种子 42） | 自动通过准确率 | 自动错误均值（种子 0–19） |
|---|---:|---:|---:|
| RANDOM 随机 | 16 | 92.89% | 15.00 |
| CONFIDENCE 低置信度优先 | 8 | 96.44% | 7.50 |
| SMOOTHED_RISK 分箱平滑风险 | 8 | 96.44% | 8.25 |

自动通过准确率为自动判对条数除以 225。固定种子下，置信度排序比随机排序少放过 8 条错误。五折复用了历史开发集，20 个排序种子仅衡量排序波动。**尚无独立报告集验证，也未测量真实人工准确率。** [查看逐折预算、不可行批次和方法限制](docs/experiments/cp-r02-budgeted-review.md)

## 从提交到最终报告

```mermaid
flowchart TD
    UI[Vue 3 工作台] -->|提交与轮询| API[FastAPI]
    API <-->|任务与结果| DB[(PostgreSQL)]
    DB -->|按执行身份领取| W[独立 Worker]
    W --> J[Mock 判定或协议模拟]
    J --> E[原文定位与证据校验]
    E --> P[强制复核与名额分配]
    P -->|保存条款和计划| DB
    UI -->|追加名额或提交决定| H[FastAPI 人工复核]
    H <-->|校验版本与保存回执| DB
    DB -->|读取已完成结果| R[FastAPI 最终报告]
    R --> UI
```

一次提交写入一个任务和六个条款项，API 返回 HTTP 202。Worker 独立轮询 PostgreSQL，完成判定与规划。工作台读取任务状态，复核完成后再请求只读报告。人工调整复用已保存的判定，不重跑模型。

## 快速复现

从 Git 克隆的仓库根目录开始，使用 Python 3.12 和 [uv](https://docs.astral.sh/uv/)。以下路径都无需模型密钥。首次安装 Python、软件包、容器镜像或浏览器可能访问公共下载站。历史数据另行准备。

想先看运行结果，可按需逐层准备环境。

| 入口 | 额外依赖 | 看到的结果 |
|---|---|---|
| [1. 检查执行锁](#先检查执行锁) | 无 | 六份请求的身份摘要和阻断原因 |
| [2. 后端故障演示](#运行三个后端可靠性案例) | PostgreSQL 16、Make | 并发幂等、租约回收、身份错配后的人工复核 |
| [3. 浏览器工作台](#体验工作台) | 测试库、Node 24、npm 11 | 选取证据、提交纠正、读取最终报告 |
| [单独复算历史预测](#复算历史预测) | CUAD v1 | 历史报告、定额规划和五折结果 |

### 先检查执行锁

无需数据库、Node 或 CUAD。保留 Git HEAD，默认测试包含版本识别。

```bash
uv sync --locked
uv run python -m clauseproof.service.controlled preflight
uv run python -m pytest -ra
```

预检用[虚构合同](fixtures/r07/lantern.txt)构造六份请求，输出 Prompt、参数和身份摘要。应看到 `authorized: false`、`NO_VERIFIED_BILLING_BOUND` 和 `NO_EXTERNAL_APPROVAL`。它没有执行推理，费用预估也不构成供应商账单上界。

### 运行三个后端可靠性案例

需要 Make 和独立 PostgreSQL 16。若已有本项目测试服务，确认目标为 `127.0.0.1:55432/clauseproof_test`、用户为 `clauseproof`，在当前终端导出对应的 `CP_PG_PASSWORD`，直接运行下方的 make 目标。

首次使用 Docker Compose v2 时，在专属 Docker 上下文确认 55432 空闲、没有同名容器，再在同一终端执行以下准备命令。测试容器使用临时存储，以下路径不启动持久化开发库。

```bash
export CP_PG_PASSWORD="$(uv run python -c 'import secrets; print(secrets.token_hex(24))')"
docker compose --env-file /dev/null --profile test up -d --no-deps --wait testdb
```

```bash
make demo-reliability
```

演示直接运行三个 PostgreSQL 集成测试，逐例创建并清理随机 schema。缺少密码、连接失败或断言不成立都会返回非零状态。

| 查看测试输出 | 可以核对的行为 |
|---|---|
| [并发提交](tests/test_service_pg.py) | 12 个同键请求均返回 202，只有一个任务。同键更改请求体返回 409。 |
| [发送前失权](tests/test_controlled_pg.py) | 提交发送标记后由独立事务回收任务。旧 Worker 恢复后发送 0 次，迟到写入被拒，保留 103256 微元。 |
| [第三次模型身份错配](tests/test_controlled_pg.py) | MockTransport 发送 3 次后停止，重启新增 0 次。已估算 2240、保留 103440、剩余 894320 微元。5 条人工复核后，调用、用量和费用记录保持不变。 |

后两例使用受控协议的内存替身，金额均为合成预算。可继续执行 `uv run python -m pytest -m integration -ra` 运行完整集成测试。保留测试服务和当前终端供下一步使用。

### 体验工作台

需要 Node 24、npm 11 和第 2 步准备的测试库。确保 8015 和 5175 空闲。第一个终端在仓库根目录启动测试 API 和独立 Worker，等待 8015 就绪。启动器会在随机 schema 上迁移到仓库 head，并用 MockTransport 预置一条隔离测试记录。

```bash
CP_JUDGE_MODE=mock uv run python frontend/e2e/serve.py
```

第二个终端从根目录启动前端，不需要数据库密码。

```bash
cd frontend
npm ci
CP_TEST_PROXY=1 npm run dev -- --port 5175
```

打开 [本机工作台](http://127.0.0.1:5175/)，按以下顺序复现三张截图。

1. 点「加载示例合同」，保留两个名额并创建任务。选择「适用法律」，定位第 4 节的 California 引用。
2. 确认「禁止转让」的机器判定并保存。选择「责任上限」，将判定改为「存在」。选中第 3 节从 *The total liability* 到 *twelve months.* 的完整句子，点「添加证据」，填写复核说明。

![人工复核责任上限，绿色高亮显示第 3 节所选原文及右侧纠正依据](docs/assets/human-correction.png)

3. 提交复核并确认保存。打开最终报告，刷新后应仍有六条结果，其中四条自动通过、一条人工确认、一条人工纠正。点条款名可以返回原文。

![最终报告保留六组机器结果、判定来源、适用法律和人工纠正的责任上限证据](docs/assets/final-report.png)

还可另建任务，点「演示预算不足」从 0 个名额开始，再把总名额调到 2。详见[操作与浏览器测试](docs/cp-r05-review-workbench.md)和[模拟 HTTP 503 故障](docs/cp-r06-model-execution.md)。

手动演示结束后先在第二个终端按 Ctrl+C 关闭 Vite。如需浏览器回归，在该终端的 `frontend/` 下运行 `npx playwright install chromium --only-shell`，再运行 `CP_R05_E2E=1 npm run test:e2e`。测试会自行管理 Vite。最后在第一个终端按 Ctrl+C，等 API、Worker 和随机 schema 清理完毕。仅当测试容器由你启动时，才在根目录执行以下命令。

```bash
docker compose --env-file /dev/null --profile test stop testdb
unset CP_PG_PASSWORD
```

再次演示时，`stop` 会保留已停止的容器。仅当确认同名容器是自己在当前 Compose 项目中创建、可重建的临时 `testdb`，且 55432 空闲时，才可重新生成测试密码并再次执行上面的 `up` 命令。新密码会使 Compose 重建测试容器。归属不明时请停止操作。

持久化开发库使用 `55431/clauseproof_dev`。以上演示均不需要连接它。当前仓库迁移 head 为 `r07_controlled`，实际库版本和旧候选同名迁移的费用约束须[单独核对](docs/cp-r03-review-service.md#开发库版本核对)。

## 复算历史预测

**先准备 CUAD，再运行 report 或 plan-review。** 仓库中的 `results/` 记录了历史预测和抽样参数，未附 CUAD 原件。两个命令都需要从原始文件重建 gold 并校验记录身份，缺失时退出码为 2。无需数据库、前端或新模型调用。

从根目录运行。若本地尚无数据，以下脚本将从 Hugging Face 下载 [CUAD v1](https://huggingface.co/datasets/theatticusproject/cuad)。已有文件直接核验，摘要不符时请停止，检查版本和下载内容，保留原件。

```bash
if [ ! -e data/cuad/CUAD_v1.json ]; then
  bash scripts/download_data.sh
fi
echo 'ed0b77d85bdf4014d7495800e8e4a70565b48ee6f8a2e5dca9cf8655dbf10eae  data/cuad/CUAD_v1.json' | shasum -a 256 -c -
```

校验显示 OK 后再运行。保留 JSONL 和同名 meta 配对，五折实验输出使用全新路径。

```bash
uv run python -m pytest -m slow tests/test_dataset.py::test_real_cuad_end_to_end -ra
uv run clauseproof report --run results/m1-baseline-dev.spans-v3.jsonl
uv run clauseproof plan-review --run results/m1-eval.jsonl --review-rate 0.25 --strategy CONFIDENCE --seed 42
out="$(mktemp -d)/budget.json"
uv run python scripts/budget_experiment.py --out "$out"
uv run python -c 'import json,sys; print(json.load(open(sys.argv[1]))["pooled"]["25"]["strategies"])' "$out"
```

- **历史记录与策略重放**　v3 共 300 条，299 成功、1 失败。明确判定 269 条，判对 252 条，另有 30 条模糊。214/223 条引用可定位，能找到原文不代表语义正确。责任上限有 36 条明确判定，仅 29 条正确。原始 recorded 自动通过 263 条，错 14 条。按 0.8 阈值重放，新证据规则使一条混合引用转人工，自动通过 262 条，仍错 14 条。
- **固定子集与五折**　`m1-eval` 仅 162 条，25% 向下取整得到 40 个名额，强制 19、增量 21、自动 122。首页表格来自最后两条命令的五折汇总，使用全部 300 条。平滑风险只在各折的其他合同上拟合。阈值策略的目标复核率无法保证新批次的实际复核率，定额规划则显式报告预算不足。

另见[协议对照](docs/experiments/2026-10-27-protocol-ab.md)、[原始 M1 与定位修复](docs/experiments/2026-10-28-m1-baseline.md)、[运行身份与重放规则](docs/experiments/cp-r01-evaluation-integrity.md)和[预算实验](docs/experiments/cp-r02-budgeted-review.md)。历史文档中的模型调用命令可能联网计费，离线复现只需上面的命令。

## 后端可靠性与代码导航

| 关注点 | 实现与取舍 |
|---|---|
| [提交与查询](src/clauseproof/service/api.py) | FastAPI、Pydantic 与 SQLAlchemy。任务幂等键和请求摘要区分重放与冲突，任务和六个条款项在同一事务写入。 |
| [Worker 接管](src/clauseproof/service/worker.py) | PostgreSQL 行锁与 `SKIP LOCKED` 领取任务，租约、owner 和版本阻止旧进程回写。健康检查不能证明 Worker 在线。 |
| [证据](src/clauseproof/locate.py)与[规划](src/clauseproof/budget.py) | 优先精确查找，再归一化空白并映射回原文位置。强制人工优先，服务按置信度分配剩余名额。 |
| [复核与报告](src/clauseproof/service/resolution.py) | 锁定任务，检查版本与幂等回执，逐条保存决定。重复请求可读回原回执，过期写入返回 409。[HTTP 契约](docs/cp-r04-human-review.md) |
| [调用审计](docs/cp-r07-controlled-live-model.md) | 独立受控路径持久化调用预留、发送标记和结算信息。结果未知时保留预留。数据库和外部传输没有共同提交点，无法保证外部请求 Exactly-once。 |
| [工作台](frontend/src/) | Vue 3、TypeScript 和 Vite。将浏览器选区映射为原文码点区间，按任务版本处理重试与冲突。 |

[离线 CI](.github/workflows/ci.yml) 面向 main 的 PR（含初建 Draft）和 main 推送。后端执行锁文件同步、Ruff、默认测试、PostgreSQL 集成测试及执行锁检查。前端运行 npm ci、类型检查、ESLint、Vitest 与构建。按当前套件预计覆盖 727 项，CUAD 结构测试与 Playwright 留给按需本地验收。实际运行结果以仓库 Actions 页为准。

更多资料见[项目背景](PROJECT.md)、[需求](docs/prd/)、[历史设计](docs/design/)、[架构决策](docs/adr/README.md)、[实验索引](docs/experiments/README.md)、[工程记录](docs/lessons.md)和[贡献指南](CONTRIBUTING.md)。

## 使用边界与许可

- 工作台只提供本机 Mock 和 Simulated。前者使用固定规则，后者用本地协议替身模拟响应。截图、模拟用量与费用只说明流程，不能衡量模型效果或代表实际账单。
- 受控协议测试使用 HTTPX MockTransport。真实供应商发送由 `billing_gate` 无条件拒绝。历史 CLI 的真实模型预测与上述演示分开，勿为复算运行付费推理。
- 本地单用户研究项目，无生产认证或多租户隔离。合同明文保存在本机数据库，请仅用合成英文纯文本，不对公网开放。结果不构成法律意见。
- 代码采用 [MIT](LICENSE) 许可。数据集许可见 [CUAD 页面](https://huggingface.co/datasets/theatticusproject/cuad)。
