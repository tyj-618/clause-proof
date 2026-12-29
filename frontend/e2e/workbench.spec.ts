import { test, expect, type Page } from '@playwright/test'
import { writeFileSync } from 'node:fs'
import { sample } from '../src/demo'
import type { Report, Workspace } from '../src/model'

const out = process.env.CP_R05_EVIDENCE
const root = '/api/v1/review-jobs/'
const cap =
  'The total liability of either party shall not exceed the fees paid under this Agreement during the preceding twelve months.'
const law = 'This agreement is governed by the laws of California.'
const correction = '第 3 条明确将双方责任限制为过去十二个月支付的费用。'
const mobile = { width: 390, height: 844 }
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const row = (page: Page, key: string) => page.locator('[data-clause="' + key + '"]')
const version = async (page: Page, n: number) =>
  expect(page.locator('.work')).toHaveAttribute('data-version', String(n))
function save(name: string, record: unknown) {
  if (out) writeFileSync(out + '/demo-' + name + '.json', JSON.stringify(record, null, 2))
}
async function shot(page: Page, name: string, fullPage = false) {
  await page.evaluate(() => document.fonts.ready)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  if (out)
    await page.screenshot({
      path: out + '/screenshots/' + name + '.png',
      fullPage,
      animations: 'disabled',
    })
}
async function submit(page: Page) {
  await button(page, '创建审查任务').click()
  await version(page, 0)
  return page.url().split('/').pop()!
}
async function make(page: Page, zero = false) {
  await page.goto('/')
  await button(page, zero ? '演示预算不足' : '加载示例合同').click()
  return submit(page)
}
async function read(page: Page, id: string): Promise<Workspace> {
  const response = await page.request.get(root + id + '/review')
  expect(response.status()).toBe(200)
  return response.json()
}
async function decide(page: Page) {
  await page.getByRole('button', { name: /提交复核/ }).click()
  await button(page, '确认保存').click()
}
async function select(page: Page, start: number, end: number, reverse = false) {
  await page.getByTestId('paper').evaluate(
    (root, [a, b, back]) => {
      function pos(index: number): [Node, number] {
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
        while (walker.nextNode()) {
          const length = walker.currentNode.textContent!.length
          if (index <= length) return [walker.currentNode, index]
          index -= length
        }
        throw Error('missing text')
      }
      window.getSelection()!.setBaseAndExtent(...pos(back ? b : a), ...pos(back ? a : b))
    },
    [start, end, Number(reverse)] as const,
  )
}
async function add(page: Page, start: number, end: number, reverse = false) {
  await select(page, start, end, reverse)
  await button(page, '添加证据').click()
}
async function finish(page: Page, id: string, expected: number): Promise<Report> {
  await version(page, expected)
  await page.getByText('查看最终报告').click()
  await expect(page.locator('.line')).toHaveCount(6)
  const report: Report = await (await page.request.get(root + id + '/final-report')).json()
  expect(report).toMatchObject({ job_id: id, review_version: expected, review_status: 'COMPLETED' })
  expect(report.items).toHaveLength(6)
  return report
}

