import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, report } from '../src/api'
import { order, type Citation, type FinalItem, type Report, type Span } from '../src/model'

const id = '20000000-0000-0000-0000-000000000001'
const exact: Span = {
  quote: 'Law',
  original_text: 'Law',
  start: 0,
  end: 3,
  matched: 'exact',
  valid: true,
  occurrences: 1,
}
const normalized: Span = {
  ...exact,
  quote: 'A B',
  original_text: 'A\u0085  B',
  matched: 'normalized',
  end: 5,
}
const citation = { start: 12, end: 15, quote: 'cap' }

// Mirror Snapshot.describe with small synthetic quotes. Separate wire copies are intentional.
function confirm(row: FinalItem, version: number) {
  row.review_route = 'to_human'
  row.review_reason = 'CONFIDENCE'
  row.final_source = 'HUMAN_CONFIRMED'
  row.decision = {
    job_id: id,
    clause: row.clause,
    review_version: version,
    action: 'CONFIRM',
    final_present: row.final_present,
    evidence: structuredClone(row.machine.spans),
    note: null,
  }
}
function correct(row: FinalItem, evidence: Citation[]) {
  row.review_route = 'to_human'
  row.review_reason = 'uncertain'
  row.final_source = 'HUMAN_CORRECTED'
  row.final_present = evidence.length ? 'PRESENT' : 'ABSENT'
  row.final_evidence = structuredClone(evidence)
  row.decision = {
    job_id: id,
    clause: row.clause,
    review_version: 2,
    action: 'CORRECT',
    note: 'Reviewed',
    final_present: row.final_present,
    evidence: structuredClone(evidence),
  }
}
function fixture(): Report {
  const items = order.map((clause): FinalItem => ({
    clause,
    machine: { status: 'SUCCEEDED', present: 'absent', confidence: 0.9, error_code: null, spans: [] },
    review_route: 'auto_pass',
    review_reason: null,
    decision: null,
    final_source: 'AUTO',
    final_present: 'ABSENT',
    final_evidence: [],
  }))
  const [law, anti, cap] = items
  law.machine.present = 'present'
  law.machine.spans = [{ ...exact }]
  law.final_present = 'PRESENT'
  law.final_evidence = [{ ...exact }]
  confirm(anti, 1)
  cap.machine.present = 'uncertain'
  correct(cap, [citation])
  return {
    job_id: id,
    title: 'Synthetic',
    judge_mode: 'mock',
    job_status: 'PLANNED',
    review_status: 'COMPLETED',
    max_reviews: 2,
    effective_max_reviews: 2,
    total_items: 6,
    mandatory: 1,
    extra: 1,
    shortfall: 0,
    required_reviews: 2,
    completed_reviews: 2,
    pending_reviews: 0,
    review_version: 2,
    auto: 4,
    human: 2,
    confirmed: 1,
    corrected: 1,
    items,
  }
}
function load(data: Report) {
  vi.stubGlobal('fetch', async () => Response.json(data))
  return report(id, new AbortController().signal)
}
afterEach(() => {
  vi.unstubAllGlobals()
})
async function rejects(d: Report) {
  // Record only the error code on failure, not a raw report.
  const result = await load(d).then(
    () => 'accepted',
    (e) => (e instanceof ApiError ? e.code : 'unexpected error'),
  )
  expect(result).toBe(-3)
}

