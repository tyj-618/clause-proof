import { lengthOf, validText } from './evidence'
import type { Evidence, FinalItem, Report } from './model'

// Python str.split() treats U+001C–001F and U+0085 as whitespace, but not U+FEFF.
const normalize = (text: string) =>
  text
    .split(/[\p{White_Space}\u001c-\u001f]+/u)
    .filter(Boolean)
    .join(' ')

// A report has no contract_text. Only the server can check the slice against the full contract.
function validEvidence(e: Evidence, human: boolean): boolean {
  if (!e || typeof e !== 'object') return false
  const { start, end, quote } = e
  if (
    start === null ||
    end === null ||
    !Number.isInteger(start) ||
    !Number.isInteger(end) ||
    start < 0 ||
    end <= start ||
    end > 100000 ||
    typeof quote !== 'string'
  )
    return false

  if (human) {
    // Manual citations contain no machine metadata, especially no alternate display text.
    return (
      Object.keys(e).every((k) => ['start', 'end', 'quote'].includes(k)) &&
      validText(quote, 4000) &&
      lengthOf(quote) === end - start
    )
  }
  if (!('original_text' in e)) return false
  const original = e.original_text
  if (
    e.valid !== true ||
    !Number.isInteger(e.occurrences) ||
    e.occurrences < 1 ||
    typeof original !== 'string' ||
    !validText(original, 100000) ||
    lengthOf(original) !== end - start ||
    !validText(quote, Infinity)
  )
    return false
  return e.matched === 'exact'
    ? original === quote
    : e.matched === 'normalized' && normalize(quote) === normalize(original)
}

function sameEvidence(final: Evidence[], source: Evidence[], human: boolean) {
  return (
    final.length === source.length &&
    final.every((a, index) => {
      const b = source[index]
      if (a.start !== b.start || a.end !== b.end || a.quote !== b.quote) return false
      if (human) return validEvidence(b, true)
      return (
        'original_text' in a &&
        'original_text' in b &&
        a.original_text === b.original_text &&
        a.matched === b.matched &&
        a.valid === b.valid &&
        a.occurrences === b.occurrences
      )
    })
  )
}

function machineAgrees(row: FinalItem) {
  const { machine, final_present, final_evidence } = row
  return (
    machine.status === 'SUCCEEDED' &&
    machine.present === (final_present === 'PRESENT' ? 'present' : 'absent') &&
    sameEvidence(final_evidence, machine.spans, false)
  )
}

function consistentItem(row: FinalItem, id: string) {
  const { decision, final_source, final_present, final_evidence, review_route, review_reason } = row
  const corrected = final_source === 'HUMAN_CORRECTED'
  if (
    !Array.isArray(final_evidence) ||
    !['PRESENT', 'ABSENT'].includes(final_present) ||
    (final_present === 'PRESENT' ? final_evidence.length === 0 : final_evidence.length > 0) ||
    !final_evidence.every((e) => validEvidence(e, corrected))
  )
    return false

  if (final_source === 'AUTO') {
    return (
      decision === null && review_route === 'auto_pass' && review_reason === null && machineAgrees(row)
    )
  }
  if (
    !decision ||
    decision.job_id !== id ||
    decision.clause !== row.clause ||
    review_route !== 'to_human' ||
    !review_reason ||
    decision.final_present !== final_present ||
    !sameEvidence(final_evidence, decision.evidence, corrected)
  )
    return false

  if (final_source === 'HUMAN_CONFIRMED') {
    return (
      decision.action === 'CONFIRM' &&
      decision.note === null &&
      review_reason === 'CONFIDENCE' &&
      machineAgrees(row)
    )
  }
  return (
    corrected &&
    decision.action === 'CORRECT' &&
    typeof decision.note === 'string' &&
    validText(decision.note, 2000) &&
    final_evidence.length <= 10 &&
    new Set(final_evidence.map((e) => e.start + ':' + e.end)).size === final_evidence.length
  )
}

// api.read and validateRows already check job identity, six distinct clauses and shared wire types.
export function consistentReport(d: Report): boolean {
  const { required_reviews, completed_reviews, human, mandatory, extra, auto, confirmed, corrected } = d
  const adjustment = Number(d.effective_max_reviews > d.max_reviews)
  if (
    d.job_status !== 'PLANNED' ||
    d.review_status !== 'COMPLETED' ||
    d.pending_reviews !== 0 ||
    d.shortfall !== 0 ||
    ![required_reviews, completed_reviews, human, mandatory, extra, auto, confirmed, corrected].every(
      (n) => Number.isInteger(n) && n >= 0 && n <= d.total_items,
    ) ||
    human !== required_reviews ||
    human !== completed_reviews ||
    human !== d.effective_max_reviews ||
    auto + human !== d.total_items ||
    confirmed + corrected !== human ||
    mandatory + extra !== human ||
    d.effective_max_reviews < d.max_reviews ||
    (adjustment && mandatory <= d.max_reviews) ||
    d.review_version !== completed_reviews + adjustment
  )
    return false

  // A single optional adjustment occupies v1. Decisions use the remaining versions exactly once.
  const versions = new Set<number>()
  for (const item of d.items) {
    if (!consistentItem(item, d.job_id)) return false
    if (item.decision) {
      const v = item.decision.review_version
      if (!Number.isInteger(v) || v <= adjustment || v > d.review_version || versions.has(v))
        return false
      versions.add(v)
    }
  }
  const total = (source: FinalItem['final_source']) =>
    d.items.filter((i) => i.final_source === source).length
  return (
    auto === total('AUTO') &&
    confirmed === total('HUMAN_CONFIRMED') &&
    corrected === total('HUMAN_CORRECTED') &&
    extra === d.items.filter((i) => i.review_reason === 'CONFIDENCE').length
  )
}