test('D01 real planned review, exact evidence, read-only report and responsive views', async ({
  page,
}) => {
  await page.goto('/')
  await expect(page.getByText('服务在线')).toBeVisible()
  await button(page, '创建审查任务').click()
  await expect(page.getByRole('alert')).toContainText('标题')
  await button(page, '加载示例合同').click()
  await shot(page, '01-create-desktop')
  await page.setViewportSize(mobile)
  await shot(page, '09-mobile-create', true)
  await page.setViewportSize({ width: 1440, height: 900 })
  const id = await submit(page)
  await page.reload()
  await version(page, 0)
  await shot(page, '02-workbench-desktop')
  await page.setViewportSize({ width: 1280, height: 800 })
  await shot(page, '08-workbench-1280')
  await page.setViewportSize({ width: 1440, height: 900 })
  await row(page, 'GOVERNING_LAW').click()
  await page.getByText(/定位原文/).click()
  await expect(page.locator('.paper .current')).toHaveText(law)
  await expect(page.locator('.paper .current')).toBeInViewport()
  await expect(page.getByRole('button', { name: /提交复核/ })).toHaveCount(0)
  await shot(page, '03-machine-evidence')
  await row(page, 'ANTI_ASSIGNMENT').click()
  await decide(page)
  await version(page, 1)
  await expect(button(page, '确认机器判定')).toHaveCount(0)
  await button(page, '下一条待复核').click()
  await expect(button(page, '确认机器判定')).toHaveCount(0)
  await add(page, sample.indexOf(cap), sample.indexOf(cap) + cap.length)
  await page.getByLabel('复核说明').fill(correction)
  await page.getByLabel('复核说明').blur()
  await shot(page, '05-human-correction')
  await page.setViewportSize(mobile)
  await button(page, '原文').click()
  await expect(page.locator('.paper .human')).toHaveText(cap)
  await shot(page, '10-mobile-review')
  await button(page, '详情').click()
  await decide(page)
  const report = await finish(page, id, 2)
  expect(report).toMatchObject({ confirmed: 1, corrected: 1, auto: 4, human: 2 })
  expect(report.items.find((i) => i.clause === 'CAP_ON_LIABILITY')).toMatchObject({
    final_evidence: [{ quote: cap }],
    final_present: 'PRESENT',
    final_source: 'HUMAN_CORRECTED',
  })
  expect(report.items.find((i) => i.clause === 'ANTI_ASSIGNMENT')?.final_source).toBe('HUMAN_CONFIRMED')
  await page.reload()
  await expect(page.locator('.line')).toHaveCount(6)
  await shot(page, '11-mobile-report', true)
  await page.setViewportSize({ width: 1440, height: 900 })
  await shot(page, '06-final-report', true)
  await row(page, 'CAP_ON_LIABILITY').getByRole('link').click()
  await expect(page.locator('.paper .human')).toHaveText(cap)
  await expect(page.locator('dialog[open]')).toHaveCount(0)
  save('normal', report)
})

test('D02 budget 0 to 2 reuses job and judgments, ABSENT omits evidence', async ({ page }) => {
  const id = await make(page, true)
  const blocked = await read(page, id)
  expect(blocked).toMatchObject({
    review_status: 'BUDGET_REQUIRED',
    shortfall: 1,
    pending_reviews: null,
    required_reviews: null,
  })
  await expect(page.getByRole('button', { name: /提交复核/ })).toHaveCount(0)
  await shot(page, '04-budget-required')
  await page.goto('/jobs/' + id + '/report')
  await expect(page.getByRole('alert')).toContainText('尚未完成')
  await page.getByText('返回工作台').click()
  await page.getByRole('combobox').selectOption({ label: '2' })
  await button(page, '追加名额').click()
  await version(page, 1)
  const plan = await read(page, id)
  expect(plan).toMatchObject({
    job_id: id,
    review_status: 'PENDING_REVIEW',
    max_reviews: 0,
    effective_max_reviews: 2,
  })
  expect(plan.items.map((x) => x.machine)).toEqual(blocked.items.map((x) => x.machine))
  await row(page, 'ANTI_ASSIGNMENT').click()
  await decide(page)
  await version(page, 2)
  await row(page, 'CAP_ON_LIABILITY').click()
  await button(page, '不存在').click()
  await page.getByLabel('复核说明').fill('仅用于验证无引用分支的合成决定。')
  const req = page.waitForRequest(/CAP_ON_LIABILITY\/resolution/)
  await decide(page)
  expect((await req).postDataJSON()).not.toHaveProperty('evidence')
  const final = await finish(page, id, 3)
  expect(final).toMatchObject({ auto: 4, human: 2, corrected: 1, confirmed: 1 })
  save('budget', { blocked, plan, final })
})

test('D03 stale second tab cannot override saved decision', async ({ page, context }) => {
  const id = await make(page)
  const other = await context.newPage()
  await other.goto(page.url())
  await version(other, 0)
  await button(other, '纠正判定').click()
  await button(other, '不存在').click()
  await other.getByLabel('复核说明').fill('旧版本草稿')
  await decide(page)
  await version(page, 1)
  const res = other.waitForResponse(/ANTI_ASSIGNMENT\/resolution/)
  await decide(other)
  const conflict = await res
  expect(conflict.status()).toBe(409)
  expect(await conflict.json()).toEqual({ detail: 'stale_version' })
  await version(other, 1)
  await expect(other.getByRole('status')).toContainText('版本冲突')
  await expect(other.getByLabel('复核说明')).toHaveCount(0)
  await shot(other, '07-version-conflict')
  const after = await read(page, id)
  expect(after.items.find((i) => i.clause === 'ANTI_ASSIGNMENT')?.decision?.action).toBe('CONFIRM')
  save('conflict', { http: conflict.status(), error: await conflict.json(), after })
})

