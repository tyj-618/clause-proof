# ClauseProof

> 合同条款审阅 Agent：基于开发集拟合分类别阈值，评估不同目标复核率下的自动通过准确率及实际复核开销。

给一份合同 + 一份审阅清单，逐条输出：判定、**原文引用（字符级区间）**、置信度、是否转人工。
每条结论都能回原文逐字校验 —— 这让「可审计」从口号变成可自动打分的指标。

数据基础：[CUAD v1](https://huggingface.co/datasets/theatticusproject/cuad)（510 份真实英文合同，13,823 条 span 标注）。

## CP-R07 受控模型协议与费用审计

在源码根目录运行 `uv run python -m clauseproof.service.controlled preflight`，离线核对一份虚构合同、六条 Prompt 摘要、请求参数和费用估算。该命令无需密钥或数据库。普通工作台只创建 mock 或 simulated 任务。受控协议验收只用内存替身，真实发送已锁定。拟申请 ¥1.00 仅供估算，当前授权 ¥0.00。参见[执行边界、恢复规则和离线复验](docs/cp-r07-controlled-live-model.md)。

## CP-R06 离线模型协议与异步调用

默认仍用 Mock。可在专用测试库运行 [离线协议模拟](docs/cp-r06-model-execution.md)，用现有工作台验证 Prompt、OpenAI 兼容报文、证据路由及人工复核。每条款最多申请一次发送，无法确认结果时保留名额并转人工。模拟 Token 仅用于验证统计，真实模型调用为零。

## CP-R05 原文证据审查工作台

[启动与三分钟演示](docs/cp-r05-review-workbench.md) · Vue 3 工作台通过 Vite 连接本地 API。加载合成英文合同，查看六类条款及原文高亮，追加人工名额，确认或纠正判定，再按来源核对最终报告。仅限本地 Mock，未提供生产身份认证。

## CP-R04 人工复核与最终报告

在本地单用户 Mock 服务上查看复核工作区，预算不足时一次追加名额，逐条确认或纠正，再读取带判定来源的最终报告。操作使用任务级版本和幂等回执。已有 CP-R03 数据库需先升级迁移。参见[接口、复现与限制](docs/cp-r04-human-review.md)。

## CP-R03 本地 HTTP 审阅服务

[启动与验证指南](docs/cp-r03-review-service.md)涵盖 PostgreSQL、Alembic、FastAPI 和独立 Worker。每次提交一份英文纯文本合同，在六类条款间分配复核名额。当前仅提供单用户本地 FakeJudge 演示，不需要模型密钥。所有判定均为模拟结果，请勿用于真实法律决策。

## CP-R02 离线批次复核

已有 dev 运行和本地 CUAD 标注时，可按整批名额规划。默认按置信度升序，先保留全部证据强制复核和失败任务。比例向下取整，或改用 `--max-reviews 40`。强制需求超过名额会返回 `BUDGET_INFEASIBLE`，没有可执行的自动通过集合。

```bash
uv run clauseproof plan-review --run results/m1-eval.jsonl --review-rate 0.25 --details
uv run python scripts/budget_experiment.py --out /tmp/clauseproof-r02.json
```

实验输出须使用新路径。详见[固定划分与合同五折离线复算](docs/experiments/cp-r02-budgeted-review.md)。

## CP-R01 评测口径

`recorded` 展示原始路由，`replay` 按 cp-r01-v1 和阈值 0.8 离线重放。下表保留 M1 历史结果。
重放后，3 条混合证据中新增 1 条转人工，自动通过 262 条，错误 14 条，自动准确率 94.6565%，复核 38/300。没有重新调用模型。

```bash
clauseproof report --run results/m1-eval.jsonl --curve --thresholds-from results/m1-fit.jsonl
```

本地需有 CUAD 才能重建 gold。拟合和评估合同必须互斥。
target_review_rate 只约束拟合组，actual_review_rate 由评估组实际路由决定，可能高于目标。
贪心只比较预算内能减少错误的升档，不保证全局最优。复核后准确率假设人工全部正确。
详见[运行身份、派生文件与回放规则](docs/experiments/cp-r01-evaluation-integrity.md)。

## 历史结果

M1 基线（模型 glm-5.3，openai 协议 / reasoning_effort=low，2026-10-29）：

| 指标 | 值 | 口径 |
|---|---|---|
| 判定准确率（宏平均） | **93.2%** | 6 类算术平均，95% CI [0.900, 0.961] |
| 判定准确率（池化） | 93.7% | 252/269，分母为明确判定条目 |
| 模糊率 | 10.0% | 30/300，分母为全部条目 |
| 引用有效率 | **96.0%** | 214/223 条引用可在原文定位 |
| 引用 IoU 宏平均 | 0.615 | 有效引用与 gold span 的平均 IoU |
| 转人工率（阈值 0.8） | 12.3% | 37/300（含 1 条调用失败） |
| 自动通过条目准确率 | **94.7%** | 263 条自动通过中判对的比例 |
| 单条成本 | ¥0.074 | 300 条共 ¥22.29 |
| 单条延迟 | 2.77 s | 总耗时 14m32s |

数据集：CUAD v1，dev 划分，50 份合同 × 6 类 = 300 条查询，seed=42。

数据来源：`results/m1-baseline-dev.spans-v3.jsonl`（300 条 dev 运行，已含引用定位修复与 FR-2 降级）。
分类别数字与运行方式详见[实验记录](docs/experiments/2026-10-28-m1-baseline.md)。

**不需要 API key 即可复算上表**：

```bash
clauseproof report --run results/m1-baseline-dev.spans-v3.jsonl
```

读上表必须连同三个口径：

1. 「判定准确率」的分母是**明确判定**（有/无）条目，模糊与失败不计入 —— 因此必须同时看模糊率
2. 「引用有效率」指**能在原文中定位**，不等于引用质量；引用质量看 IoU
3. 以上数字来自 **dev 划分**，报告集（report）尚未使用

## 它跑起来是什么样

一条真实调用（`clauseproof ask`，9 行输出）：

```
合同   2ThemartComInc_19990826_10-12G_EX-10.10_6700288_EX-10.10_Co-Branding Agreement
条款   Governing Law
判定   有   confidence 1.000
路由   自动通过

引用（1 处，已校验）
  [21927:22102] 12.1 GOVERNING LAW.  This Agreement will be governed and construed
  in accordance with the laws of the State of California without giving effect to
  conflict of laws principles.

输入 6818 tokens · 输出 56 tokens · 耗时 2.2s · 成本 ¥0.056
```

`[21927:22102]` 是引用在合同全文中的字符区间，可用它把结论逐字回验。
判有时，部分引用无效则保留判定并强制复核，全部无效则降为模糊。纯空白引用无效。

## 快速开始

需要 [uv](https://docs.astral.sh/uv/) 与 Python 3.12。

```bash
make install        # 安装依赖
make check          # 静态检查和默认离线测试
```

**看结果（不需要 API key）**

```bash
clauseproof report --run results/m1-baseline-dev.spans-v3.jsonl
```

**跑单条（需要 API key）**

```bash
bash scripts/download_data.sh                # 下载 CUAD（约 38MB）到 data/cuad/
cp .env.example .env                         # 填入 ANTHROPIC_AUTH_TOKEN
clauseproof ask --contract-id "<任意合同标题>" --clause "Governing Law"
```

`--clause` 接受六类之一：Governing Law / Cap On Liability / Uncapped Liability /
Anti-Assignment / Termination For Convenience / Notice Period To Terminate Renewal。

## 已知限制

- 仅 dev 划分，报告集尚未运行，因此没有真正的留出集结论
- 单种子、单次运行，未做重复实验；置信区间只反映抽样不确定性
- `Cap On Liability` 是最弱的一类：准确率 80.6%、引用 IoU 0.28，模糊条目 14 条，占全部模糊的 46.7%（14/30）
- 引用 IoU 的标注口径为 CUAD gold span；不同标注规范下该数字会变化

## 怎么做的

14 个任务拆解，每个任务先写契约（接口 + 不变量 + 验收标准）再实现；
契约变更先于代码提交，实现者与评审者分离。
关键决策记录在 6 份 [ADR](docs/adr/README.md)，踩过的坑沉淀为 16 条[工程心得](docs/lessons.md)。

值得单说的两件事：

- **引用定位修复**：M1 首次结果只有 80.3% 的引用能精确定位。诊断发现 15.7% 是空白归一化差异
  （CUAD 原文含连续空格），根因在定位层而非模型。改为三层匹配后有效率 96.0%，
  修复零 API 成本（离线重算）。详见[实验记录](docs/experiments/2026-10-28-m1-baseline.md)。
- **被支配曲线的修复**：路由阈值的贪心算法曾产出「复核率更高但准确率更低」的解。
  定位为「零收益升档」，当时拟合侧曲线在 0.355 复核率处达到 100% 并平台化。

## 状态

| 阶段 | 状态 | 产出 |
|---|---|---|
| P0 项目治理 | ✅ | 工具链、协作约定 |
| P1 需求 | ✅ | [PRD-0001](docs/prd/0001-contract-clause-review.md) |
| P2 设计与契约 | ✅ | [设计 0001–0004](docs/design/) · [ADR 0001–0006](docs/adr/README.md) |
| P3 测试策略 | ✅ | 并入各任务书的验收标准 |
| P4 实现 | ✅ | T-001~T-011：数据模型、模型调用、判定器、数据加载、落盘、协议切换、指标、路由、CLI、引用定位修复 |
| P5 交付 | ✅ | T-012 / T-013：结果与限制（本文件）、工程心得、实验记录、M4 曲线、路由贪心修复 |

**当前进度**：以上 P0–P5 为历史状态，CP-R01 变更待独立审查。
报告集留出验证尚未运行，配额保留。

## 文档

| 文件 | 内容 |
|---|---|
| [PROJECT.md](PROJECT.md) | 项目章程：为什么做、边界、评测哲学 |
| [PRD](docs/prd/) | 需求与验收标准 |
| [design](docs/design/) | 架构、数据模型、接口契约、错误语义 |
| [experiments](docs/experiments/README.md) | 实验记录与报告集配额 |
| [ADR](docs/adr/README.md) | 架构决策记录（含索引） |
| [lessons](docs/lessons.md) | 16 条工程心得 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 协作约定与提交规范 |
| [CLAUDE.md](CLAUDE.md) | 给 AI 实现者的约束 |

## 复现

| 产物 | 文件 | 是否需 API key |
|---|---|---|
| M1 基线（300 条 dev） | `results/m1-baseline-dev.spans-v3.jsonl` | 否 |
| 协议 A/B（18 条对照） | `results/smoke-t005.jsonl` / `smoke-t006.jsonl` | 否 |
| M4 曲线（拟合/评估分组） | `results/m1-fit.jsonl` / `m1-eval.jsonl` | 否 |

## 许可证

[MIT](LICENSE)。数据集不随仓库分发，CUAD 的许可条款见其[数据集页面](https://huggingface.co/datasets/theatticusproject/cuad)。