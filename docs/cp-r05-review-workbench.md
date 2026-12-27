# CP-R05 原文证据审查工作台

本地单用户演示。仅使用自编英文合成文本。无身份认证，合同和说明明文保存在本机 PostgreSQL。请勿暴露到公网或提交真实合同。Mock 只匹配预设 California 句，其余输出是固定演示行为。置信度未经校准。人工纠正数统计操作，不代表模型错误数。

## 启动开发演示

使用 Python 3.12、uv、Node 24、npm 11 和 Docker Compose。进入仓库根目录，按 [CP-R03](cp-r03-review-service.md) 配好本项目专属凭据、容器和数据库，参照 [CP-R04](cp-r04-human-review.md) 检查迁移。使用已有开发卷时保留对应的密码文件。独立 Colima 环境按需启动。

```bash
colima start --profile clauseproof-r03 --activate=false
export DOCKER_CONTEXT=colima-clauseproof-r03
uv sync --locked
export CP_PG_PASSWORD="$(cat .cache/clauseproof-r03.pgpass)"
docker compose --env-file /dev/null up -d --no-recreate --wait db
uv run alembic current
uv run alembic heads
```

开发目标为 127.0.0.1 的 55431 端口和 clauseproof_dev。仓库 head 为 r04_human_review。若已经是该版本则直接启动 API。只有已确认的全新空库或已验证备份的 r03_jobs 开发库才运行 `uv run alembic upgrade head`。未知版本或凭据失配时停止，不清卷。

```bash
uv run uvicorn clauseproof.service.api:create_app --factory --host 127.0.0.1 --port 8030
```

第二个终端从仓库根目录启动独立 Worker。

```bash
export CP_PG_PASSWORD="$(cat .cache/clauseproof-r03.pgpass)"
uv run python -m clauseproof.service.worker --owner demo-r05
```

第三个终端无需数据库密码。从仓库根目录执行下列命令，在浏览器打开 http://127.0.0.1:5173/ 。Vite 仅在本机转发 /health 与 /api，不需要后端跨域配置。

```bash
cd frontend
npm ci
npm run dev
```

服务结束时分别 Ctrl+C。仅停止自己启动的容器及专属虚拟机，保留已有卷。

## 三分钟演示

1. 在新建页点「演示预算不足」，检查已加载的七节合成合同和 0 个名额，创建任务。另一次可以用「加载示例合同」体验预算 2 的正常路径。
2. 观察排队、运行或真实完成状态。若 Worker 运行很快，可能直接看到工作区。检查缺口并将新总名额调至 2，追加后保留同一 URL。
3. 点击「适用法律」，定位原始引用。对照琥珀色原文和 [621, 674) 区间。点击「禁止转让」，选择确认并二次确认保存。
4. 打开「责任上限」，选择存在。在第 3 节从 The total liability 选至 twelve months.，点「添加证据」。本例原文区间为 [478, 601)。写明依据并提交，核对最终判定后确认保存。移动端通过「原文」「详情」切换。
5. 查看六条最终结果、四条自动、一次确认和一次纠正。预算追加路径最终为 v3，正常路径为 v2。点击报告中的条款名返回原文。人工决定不可撤销。

## 测试复现

前端静态与单元检查在 frontend 下执行。浏览器安装只在首次需要。

```bash
npm ci
npm run typecheck
npm run lint
npm run test:unit
npm run build
npx playwright install chromium --only-shell
```

端到端用独立的 clauseproof_test，固定 127.0.0.1:55432。在仓库根目录使用专属 Docker 上下文和已导出的 CP_PG_PASSWORD，外审新环境也可按 CP-R04 文档仅创建专用测试容器并使用临时密码。Python 包需已用 uv sync --locked 安装。确保 8015、5175 空闲。下列启动器不依赖开发库。

```bash
docker compose --env-file /dev/null --profile test up -d --no-deps --wait testdb
uv run python frontend/e2e/serve.py
```

等待 Uvicorn 在 8015 就绪。启动器核验库名，按随机 cp_test_UUID 建 schema、升级并启动真实 API 与独立 Worker，仅对 FakeJudge 调用计数。在其他终端从 frontend 执行以下命令，Playwright 自行启动和关闭 Vite 5175，代理仅指向 8015。

```bash
CP_R05_E2E=1 npm run test:e2e
```

可选地将 CP_R05_EVIDENCE 在两个测试终端中设置为相同的新建绝对路径，先创建目录及其 screenshots 子目录。完成后在启动器终端 Ctrl+C，程序停止子进程、记录数据库汇总并仅移除自己创建的 schema。只在专属测试库运行集成测试。历史数据及 CUAD 须本地另备。

```bash
make check
uv run ruff check .
uv run ruff format --check .
uv run python -m pytest -m slow tests/test_dataset.py::test_real_cuad_end_to_end -ra
uv run python -m pytest -m integration tests/test_service_pg.py tests/test_resolution_pg.py -ra
docker compose --env-file /dev/null --profile test stop testdb
```

## 契约与限制

- 创建页只用原生 textarea 的值，CRLF 和 CR 按浏览器规范转 LF，不 trim。提交后仅使用 GET review 的 contract_text。证据使用 Python 码点半开区间，保留连续空白、组合字符和 ZWJ。Offsets 在标量边界建双向表。Range 起止点分别测量正文前缀，拒绝根节点外、代理对内部、空白或超长选区。高亮按所有区间端点切段，避免逐字符渲染。文本插值不执行 HTML。
- 进度仅用轻量 GET，响应完成后再安排下一次，前台约 1 秒，后台约 4 秒。12 秒提示检查 Worker，读失败暂停并手动恢复。终态读 review 已包含机器明细，不再重复请求 results。选择条款和分配权限来自工作区。报告独立读取 final-report。只把任务 ID 和条款枚举写入导航地址。
- 每次写入冻结 URL、UUID 键及序列化请求体。超时或不明确的响应锁定输入，仅允许重试原操作。409 读取服务器快照，清除旧草稿并提示，用户自行决定下一步。保存成功后的读失败只重试 GET。请求按路由生命周期取消，低于已知版本的响应被拒绝。已完成项只读。
- 待确认信息仅在当前页面内存中，强制整页刷新或关闭后无法恢复丢失的创建回执，再次创建可能产生新任务。对已有任务用原 URL 核对。多标签页没有推送同步，其他页面提交后，旧页面可能到下一次写入或刷新时才发现变更。
- D01–D05 使用真实数据库和 HTTP，回执丢失在真实提交后丢弃响应。其他错误用例单独注入断网、503、422 和异常格式。长文本测试为 10 万码点，使用原生 value 和 input 事件批量载入。移动端验证基于 Chromium 视口，未覆盖实体触屏设备或其他浏览器。