test('D04 drop first real 200, retry immutable identity and receive replay', async ({ page }) => {
  const id = await make(page)
  const writes: { key: string; body: string | null; url: string }[] = []
  let first = 0
  await page.route('**/ANTI_ASSIGNMENT/resolution', async (route) => {
    const req = route.request()
    writes.push({ key: req.headers()['idempotency-key'], body: req.postData(), url: req.url() })
    if (writes.length === 1) {
      const r = await route.fetch()
      first = r.status()
      expect(r.headers()['idempotency-replayed']).toBe('false')
      return route.abort('failed')
    }
    return route.continue()
  })
  await decide(page)
  await expect(page.getByRole('alert')).toContainText('尚未确认')
  const res = page.waitForResponse(/ANTI_ASSIGNMENT\/resolution/)
  await button(page, '重试原请求').click()
  const replay = await res
  await version(page, 1)
  expect(first).toBe(200)
  expect(writes).toHaveLength(2)
  expect(writes[0].key).toBeTruthy()
  expect(writes[1]).toEqual(writes[0])
  expect(replay.headers()['idempotency-replayed']).toBe('true')
  const after = await read(page, id)
  expect(after.completed_reviews).toBe(1)
  expect(after.items.filter((i) => i.decision)).toHaveLength(1)
  save('retry', {
    first,
    replayed: true,
    sameIdentity: true,
    body: writes[0].body,
    receipt: await replay.json(),
    after,
  })
})

test('D05 exact second occurrence, backward DOM selection, LF and HTML safety', async ({ page }) => {
  const q = 'Cap 🙂  e\u0301\n👩‍⚖️ 中文'
  const prefix =
    '  <img src=x onerror="window.injected=true"><script>window.injected=true</script>\n🙂' + q + '\n\t'
  const text = prefix + q + '  '
  await page.goto('/')
  await page.locator('#name').fill('Unicode')
  await page.locator('#contract').fill(text.replaceAll('\n', '\r\n'))
  await button(page, '1').click()
  const id = await submit(page)
  expect((await read(page, id)).contract_text).toBe(text)
  await expect(page.locator('.paper img,.paper script')).toHaveCount(0)
  expect(await page.evaluate(() => Object.hasOwn(window, 'injected'))).toBe(false)
  await add(page, prefix.length, prefix.length + q.length, true)
  await page.getByLabel('复核说明').fill('选取第二处重复证据。')
  await decide(page)
  const report = await finish(page, id, 1)
  const start = Array.from(prefix).length
  expect(report.items.find((i) => i.clause === 'CAP_ON_LIABILITY')?.final_evidence).toEqual([
    { quote: q, start, end: start + Array.from(q).length },
  ])
  save('unicode', { text, report })
})

test('DOM boundaries, crossing highlights, outside rejection, switching jobs discards draft', async ({
  page,
}) => {
  const id = await make(page)
  await page.getByRole('link', { name: '返回新建审查' }).click()
  await page.locator('#name').fill('Range')
  await page.locator('#contract').fill('🙂abcdefghijk')
  await button(page, '1').click()
  await submit(page)
  const paper = page.getByTestId('paper')
  await add(page, 3, 5)
  await add(page, 7, 9)
  await add(page, 8, 11)
  await add(page, 2, 4)
  await add(page, 4, 8, true)
  expect(await paper.textContent()).toBe('🙂abcdefghijk')
  await expect(page.locator('.manual p')).toHaveText(['bc', 'fg', 'ghi', 'ab', 'cdef'])
  await paper.evaluate((el) => window.getSelection()!.setBaseAndExtent(el, 0, el, el.childNodes.length))
  await button(page, '添加证据').click()
  await expect(page.locator('.manual p').last()).toHaveText('🙂abcdefghijk')
  await paper.evaluate((el) =>
    window.getSelection()!.setBaseAndExtent(document.querySelector('.tools h2')!, 0, el, 1),
  )
  await expect(page.getByText('请仅选择合同正文')).toBeVisible()
  await expect(button(page, '添加证据')).toBeDisabled()
  await page.getByLabel('复核说明').fill('未保存草稿')
  await page.goBack()
  await page.goBack()
  await expect(page).toHaveURL(new RegExp(id + '$'))
  await row(page, 'CAP_ON_LIABILITY').click()
  await expect(page.getByLabel('复核说明')).toHaveValue('')
  await expect(page.locator('.manual')).toHaveCount(0)
  await page.goForward()
  await expect(page.locator('#name')).toBeVisible()
})

