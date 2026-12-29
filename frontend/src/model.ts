export const clauses = {
  GOVERNING_LAW: ['适用法律', 'Governing Law'],
  ANTI_ASSIGNMENT: ['禁止转让', 'Anti-Assignment'],
  CAP_ON_LIABILITY: ['责任上限', 'Cap on Liability'],
  UNCAP_LIABILITY: ['无限责任', 'Uncapped Liability'],
  TERMINATION_FOR_CONVENIENCE: ['任意终止权', 'Termination for Convenience'],
  NOTICE_PERIOD_TO_TERMINATE_RENEWAL: ['终止续约通知期', 'Notice Period to Terminate Renewal'],
} as const
export type Clause = keyof typeof clauses
export const order = Object.keys(clauses) as Clause[]
export const labels = {
  present: '存在',
  absent: '不存在',
  uncertain: '无法确定',
  PRESENT: '存在',
  ABSENT: '不存在',
}
export const sources = { AUTO: '自动通过', HUMAN_CONFIRMED: '人工确认', HUMAN_CORRECTED: '人工纠正' }
export const statuses = {
  PENDING: '待复核',
  AUTO: '自动通过',
  RESOLVED: '人工已完成',
  BUDGET_REQUIRED: '待分配',
}
const reasons: Record<string, string> = {
  CONFIDENCE: '按置信度排序，分配人工复核',
  uncertain: '机器无法确定，须人工判断',
  mixed_invalid: '部分引用无法定位',
  all_invalid: '全部引用无效',
  llm_error: '机器执行失败',
  low_confidence: '置信度不足',
}
export const reason = (s: string | null) => (s ? (reasons[s] ?? s) : '无需人工复核')
export const confidence = (c: number | null) => (c === null ? '—' : Number((c * 100).toFixed(2)) + '%')
export type Citation = { quote: string; start: number; end: number }
export type Span = {
  quote: string
  valid: boolean
  matched: 'exact' | 'normalized' | 'none'
  start: number | null
  end: number | null
  original_text: string | null
  occurrences: number
}
export type Evidence = Span | Citation
export type Verdict = 'PRESENT' | 'ABSENT'
export type Machine = {
  status: 'SUCCEEDED' | 'FAILED'
  present: 'present' | 'absent' | 'uncertain' | null
  confidence: number | null
  spans: Span[]
  error_code: string | null
}
export type Decision = {
  job_id: string
  clause: Clause
  review_version: number
  action: 'CONFIRM' | 'CORRECT'
  note: string | null
  final_present: Verdict
  evidence: Evidence[]
}
type Call = {
  state: string
  call_id: string | null
  claim_version: number | null
  reserved_at: string | null
  prompt_hash: string | null
  latency_ms: number | null
  usage_known: boolean
  input_tokens: number | null
  output_tokens: number | null
  cached_tokens?: number | null
  reserve_micro?: number
  estimated_micro?: number | null
}
type Cost = {
  estimated_micro: number
  remaining_micro: number
  held_micro: number
  unpriced: number
  known_cached: number
  assumed_misses: number
  bill_micro: null
}
type Row = {
  call?: Call
  clause: Clause
  machine: Machine
  review_reason: string | null
  decision: Decision | null
  final_source: keyof typeof sources | null
}
export type Item = Row & {
  can_confirm: boolean
  can_correct: boolean
  review_status: keyof typeof statuses
}
export type FinalItem = Row & {
  review_route: 'auto_pass' | 'to_human'
  final_source: keyof typeof sources
  final_present: Verdict
  final_evidence: Evidence[]
}
export type Mode = 'mock' | 'simulated' | 'live'
export type Execution = {
  judge_mode: Mode
  model: string
  protocol: string
  version: string
  prompt_version: string
  call_limit: number
  run_id?: string
  source?: 'offline_test' | 'provider'
  prompts?: Record<Clause, string>
  budget_micro?: number
  tree?: string
  expires?: number
  contract_sha256?: string
}
export type Usage = {
  reserved: number
  responses: number
  known_input: number
  known_output: number
  unknown: number
}

export function executionSummary(job: Base) {
  if (job.judge_mode === 'mock') return '本地 Mock · 无协议调用'
  const u = job.usage!
  if (job.judge_mode === 'live') {
    const test = job.execution!.source === 'offline_test'
    const cost = job.cost
    const money = (micro: number) => '¥' + (micro / 1000000).toFixed(6)
    return [
      test ? '受控协议离线替身' : '供应商协议返回',
      job.execution!.model,
      '已占名额 ' + u.reserved + '/' + job.execution!.call_limit,
      (test ? '已知模拟' : '已知') + ' Token 输入 ' + u.known_input + ' / 输出 ' + u.known_output,
      '用量未知 ' + u.unknown + ' 项',
      cost && cost.unpriced < u.reserved &&
        (test ? '已知模拟估算小计 ' : '已知估算小计（非账单）') + money(cost.estimated_micro),
      cost && cost.assumed_misses > 0 && '缺缓存明细按未命中估算 ' + cost.assumed_misses + ' 项',
      cost && cost.unpriced > 0 &&
        '总费用未知，' + cost.unpriced + ' 项无法估算，预留 ' + money(cost.held_micro),
      cost && '剩余预算 ' + money(cost.remaining_micro),
      cost && (test ? '离线无实际扣费' : '实际账单未知'),
      job.stop_reason && '已停止 ' + job.stop_reason,
    ].filter(Boolean).join(' · ')
  }
  return [
    '离线协议模拟 · ' + job.execution!.model,
    '已占名额 ' + u.reserved + '/' + job.execution!.call_limit,
    '已知模拟 Token 输入 ' + u.known_input + ' / 输出 ' + u.known_output,
    '用量未知 ' + u.unknown + ' 项',
  ].join(' · ')
}

type Base = {
  job_id: string
  title: string
  total_items: number
  review_version: number
  max_reviews: number
  effective_max_reviews: number
  judge_mode: Mode
  execution?: Execution
  usage?: Usage
  cost?: Cost
  stop_reason?: string | null
}
export type Progress = Base & {
  status: 'QUEUED' | 'RUNNING' | 'FAILED' | 'PLANNED' | 'BUDGET_INFEASIBLE'
  completed_items: number
  success_items: number
  failed_items: number
}
export type Workspace = Base & {
  contract_text: string
  can_adjust_budget: boolean
  review_status: 'BUDGET_REQUIRED' | 'PENDING_REVIEW' | 'COMPLETED'
  mandatory: number
  shortfall: number
  required_reviews: number | null
  pending_reviews: number | null
  completed_reviews: number
  items: Item[]
}
export type Report = Base & {
  job_status: 'PLANNED'
  mandatory: number
  extra: number
  shortfall: number
  required_reviews: number
  completed_reviews: number
  pending_reviews: number
  auto: number
  human: number
  confirmed: number
  corrected: number
  review_status: 'COMPLETED'
  items: FinalItem[]
}
export type Submission = { title: string; contract_text: string; max_reviews: number }
export type Change = { expected_version: number } & (
  | { max_reviews: number }
  | { action: 'CONFIRM' }
  | { action: 'CORRECT'; note: string; present: Verdict; evidence?: Citation[] }
)
export const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i