describe('CP-R05-001 final report contract', () => {
  const faults: [string, (d: Report) => void][] = [
    [
      '01 A corrected PRESENT vs ABSENT',
      (d) => {
        d.items[2].final_present = 'ABSENT'
      },
    ],
    [
      '02 corrected ABSENT vs PRESENT',
      (d) => {
        d.items[2].decision!.final_present = 'ABSENT'
        d.items[2].decision!.evidence = []
      },
    ],
    [
      '03 B PRESENT without evidence',
      (d) => {
        d.items[2].final_evidence = []
      },
    ],
    [
      '04 ABSENT with evidence',
      (d) => {
        correct(d.items[2], [])
        d.items[2].final_evidence = [citation]
      },
    ],
    [
      '05 decision evidence drift',
      (d) => {
        d.items[2].decision!.evidence[0].quote = 'fee'
      },
    ],
    [
      '06 AUTO contradicts machine',
      (d) => {
        d.items[0].final_present = 'ABSENT'
        d.items[0].final_evidence = []
      },
    ],
    [
      '07 uncertain AUTO',
      (d) => {
        d.items[3].machine.present = 'uncertain'
      },
    ],
    [
      '07 failed AUTO',
      (d) => {
        d.items[3].machine = {
          status: 'FAILED',
          error_code: 'MODEL_FAILURE',
          present: null,
          confidence: null,
          spans: [],
        }
      },
    ],
    [
      '08 CONFIRM contradicts machine',
      (d) => {
        d.items[1].machine.present = 'present'
        d.items[1].machine.spans = [exact]
      },
    ],
    [
      '09 C completed but pending',
      (d) => {
        d.pending_reviews = 1
      },
    ],
    [
      '10 inconsistent completed count',
      (d) => {
        d.completed_reviews = 1
      },
    ],
    [
      '11 mandatory + extra',
      (d) => {
        d.extra = 0
      },
    ],
    [
      '12 effective budget',
      (d) => {
        d.effective_max_reviews = 3
      },
    ],
    [
      '13 source counts',
      (d) => {
        d.corrected = 0
        d.confirmed = 2
      },
    ],
    [
      '13 review version',
      (d) => {
        d.review_version = 3
      },
    ],
    [
      '15 wrong job',
      (d) => {
        d.items[1].decision!.job_id = '20000000-0000-0000-0000-000000000002'
      },
    ],
    [
      '15 wrong clause',
      (d) => {
        d.items[2].decision!.clause = 'ANTI_ASSIGNMENT'
      },
    ],
  ]
  it.each(faults)('D01-%s', async (_, mutate) => {
    const d = fixture()
    mutate(d)
    await rejects(d)
  })
  it('D01-14 invalid intervals and text even when both evidence arrays agree', async () => {
    for (const edit of [
      { start: -1 },
      { start: 15 },
      { end: 10 },
      { end: 15.5 },
      { start: 99998, end: 100001 },
      { quote: '    ' },
      { quote: '\u0085\t ' },
      { quote: '\0ab' },
      { quote: '\ud800ab' },
      { quote: '🙂a' },
    ]) {
      const d = fixture()
      correct(d.items[2], [{ ...citation, ...edit }])
      await rejects(d)
    }
  })
  it('rejects inconsistent job, budget and count fields', async () => {
    for (const edit of [
      { job_status: 'FAILED' },
      { shortfall: 1 },
      { mandatory: -1, extra: 3 },
      { mandatory: 0.5, extra: 1.5 },
      { max_reviews: 3 },
      { required_reviews: null },
      { pending_reviews: false },
      { review_version: 0 },
    ]) {
      await rejects(Object.assign(fixture(), edit))
    }
  })
  it('rejects machine evidence drift, invalid hits and mismatched normalized text', async () => {
    const d = fixture()
    d.items[0].final_evidence = [{ ...exact, occurrences: 2 }]
    await rejects(d)
    for (const span of [
      { ...exact, valid: false },
      { ...exact, end: 4 },
      { ...normalized, quote: 'A C' },
      { ...exact, original_text: 'Fee' },
    ]) {
      d.items[0].machine.spans = [span]
      d.items[0].final_evidence = [span]
      await rejects(d)
    }
  })
  it('rejects invalid correction notes, duplicate ranges and substituted displayed text', async () => {
    const d = fixture()
    for (const note of [' ', 'a'.repeat(2001), 'x\0', '\udfff']) {
      d.items[2].decision!.note = note
      await rejects(d)
    }
    correct(d.items[2], [citation, citation])
    await rejects(d)
    correct(d.items[2], [citation])
    Object.assign(d.items[2].final_evidence[0], { original_text: 'Not the human quote' })
    await rejects(d)
  })
  it('D01-16 zero human', async () => {
    const d = fixture()
    for (const row of d.items.slice(1, 3)) {
      row.machine.present = 'absent'
      row.decision = null
      row.review_route = 'auto_pass'
      row.review_reason = null
      row.final_source = 'AUTO'
      row.final_present = 'ABSENT'
      row.final_evidence = []
    }
    Object.assign(d, {
      mandatory: 0,
      extra: 0,
      max_reviews: 0,
      effective_max_reviews: 0,
      required_reviews: 0,
      completed_reviews: 0,
      review_version: 0,
      human: 0,
      auto: 6,
      confirmed: 0,
      corrected: 0,
    })
    expect(await load(d)).toEqual(d)
  })
  it('D01-17 all human, maximum version after budget adjustment', async () => {
    const d = fixture()
    Object.assign(d, {
      max_reviews: 0,
      effective_max_reviews: 6,
      required_reviews: 6,
      completed_reviews: 6,
      human: 6,
      auto: 0,
      confirmed: 5,
      extra: 5,
      review_version: 7,
    })
    d.items.forEach((row, i) => {
      if (i === 2) row.decision!.review_version = 4
      else confirm(row, i + 2)
    })
    expect(await load(d)).toEqual(d)
  })
  it('D01-18 adjusted budget', async () => {
    const d = fixture()
    d.max_reviews = 0
    d.review_version = 3
    for (const row of d.items) if (row.decision) row.decision.review_version++
    expect(await load(d)).toEqual(d)
  })
  it('D01-19/20 normalized AUTO and CONFIRM, different object key order', async () => {
    const d = fixture()
    for (const row of d.items.slice(0, 2)) {
      row.machine.present = 'present'
      row.machine.spans = [normalized]
      row.final_present = 'PRESENT'
      row.final_evidence = [Object.fromEntries(Object.entries(normalized).reverse()) as Span]
    }
    confirm(d.items[1], 1)
    expect(await load(d)).toEqual(d)
  })
  it('D01-21/23 uncertain or failed machine corrected with emoji', async () => {
    const d = fixture()
    correct(d.items[2], [{ start: 99998, end: 100000, quote: '🙂A' }])
    expect(await load(d)).toEqual(d)
    d.items[2].machine = {
      status: 'FAILED',
      present: null,
      error_code: 'MODEL_FAILURE',
      confidence: null,
      spans: [],
    }
    d.items[2].review_reason = 'llm_error'
    expect(await load(d)).toEqual(d)
  })
  it('D01-22 corrected absent, or same conclusion with replacement evidence', async () => {
    const d = fixture()
    correct(d.items[2], [])
    expect(await load(d)).toEqual(d)
    correct(d.items[2], [citation])
    d.items[2].machine.present = 'present'
    d.items[2].machine.spans = [exact]
    d.items[2].review_reason = 'CONFIDENCE'
    d.mandatory = 0
    d.extra = 2
    expect(await load(d)).toEqual(d)
  })
})