test('lost create and budget receipts, fast double click and recovery', async ({ page }) => {
  const seen = new Map<string, string[]>()
  await page.route('**/api/v1/review-jobs**', async (route) => {
    const req = route.request()
    if (req.method() !== 'POST') return route.continue()
    const sent = seen.get(req.url()) ?? []
    sent.push(req.headers()['idempotency-key'] + req.postData())
    seen.set(req.url(), sent)
    if (sent.length === 1) {
      expect((await route.fetch()).ok()).toBe(true)
      return route.abort()
    }
    return route.continue()
  })
  await page.goto('/')
  await button(page, '演示预算不足').click()
  await button(page, '创建审查任务').dblclick()
  await expect(page.getByRole('alert')).toContainText('尚未确认')
  await button(page, '重试原请求').click()
  await version(page, 0)
  await button(page, '追加名额').dblclick()
  await expect(page.getByRole('alert')).toContainText('尚未确认')
  await button(page, '重试原请求').click()
  await version(page, 1)
  expect(seen.size).toBe(2)
  for (const sent of seen.values()) {
    expect(sent).toHaveLength(2)
    expect(sent[0]).toBe(sent[1])
  }
  const plan = await read(page, page.url().split('/').pop()!)
  expect(plan.effective_max_reviews).toBe(2)
  expect(plan.completed_reviews).toBe(0)
})

test('offline pauses reads, explicit retry, invalid and unknown job, 503 and malformed response', async ({
  page,
}) => {
  const id = await make(page)
  await page.route('**' + root + id, (r) => r.abort(), { times: 1 })
  await page.reload()
  await expect(page.getByRole('alert')).toContainText('无法连接')
  await button(page, '重新读取').click()
  await version(page, 0)
  await page.route(
    '**/' + id + '/review',
    (r) => r.fulfill({ status: 503, json: { detail: 'Database unavailable' } }),
    { times: 1 },
  )
  await page.reload()
  await expect(page.getByRole('alert')).toContainText('数据库服务')
  await page.route(
    '**/' + id + '/review',
    (r) => r.fulfill({ status: 200, json: { review_status: 'COMPLETED' } }),
    { times: 1 },
  )
  await button(page, '重新读取').click()
  await expect(page.getByRole('alert')).toContainText('响应格式异常')
  await expect(page.getByText('查看最终报告')).toHaveCount(0)
  await page.goto('/jobs/nope')
  await expect(page.getByRole('alert')).toContainText('地址无效')
  await page.goto('/jobs/00000000-0000-0000-0000-000000000000')
  await expect(page.getByRole('alert')).toContainText('找不到')
})

test('100k code points, selected last character and copied contents survive fresh navigation', async ({
  page,
}) => {
  const text = 'ab🙂\t\n'.repeat(20000)
  await page.goto('/')
  await page.locator('#name').fill('Long text')
  // Avoid Chromium's per-line insertText path for 20,000 lines. Keep the same 100k input.
  await page.locator('#contract').evaluate((el: HTMLTextAreaElement, value) => {
    el.value = value
    el.dispatchEvent(new Event('input', { bubbles: true }))
  }, text)
  await expect(page.locator('#contract')).toHaveValue(text)
  await button(page, '1').click()
  const id = await submit(page)
  expect((await read(page, id)).contract_text).toBe(text)
  const paper = page.getByTestId('paper')
  expect(await paper.textContent()).toBe(text)
  await expect(paper.locator('span')).toHaveCount(1)
  await add(page, text.length - 4, text.length)
  await expect(page.locator('.manual button').first()).toContainText('[99997, 100000)')
  await button(page, '移除证据').click()
  await expect(page.locator('.manual')).toHaveCount(0)
})

