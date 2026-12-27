import type { Citation, Span } from './model'
export const lengthOf = (s: string) => Array.from(s).length
export const validText = (s: string, max: number) =>
  lengthOf(s) <= max && /[^\p{White_Space}\u001c-\u001f]/u.test(s) && !/[\u0000\ud800-\udfff]/u.test(s)

// Index only scalar boundaries. A UTF-16 offset inside a surrogate pair has no entry.
export class Offsets {
  private readonly units = [0]
  private readonly points: number[] = []
  constructor(readonly text: string) {
    let u = 0
    this.points[0] = 0
    for (const char of text) {
      u += char.length
      this.points[u] = this.units.length
      this.units.push(u)
    }
  }
  unit(cp: number) {
    if (!Number.isInteger(cp) || this.units[cp] === undefined) throw RangeError('原文区间越界')
    return this.units[cp]
  }
  point(u: number) {
    if (!Number.isInteger(u) || this.points[u] === undefined) throw RangeError('请选择完整字符')
    return this.points[u]
  }
  citation(a: number, b: number): Citation {
    const start = this.point(a),
      end = this.point(b)
    const quote = this.text.slice(a, b)
    if (start >= end || !validText(quote, 4000)) throw RangeError('请选取 1–4000 个字符的非空白原文')
    return { start, end, quote }
  }
}
export function readRange(root: HTMLElement, range: Range, map: Offsets) {
  if (
    !root.contains(range.startContainer) ||
    !root.contains(range.endContainer) ||
    root.textContent !== map.text
  )
    throw RangeError('请仅选择合同正文')
  // DOM Range already orders backward selections. Prefixes include only text in the reader.
  function prefix(node: Node, offset: number) {
    const r = root.ownerDocument.createRange()
    r.selectNodeContents(root)
    r.setEnd(node, offset)
    return r.toString().length
  }
  return map.citation(
    prefix(range.startContainer, range.startOffset),
    prefix(range.endContainer, range.endOffset),
  )
}
export function hit(s: Span, map: Offsets): Citation | null {
  if (!s.valid || s.start === null || s.end === null || !['exact', 'normalized'].includes(s.matched))
    return null
  try {
    const actual = map.text.slice(map.unit(s.start), map.unit(s.end))
    if (!actual || actual !== s.original_text || (s.matched === 'exact' && actual !== s.quote))
      return null
    return { start: s.start, end: s.end, quote: actual }
  } catch {
    return null
  }
}
export type Mark = Citation & { kind: 'machine' | 'human' }
export function segments(map: Offsets, marks: Mark[], active?: Mark) {
  const cuts = new Set([0, map.text.length])
  for (const m of marks) {
    cuts.add(map.unit(m.start))
    cuts.add(map.unit(m.end))
  }
  const points = [...cuts].sort((a, b) => a - b)
  return points.slice(1).map((end, i) => {
    const start = points[i]
    const covers = (m: Mark) => map.unit(m.start) <= start && end <= map.unit(m.end)
    const selected = active && covers(active)
    const kind = selected ? active.kind : marks.find(covers)?.kind
    return { start, text: map.text.slice(start, end), kind, selected }
  })
}
