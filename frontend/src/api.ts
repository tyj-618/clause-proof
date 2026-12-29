import {
  order,
  statuses,
  uuid,
  type Change,
  type Mode,
  type Execution,
  type Usage,
  type Clause,
  type Progress,
  type Report,
  type Submission,
  type Workspace,
} from './model'
import { consistentReport } from './report'

const root = '/api/v1/review-jobs'
const details: Record<string, string> = {
  inconsistent_calls: '响应格式异常，调用明细与用量或费用不一致。',
  report_not_ready: '复核尚未完成，暂时无法查看最终报告。',
  stale_version: '版本冲突，其他页面已修改该任务。',
  inconsistent_review_data: '审查数据不一致，无法安全展示。',
  idempotency_conflict: '该操作标识已被使用，请核对任务。',
  budget_locked: '计划已锁定，无法追加名额。',
  insufficient_budget: '新预算必须覆盖全部强制复核项。',
  invalid_evidence_interval: '证据与原文不一致，请重新选择。',
  already_resolved: '该条款已完成复核。',
  correction_required: '必须纠正该条款。',
  not_assigned: '该条款未分配人工复核。',
  review_not_pending: '当前任务不允许提交复核。',
}
const errors: Record<number, string> = {
  404: '找不到此任务，请检查任务地址。',
  409: '操作冲突，请核对当前状态。',
  422: '输入格式或范围不正确，请检查内容。',
  503: '数据库服务暂不可用。',
  0: '无法连接服务，请检查网络或本地 API。',
  '-1': '请求超时。',
  '-2': '请求已取消。',
  '-3': '响应格式异常，无法确认数据。',
}
export class ApiError extends Error {
  constructor(
    readonly code: number,
    detail = '',
  ) {
    super(
      Object.hasOwn(details, detail)
        ? details[detail]
        : (errors[code] ?? '服务响应异常（HTTP ' + code + '）。'),
    )
  }
}
export function check(ok: unknown): asserts ok {
  if (!ok) throw new ApiError(-3)
}
export const message = (e: unknown) => (e instanceof ApiError ? e.message : '未能读取数据，请重试。')
export function operation(url: string, body: Submission | Change) {
  return Object.freeze({ url, body: JSON.stringify(body), key: crypto.randomUUID() })
}
export type Operation = ReturnType<typeof operation>
export const create = (body: Submission) => operation(root, body)
export const change = (id: string, body: Change, clause?: Clause) =>
  operation(
    root + '/' + id + (clause ? '/items/' + clause + '/resolution' : '/budget-adjustments'),
    body,
  )

async function request(path: string, signal: AbortSignal, op?: Operation) {
  const timeout = AbortSignal.timeout(12000)
  try {
    const response = await fetch(path, {
      signal: AbortSignal.any([signal, timeout]),
      cache: 'no-store',
      ...(op
        ? {
            method: 'POST',
            body: op.body,
            headers: { 'Content-Type': 'application/json', 'Idempotency-Key': op.key },
          }
        : {}),
    })
    const data = await response.json().catch((e) => {
      if (timeout.aborted || signal.aborted) throw e
      return null
    })
    if (!response.ok) throw new ApiError(response.status, data?.detail)
    check(data && typeof data === 'object')
    return data
  } catch (e) {
    if (e instanceof ApiError) throw e
    throw new ApiError(signal.aborted ? -2 : timeout.aborted ? -1 : 0)
  }
}
const count = (x: number) => Number.isInteger(x) && x >= 0 && x <= 6
const hash = (s: unknown) => typeof s === 'string' && /^[a-f0-9]{64}$/.test(s)
const amount = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0
function validateExecution(d: { judge_mode: Mode; execution?: Execution; usage?: Usage }, task = false) {
  const e = d.execution
  const u = d.usage
  // Pre-R06 mock responses carry no call accounting.
  if (d.judge_mode === 'mock' && e === undefined && u === undefined) return
  check(e && d.judge_mode === e.judge_mode && count(e.call_limit))
  check(
    (d.judge_mode === 'mock' && e.model === 'fake' && e.protocol === 'none' && e.call_limit === 0) ||
      (d.judge_mode === 'simulated' && e.model === 'simulated-v1' && e.protocol === 'openai' &&
        [e.version, e.prompt_version].every(hash)) ||
      (task && d.judge_mode === 'live' && e.model === 'glm-5.3' && e.protocol === 'openai' &&
        (e.source === 'offline_test' || e.source === 'provider') &&
        typeof e.run_id === 'string' && /^[a-z0-9][a-z0-9_-]{0,63}$/.test(e.run_id) &&
        amount(e.budget_micro) && e.budget_micro <= 1000000 && amount(e.expires) &&
        typeof e.tree === 'string' && /^[a-f0-9]{40}$/.test(e.tree) &&
        (e.source === 'offline_test') === (e.tree === '0'.repeat(40)) &&
        [e.version, e.prompt_version, e.contract_sha256].every(hash) &&
        order.every(key => hash(e.prompts?.[key]))),
  )
  if (task) {
    check(u && [u.reserved, u.responses, u.unknown].every(count))
    check(u.reserved <= e.call_limit && u.responses <= u.reserved &&
      u.unknown <= u.reserved && u.reserved - u.unknown <= u.responses)
    check([u.known_input, u.known_output].every((n) => Number.isSafeInteger(n) && n >= 0))
    if (u.unknown === u.reserved) check(u.known_input === 0 && u.known_output === 0)
  }
}