test('cancel dialog, handle rejected 422 while keeping editable draft', async ({ page }) => {
  await make(page)
  await button(page, '纠正判定').click()
  await button(page, '不存在').click()
  await page.getByLabel('复核说明').fill('合成说明')
  await page.getByRole('button', { name: /提交复核/ }).click()
  await expect(button(page, '取消')).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await page.route(
    '**/ANTI_ASSIGNMENT/resolution',
    (r) => r.fulfill({ status: 422, json: { detail: 'Invalid request' } }),
    { times: 1 },
  )
  await decide(page)
  await expect(page.getByRole('alert')).toContainText('输入格式')
  await expect(page.getByLabel('复核说明')).toHaveValue('合成说明')
  await version(page, 0)
  await page.getByLabel('复核说明').fill('已重新核对')
  await decide(page)
  await version(page, 1)
})

test('CP-R05-001 rejects inconsistent report copies and recovers by GET only', async ({ page }) => {
  const id = await make(page)
  await decide(page)
  await version(page, 1)
  await row(page, 'CAP_ON_LIABILITY').click()
  await add(page, sample.indexOf(cap), sample.indexOf(cap) + cap.length)
  await page.getByLabel('复核说明').fill(correction)
  await decide(page)
  const original = await finish(page, id, 2)
  const before = await read(page, id)
  const endpoint = root + id + '/final-report'
  const seal = page.getByText(/复核完成 · v/)
  const alert = page.getByRole('alert')
  const rows = page.locator('.line')
  await expect(seal).toBeVisible()
  await shot(page, 'D01-valid', true)

  const writes: string[] = []
  page.on('request', (req) => {
    if (req.method() !== 'GET' && req.url().includes(root)) writes.push(req.method())
  })
  for (const fault of ['A', 'B', 'C']) {
    let injected = false
    await page.route(endpoint, async (route) => {
      const response = await route.fetch()
      expect(response.status()).toBe(200)
      const data: Report = await response.json()
      expect(data).toEqual(original)
      const corrected = data.items.find((item) => item.clause === 'CAP_ON_LIABILITY')!
      expect(corrected.decision?.final_present).toBe('PRESENT')
      expect(corrected.final_evidence).toHaveLength(1)
      if (fault === 'A') corrected.final_present = 'ABSENT'
      if (fault === 'B') corrected.final_evidence = []
      if (fault === 'C') data.pending_reviews = 1
      injected = true
      await route.fulfill({ response, json: data })
    })
    await page.reload()
    await expect(alert.or(seal)).toBeVisible()
    expect(injected).toBe(true)
    const observed = { error: await alert.isVisible(), seal: await seal.count(), rows: await rows.count() }
    console.log('CP-R05-001', fault, observed)
    expect.soft(observed, 'fault ' + fault).toEqual({ error: true, seal: 0, rows: 0 })
    await page.unroute(endpoint)
    if (observed.error) {
      await expect(alert).toContainText('响应格式异常')
      await expect(page.getByText('返回工作台')).toBeVisible()
      if (fault === 'A') await shot(page, 'D01-rejected')
      await button(page, '重新读取').click()
    } else {
      // Keep collecting all three RED outcomes on the old client.
      await page.reload()
    }
    await expect(seal).toBeVisible()
    await expect(rows).toHaveCount(6)
  }
  await shot(page, 'D01-recovered', true)
  expect(writes).toEqual([])
  expect(await read(page, id)).toEqual(before)
  expect(await (await page.request.get(endpoint)).json()).toEqual(original)
  console.log('CP-R05-001', id, 'unchanged workspace and report; version 2; writes 0')
})

