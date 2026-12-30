import { describe, it, expect } from 'vitest'
import {
  STATUS_CODES, STATUS_STYLE, EXAMPLE_RSIDS, parseGenesByTrait, splitList, splitGenes,
  formatDistance, formatPip, formatP, renderMarkdown,
} from '../../src/utils/geneEvidence.js'

describe('status constants', () => {
  it('every status has a full style', () => {
    for (const s of [...STATUS_CODES, 'none']) {
      expect(Object.keys(STATUS_STYLE[s]).sort()).toEqual(['accent', 'activeCard', 'badge', 'text'])
    }
  })
  it('example rsIDs are one per line and valid', () => {
    const lines = EXAMPLE_RSIDS.split('\n')
    expect(lines.length).toBe(10)
    expect(lines.every(l => /^rs\d+$/.test(l))).toBe(true)
  })
})

describe('list parsing', () => {
  it('parseGenesByTrait', () => {
    expect(parseGenesByTrait('TCF7L2: type 2 diabetes; HbA1c | ADRA2A')).toEqual([
      { gene: 'TCF7L2', traits: ['type 2 diabetes', 'HbA1c'] },
      { gene: 'ADRA2A', traits: [] },
    ])
    expect(parseGenesByTrait('')).toEqual([])
    expect(parseGenesByTrait(null)).toEqual([])
  })
  it('splitList and splitGenes drop blanks', () => {
    expect(splitList('a; ; b')).toEqual(['a', 'b'])
    expect(splitList('a|b', '|')).toEqual(['a', 'b'])
    expect(splitGenes('APOE, ,TOMM40')).toEqual(['APOE', 'TOMM40'])
    expect(splitGenes(undefined)).toEqual([])
  })
})

describe('formatDistance', () => {
  it.each([
    [null, ''], [undefined, ''], [0, '0 bp'], [999, '999 bp'], [1000, '1.0 kb'], [9_999, '10.0 kb'],
    [10_000, '10 kb'], [999_499, '999 kb'], [1_000_000, '1.00 Mb'], [2_345_678, '2.35 Mb'],
  ])('%s -> %s', (bp, out) => expect(formatDistance(bp)).toBe(out))
})

describe('formatPip', () => {
  it.each([
    [null, ''], [1, '1.00'], [0.995, '1.00'], [0.5, '0.50'], [0.1, '0.10'], [0.05, '0.050'], [0.0009, '<0.001'], [0, '<0.001'],
  ])('%s -> %s', (p, out) => expect(formatPip(p)).toBe(out))
})

describe('formatP', () => {
  it.each([
    [null, ''], [0, '<1e-300'], [3e-8, '3×10⁻⁸'], [1.2e-120, '1×10⁻¹²⁰'], [5e-5, '5×10⁻⁵'],
  ])('%s -> %s', (p, out) => expect(formatP(p)).toBe(out))
})

describe('renderMarkdown', () => {
  it('renders headings, paragraphs, lists and bold', () => {
    const html = renderMarkdown('# Title\n\nSome **bold**\ntext.\n\n- one\n  continued\n- two\n\n### Small')
    expect(html).toBe([
      '<h3>Title</h3>',
      '<p>Some <strong>bold</strong> text.</p>',
      '<ul><li>one continued</li><li>two</li></ul>',
      '<h5>Small</h5>',
    ].join('\n'))
  })
  it('escapes HTML', () => {
    expect(renderMarkdown('<script>alert(1)</script> & co')).toBe('<p>&lt;script&gt;alert(1)&lt;/script&gt; &amp; co</p>')
  })
})