export async function send(
  op: Operation,
  signal: AbortSignal,
): Promise<{ job_id: string; review_version?: number }> {
  const row = await request(op.url, signal, op)
  check(uuid.test(row.job_id))
  if (op.url === root) {
    validateExecution(row)
    check(row.total_items === 6)
  } else {
    const body = JSON.parse(op.body)
    check(
      op.url.startsWith(root + '/' + row.job_id + '/') &&
        row.review_version === body.expected_version + 1 &&
        row.action === (body.action ?? 'ADJUST'),
    )
  }
  return row
}
export async function health(signal: AbortSignal) {
  const data = await request('/health', signal)
  check(data.status === 'ok' && data.database === 'ok')
  validateExecution(data)
  return data.judge_mode as Mode
}
async function read(id: string, suffix: string, signal: AbortSignal) {
  check(uuid.test(id))
  const d = await request(root + '/' + id + suffix, signal)
  validateExecution(d, true)
  check(
    d.job_id === id.toLowerCase() &&
      d.total_items === 6 &&
      typeof d.title === 'string' &&
      Number.isInteger(d.review_version) &&
      d.review_version >= 0 &&
      d.review_version <= 7 &&
      count(d.max_reviews) &&
      count(d.effective_max_reviews),
  )
  return d
}
export async function progress(id: string, signal: AbortSignal): Promise<Progress> {
  const p: Progress = await read(id, '', signal)
  check(
    ['QUEUED', 'RUNNING', 'FAILED', 'PLANNED', 'BUDGET_INFEASIBLE'].includes(p.status) &&
      [p.completed_items, p.success_items, p.failed_items].every(count) &&
      p.completed_items === p.success_items + p.failed_items,
  )
  return p
}
function validateRows(d: Report | Workspace) {
  check(Array.isArray(d.items) && d.items.length === 6)
  validateCalls(d)
  for (const key of order) {
    const row = d.items.find((r) => r?.clause === key)
    const m = row?.machine
    check(
      m &&
        Array.isArray(m.spans) &&
        m.spans.every((s) => s && typeof s.quote === 'string' && typeof s.valid === 'boolean'),
    )
    check(
      (m.status === 'FAILED' && m.present === null) ||
        (m.status === 'SUCCEEDED' && ['present', 'absent', 'uncertain'].includes(m.present ?? '')),
    )
    check(m.confidence === null || Number.isFinite(m.confidence))
    check(row && (row.review_reason === null || typeof row.review_reason === 'string'))
    if (row.decision !== null) {
      const op = row.decision
      check(
        op &&
          ['CONFIRM', 'CORRECT'].includes(op.action) &&
          ['PRESENT', 'ABSENT'].includes(op.final_present) &&
          Array.isArray(op.evidence),
      )
      check(row.final_source === (op.action === 'CONFIRM' ? 'HUMAN_CONFIRMED' : 'HUMAN_CORRECTED'))
      check(
        op.evidence.every(
          (s) =>
            s && typeof s.quote === 'string' && Number.isInteger(s.start) && Number.isInteger(s.end),
        ),
      )
    } else check(row.final_source === null || row.final_source === 'AUTO')
  }
}
export function acceptVersion(version: number, floor: number) {
  check(version >= floor)
}
export async function workspace(id: string, signal: AbortSignal): Promise<Workspace> {
  const d: Workspace = await read(id, '/review', signal)
  validateRows(d)
  check(
    typeof d.contract_text === 'string' &&
      d.contract_text.length &&
      count(d.mandatory) &&
      count(d.shortfall),
  )
  const blocked = d.review_status === 'BUDGET_REQUIRED'
  check(
    d.can_adjust_budget === blocked &&
      d.items.every(
        (r) =>
          Object.hasOwn(statuses, r.review_status) &&
          typeof r.can_correct === 'boolean' &&
          typeof r.can_confirm === 'boolean' &&
          (blocked ? r.review_status === 'BUDGET_REQUIRED' : r.review_status !== 'BUDGET_REQUIRED'),
      ),
  )
  for (const i of d.items) {
    check(
      (i.review_status === 'AUTO') === (i.final_source === 'AUTO') &&
        (i.review_status === 'RESOLVED') === !!i.decision,
    )
    check(i.review_status === 'PENDING' || (!i.can_correct && !i.can_confirm))
  }
  const rows = (state: string) => d.items.filter((i) => i.review_status === state).length
  if (blocked) check(d.pending_reviews === null && d.required_reviews === null && d.shortfall > 0)
  else
    check(
      d.pending_reviews === rows('PENDING') &&
        d.completed_reviews === rows('RESOLVED') &&
        d.required_reviews === d.completed_reviews + d.pending_reviews &&
        d.review_status === (d.pending_reviews ? 'PENDING_REVIEW' : 'COMPLETED'),
    )
  return d
}
export async function report(id: string, signal: AbortSignal): Promise<Report> {
  const d: Report = await read(id, '/final-report', signal)
  validateRows(d)
  check(consistentReport(d))
  return d
}