describe('offline execution identity', () => {
  function simulated() {
    const d = fixture()
    d.judge_mode = 'simulated'
    d.execution = {
      judge_mode: 'simulated', model: 'simulated-v1', protocol: 'openai',
      version: '1'.repeat(64), prompt_version: '2'.repeat(64), call_limit: 6,
    }
    d.usage = { reserved: 6, responses: 6, known_input: 500, known_output: 100, unknown: 1 }
    return d
  }
  it('keeps D01 evidence and ownership checks for simulated responses', async () => {
    const d = simulated()
    expect(await load(d)).toEqual(d)
    d.items[0].final_evidence[0].quote = 'wrong'
    await rejects(d)
    const other = simulated()
    other.items[1].decision!.job_id = 'another'
    await rejects(other)
  })
  it('rejects unknown modes, mismatched identities and impossible usage', async () => {
    await rejects({ ...fixture(), judge_mode: 'live' } as unknown as Report)
    const d = simulated()
    await rejects({ ...d, judge_mode: 'mock' })
    await rejects({ ...d, usage: undefined })
    for (const invalid of [{ reserved: 7 }, { unknown: -1 }, { known_output: true }, { responses: 0 }])
      await rejects({ ...d, usage: { ...d.usage, ...invalid } } as Report)
  })
})