test('R06 local identity, evidence, capacity recovery and final usage', async ({ page }) => {
  const simulated = process.env.CP_JUDGE_MODE === 'simulated'
  const failure = simulated && process.env.CP_SIM_SCENARIO === 'failure'
  const mode = simulated ? 'simulated' : 'mock'
  const health = await (await page.request.get('/health')).json()
  expect(health.judge_mode).toBe(mode)
  const id = await make(page, true)
  const blocked = await read(page, id)
  expect(blocked.judge_mode).toBe(mode)
  expect(blocked.review_status).toBe('BUDGET_REQUIRED')
  const info = page.getByTestId('execution')
  await expect(info).toContainText(simulated ? '离线协议模拟' : '本地 Mock')
  await row(page, 'GOVERNING_LAW').click()
  await page.getByText(/定位原文/).click()
  await expect(page.locator('.paper .current')).toHaveText(law)
  await page.getByRole('combobox').selectOption({ label: '1' })
  await button(page, '追加名额').click()
  await version(page, 1)
  await row(page, 'CAP_ON_LIABILITY').click()
  if (simulated) {
    await expect(info).toContainText('已占名额 6/6')
    await expect(info).toContainText(failure ? '用量未知 1 项' : '用量未知 0 项')
    if (failure) await expect(page.getByText(/HTTP_503/)).toBeVisible()
  }
  await button(page, '不存在').click()
  await page.getByLabel('复核说明').fill('Synthetic review only')
  await decide(page)
  const final = await finish(page, id, 2)
  expect(final).toMatchObject({ judge_mode: mode, human: 1, auto: 5, corrected: 1 })
  expect(final.usage).toEqual(blocked.usage)
  if (simulated) {
    const known = failure ? 5 : 6
    expect(final.usage).toEqual({
      reserved: 6, responses: known, known_input: known * 100, known_output: known * 20,
      unknown: failure ? 1 : 0,
    })
    await expect(info).toContainText('已知模拟 Token 输入 ' + known * 100 + ' / 输出 ' + known * 20)
  }
  expect(JSON.stringify([health, blocked, final]) + await page.locator('body').innerText())
    .not.toMatch(/offline-placeholder|SYNTHETIC_SENTINEL|Authorization|Traceback|postgresql:|<contract>/i)
})

test('R07 offline controlled job, immutable usage and contradictory snapshots', async ({ page }) => {
  const seed = await (await page.request.get('/api/test-fixture')).json()
  const id = seed.job_id
  expect(seed.mock_sends).toBe(6)
  const before = await read(page, id)
  expect(before.execution?.source).toBe('offline_test')
  expect(before.cost?.estimated_micro).toBe(6720)
  await page.goto('/jobs/' + id)
  await version(page, 0)
  await expect(page.getByTestId('execution')).toContainText('受控协议离线替身')
  await row(page, 'GOVERNING_LAW').click()
  await page.getByText(/定位原文/).click()
  await expect(page.locator('.paper .current')).toHaveText(law)
  await page.getByRole('combobox').selectOption({ label: '1' })
  await button(page, '追加名额').click()
  await version(page, 1)
  await row(page, 'CAP_ON_LIABILITY').click()
  await button(page, '不存在').click()
  await page.getByLabel('复核说明').fill('Offline workflow fixture')
  await decide(page)
  const final = await finish(page, id, 2)
  expect(final.usage).toEqual(before.usage)
  expect(final.cost).toEqual(before.cost)
  expect(final.execution).toEqual(before.execution)
  const writes: string[] = []
  page.on('request', req => { if (req.method() === 'POST') writes.push(req.url()) })
  for (const suffix of ['/final-report', '/review']) {
    const endpoint = root + id + suffix
    for (const fault of ['input', 'reset', 'unknown', 'cost']) {
      await page.route(endpoint, async route => {
        const response = await route.fetch()
        const data = await response.json()
        if (fault === 'input') data.usage.known_input = 0
        if (fault === 'reset') for (const key of Object.keys(data.usage)) data.usage[key] = 0
        if (fault === 'unknown') data.items[0].call.state = 'UNKNOWN'
        if (fault === 'cost') data.cost.estimated_micro++
        await route.fulfill({ response, json: data })
      })
      await page.goto('/jobs/' + id + (suffix === '/review' ? '' : '/report'))
      await expect(page.getByRole('alert')).toContainText('调用明细')
      await expect(page.locator('.work, .line')).toHaveCount(0)
      await page.unroute(endpoint)
    }
  }
  expect(writes).toEqual([])
  expect(await (await page.request.get(root + id + '/final-report')).json()).toEqual(final)
  console.log('R07 offline_test, 6 mock sends, 8 contradictory snapshots rejected, 0 repair writes')
})
