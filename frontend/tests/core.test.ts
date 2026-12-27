import { describe, it, expect, vi, afterEach } from 'vitest'
import { Offsets, hit, segments, validText, type Mark } from '../src/evidence'
import { acceptVersion, change, create, send, ApiError, report, progress } from '../src/api'
import { sequence } from '../src/session'

describe('Unicode boundaries', () => {
  it('English, 中文, supplementary planes, whitespace, combining and ZWJ preserve exact substrings', () => {
    for (const text of ['ABC', '中文 A', '🦊x🙂𝄞', 'a  \t\n\u2028\u2029\u0085b', 'e\u0301👩‍⚖️']) {
      const m = new Offsets(text)
      const chars = Array.from(text)
      for (let i = 0; i <= chars.length; i++) {
        const units = chars.slice(0, i).join('').length
        expect(m.unit(i)).toBe(units)
        expect(m.point(units)).toBe(i)
      }
      expect(m.citation(0, text.length)).toEqual({ start: 0, end: chars.length, quote: text })
    }
  })
  it('rejects split surrogate, bad interval, empty, whitespace and long evidence', () => {
    const m = new Offsets('🙂 \u0085\n')
    for (const [a, b] of [
      [0, 1],
      [1, 2],
      [0, 0],
      [2, 5],
      [5, 0],
      [-1, 2],
      [0, 6],
      [0, 1.5],
    ])
      expect(() => m.citation(a, b)).toThrow()
    expect(() => new Offsets('a'.repeat(4001)).citation(0, 4001)).toThrow()
    expect(() => m.unit(5)).toThrow()
  })
  it('normalized locates actual text and invalid evidence never highlights', () => {
    const m = new Offsets('🙂a  b')
    const span = {
      start: 1,
      end: 5,
      quote: 'a b',
      original_text: 'a  b',
      matched: 'normalized' as const,
      valid: true,
      occurrences: 1,
    }
    expect(hit(span, m)).toEqual({ start: 1, end: 5, quote: 'a  b' })
    expect(hit({ ...span, valid: false }, m)).toBeNull()
    expect(hit({ ...span, end: 4 }, m)).toBeNull()
  })
  it('overlap and adjacency keep full text with bounded nodes at 100k', () => {
    const text = '🙂'.repeat(100000)
    const m = new Offsets(text)
    const marks: Mark[] = [
      [0, 4],
      [2, 6],
      [6, 9],
      [99999, 100000],
    ].map(([start, end]) => ({ ...m.citation(2 * start, 2 * end), kind: 'machine' }))
    const parts = segments(m, marks, marks[1])
    expect(parts.map((s) => s.text).join('')).toBe(text)
    expect(
      parts
        .filter((s) => s.selected)
        .map((s) => s.text)
        .join(''),
    ).toBe('🙂'.repeat(4))
    expect(parts.length).toBe(6)
  })
  it('validates title and contract without stripping meaningful whitespace', () => {
    expect(validText('🙂'.repeat(200), 200)).toBe(true)
    expect(validText('🙂'.repeat(201), 200)).toBe(false)
    expect(validText('a'.repeat(100001), 100000)).toBe(false)
    for (const text of ['', '\n \u0085', '\ud800', 'x\0']) expect(validText(text, 200)).toBe(false)
  })
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})
describe('HTTP and read lifecycle', () => {
  const id = '20000000-0000-0000-0000-000000000001'
  const signal = new AbortController().signal
  it('freezes create, adjust and resolution identities across retries', async () => {
    const draft = { title: 'A', contract_text: '  B\n', max_reviews: 0 }
    const ops = [
      create(draft),
      change(id, { expected_version: 0, max_reviews: 2 }),
      change(id, { expected_version: 1, action: 'CONFIRM' }, 'ANTI_ASSIGNMENT'),
    ]
    draft.max_reviews = 2
    expect(JSON.parse(ops[0].body)).toEqual({ ...draft, max_reviews: 0 })
    expect(new Set([...ops, create(draft)].map((o) => o.key)).size).toBe(4)
    const mock = vi.fn().mockRejectedValue(Error())
    vi.stubGlobal('fetch', mock)
    for (const op of ops) {
      for (let i = 0; i < 2; i++) await expect(send(op, signal)).rejects.toMatchObject({ code: 0 })
      const [a, b] = mock.mock.calls.slice(-2)
      expect(a[0]).toBe(b[0])
      expect(a[1].headers).toEqual(b[1].headers)
      expect(a[1].body).toBe(b[1].body)
    }
  })
  it('rejects unknown completion and lower versions', async () => {
    vi.stubGlobal('fetch', async () =>
      Response.json({ review_status: 'COMPLETED', items: [], job_id: id }),
    )
    await expect(report(id, signal)).rejects.toMatchObject({ code: -3 })
    await expect(progress(id, signal)).rejects.toMatchObject({ code: -3 })
    expect(() => acceptVersion(1, 2)).toThrow(ApiError)
  })
  it('separates HTTP errors without leaking server details', async () => {
    const errors = new Set<string>()
    for (const code of [404, 409, 422, 503, 500]) {
      vi.stubGlobal('fetch', async () => Response.json({ detail: 'private' }, { status: code }))
      await expect(progress(id, signal)).rejects.toMatchObject({ code })
      errors.add(new ApiError(code).message)
    }
    expect(errors.size).toBe(5)
  })
  it('one in-flight poll, switch cancels stale response and unmount stops timers', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('document', { hidden: false })
    const poll = sequence()
    const seen: string[] = []
    const slow = vi.fn(async (s: AbortSignal) => {
      await new Promise((r) => setTimeout(r, 4500))
      if (!s.aborted) seen.push('old')
      return true
    })
    const fail = vi.fn()
    poll.start(slow, fail)
    await vi.advanceTimersByTimeAsync(3000)
    expect(slow).toHaveBeenCalledTimes(1)
    poll.start(async () => {
      seen.push('new')
      return true
    }, fail)
    await vi.advanceTimersByTimeAsync(1500)
    poll.stop()
    await vi.advanceTimersByTimeAsync(8000)
    expect(seen).toEqual(['new', 'new'])
    expect(fail).not.toHaveBeenCalled()
  })
})

it('distinguishes cancellation and deadline from connection errors', async () => {
  const abort = new AbortController()
  abort.abort()
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(Error('interrupted')))
  await expect(progress('20000000-0000-0000-0000-000000000001', abort.signal)).rejects.toMatchObject({
    code: -2,
  })
  const spy = vi.spyOn(AbortSignal, 'timeout').mockReturnValue(abort.signal)
  try {
    await expect(
      progress('20000000-0000-0000-0000-000000000001', new AbortController().signal),
    ).rejects.toMatchObject({ code: -1 })
  } finally {
    spy.mockRestore()
  }
})