// Complete snapshots are terminal for machine execution. Progress has no call rows.
function validateCalls(d: Report | Workspace) {
  function requireCall(ok: unknown): asserts ok {
    if (!ok) throw new ApiError(-3, 'inconsistent_calls')
  }
  const live = d.judge_mode === 'live'
  const mock = d.judge_mode === 'mock'
  if (!live) requireCall(d.cost === undefined)
  if (mock && !d.execution && d.items.every(r => r?.call === undefined)) return
  const ids = new Set<string>()
  let responses = 0, unknown = 0, input = 0, output = 0
  let estimated = 0, held = 0, cached = 0, misses = 0, unpriced = 0
  let stopped = false
  // Reserve order is ClauseKey order, not the UI sort order.
  const sequence: Clause[] = ['GOVERNING_LAW', 'CAP_ON_LIABILITY', 'UNCAP_LIABILITY',
    'ANTI_ASSIGNMENT', 'TERMINATION_FOR_CONVENIENCE', 'NOTICE_PERIOD_TO_TERMINATE_RENEWAL']
  for (const key of sequence) {
    const row = d.items.find(item => item?.clause === key)
    const c = row?.call
    const m = row?.machine
    requireCall(row && c && m && typeof c.usage_known === 'boolean')
    const idle = c.state === 'NONE' || c.state === 'SKIPPED'
    const reply = c.state === 'RESPONSE'
    const timed = reply || c.state === 'ERROR'
    requireCall(mock ? c.state === 'NONE' : timed || c.state === 'UNKNOWN' || c.state === 'SKIPPED')
    if (!mock && !reply) requireCall(m.status === 'FAILED')
    if (live && m.status === 'SUCCEEDED') requireCall(c.usage_known && c.output_tokens! <= 2048)
    if (!mock && c.state === 'UNKNOWN') requireCall(m.error_code === 'RESULT_UNKNOWN')
    if (!mock && m.status === 'FAILED') requireCall(typeof m.error_code === 'string' && m.error_code.length)
    if (m.status === 'SUCCEEDED') requireCall(m.error_code === null)
    if (idle) {
      requireCall([c.call_id, c.claim_version, c.reserved_at, c.prompt_hash].every(x => x === null))
    } else {
      requireCall(typeof c.call_id === 'string' && uuid.test(c.call_id) && !ids.has(c.call_id.toLowerCase()))
      ids.add(c.call_id.toLowerCase())
      requireCall(amount(c.claim_version) && c.claim_version > 0 && hash(c.prompt_hash))
      requireCall(typeof c.reserved_at === 'string' && Number.isFinite(Date.parse(c.reserved_at)))
      if (live) requireCall(d.execution!.prompts![row.clause] === c.prompt_hash)
      if (!c.usage_known) unknown++
    }
    requireCall(timed ? typeof c.latency_ms === 'number' && Number.isFinite(c.latency_ms) && c.latency_ms >= 0
      : c.latency_ms === null)
    if (reply) responses++
    if (c.usage_known) {
      requireCall(reply && amount(c.input_tokens) && amount(c.output_tokens))
      requireCall(c.input_tokens <= 2147483647 && c.output_tokens <= 2147483647)
      input += c.input_tokens
      output += c.output_tokens
    } else {
      requireCall(c.input_tokens === null && c.output_tokens === null && !(live && reply))
    }
    if (live) {
      requireCall(!stopped || idle)
      if (idle || !reply || (m.status === 'FAILED' && m.error_code !== 'INVALID_BUSINESS')) stopped = true
    }
    if (!live || idle) {
      requireCall([c.reserve_micro, c.estimated_micro, c.cached_tokens].every(x => x === undefined))
      continue
    }
    requireCall(unknown === (c.usage_known ? 0 : 1))
    requireCall(amount(c.reserve_micro) && c.reserve_micro > 0 && c.reserve_micro <= d.execution!.budget_micro! - estimated - held)
    if (c.usage_known) {
      requireCall(c.cached_tokens === null || (amount(c.cached_tokens) && c.cached_tokens <= c.input_tokens!))
      cached += c.cached_tokens ?? 0
    } else {
      requireCall(c.estimated_micro === null && c.cached_tokens === null)
    }
    // A valid counter pair alone cannot establish the applicable model price.
    if (c.estimated_micro === null) {
      requireCall(!c.usage_known || /^(MODEL_MISMATCH|HTTP_[0-9]{3}|TIMEOUT)$/.test(m.error_code ?? ''))
      unpriced++
      held += c.reserve_micro
      continue
    }
    requireCall(c.usage_known && m.error_code !== 'MODEL_MISMATCH')
    if (c.cached_tokens === null) misses++
    const fee = c.input_tokens! * 8 + c.output_tokens! * 28 - (c.cached_tokens ?? 0) * 6
    requireCall(c.estimated_micro === fee)
    if (fee > c.reserve_micro) stopped = true
    estimated += fee
  }
  const u = d.usage
  requireCall(u && u.reserved === ids.size && u.responses === responses && u.unknown === unknown &&
    u.known_input === input && u.known_output === output)
  if (live) {
    requireCall(stopped ? typeof d.stop_reason === 'string' && /^[A-Z0-9_]+$/.test(d.stop_reason)
      : d.stop_reason === null)
    const cost = d.cost
    requireCall(cost && cost.unpriced === unpriced && cost.estimated_micro === estimated && cost.held_micro === held &&
      cost.remaining_micro === d.execution!.budget_micro! - estimated - held && cost.bill_micro === null &&
      cost.known_cached === cached && cost.assumed_misses === misses)
  }
}
