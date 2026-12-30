// Helpers for the Gene Evidence page (GeneEvidenceView.vue).

export const STATUS_CODES = ['A', 'B', 'C', 'D', 'E', 'F']

// One colour per status, used everywhere (cards, badges, row accents).
// Badges are rendered with a `border`; `badge` supplies its colour/style.
// Strength is carried by fill as well as hue: A–C solid, D–F light/outlined,
// and the letter is always shown, so nothing relies on red vs green.
// Class strings are written out in full so Tailwind's JIT keeps them.
export const STATUS_STYLE = {
  A: { badge: 'bg-teal-700 text-white border-teal-700',          accent: 'bg-teal-700',  text: 'text-teal-800',  activeCard: 'ring-2 ring-teal-700 bg-teal-50' },
  B: { badge: 'bg-sky-700 text-white border-sky-700',            accent: 'bg-sky-700',   text: 'text-sky-800',   activeCard: 'ring-2 ring-sky-700 bg-sky-50' },
  C: { badge: 'bg-amber-700 text-white border-amber-700',        accent: 'bg-amber-700', text: 'text-amber-800', activeCard: 'ring-2 ring-amber-700 bg-amber-50' },
  D: { badge: 'bg-slate-200 text-slate-800 border-slate-300',      accent: 'bg-slate-400', text: 'text-slate-700', activeCard: 'ring-2 ring-slate-500 bg-slate-100' },
  E: { badge: 'bg-white text-slate-600 border-slate-400',          accent: 'bg-slate-300', text: 'text-slate-600', activeCard: 'ring-2 ring-slate-400 bg-slate-50' },
  F: { badge: 'bg-white text-slate-500 border-slate-400 border-dashed', accent: 'bg-slate-200', text: 'text-slate-500', activeCard: 'ring-2 ring-slate-400 bg-slate-50' },
  none: { badge: 'bg-slate-50 text-slate-400 border-slate-200',    accent: 'bg-slate-100', text: 'text-slate-400', activeCard: 'ring-2 ring-slate-300 bg-slate-50' },
}

// Made-up demo IDs (scripts/make_sample_data.py), covering every status.
export const EXAMPLE_RSIDS = [
  'rs9900000001', 'rs9900000002', 'rs9900000003', 'rs9900000004', 'rs9900000005', 'rs9900000006',
  'rs9900000007', 'rs9900000008', 'rs9900000009', 'rs9900000010',
].join('\n')

// "GENE: trait; trait | GENE2: trait" → [{ gene, traits: [...] }]
export function parseGenesByTrait(s) {
  if (!s) return []
  return s.split(' | ').map(part => {
    const i = part.indexOf(': ')
    if (i === -1) return { gene: part.trim(), traits: [] }
    return { gene: part.slice(0, i).trim(), traits: splitList(part.slice(i + 2)) }
  })
}

export function splitList(s, sep = '; ') {
  return s ? s.split(sep).map(t => t.trim()).filter(Boolean) : []
}

export function splitGenes(s) {
  return s ? s.split(',').map(t => t.trim()).filter(Boolean) : []
}

export function formatDistance(bp) {
  if (bp === null || bp === undefined) return ''
  if (bp < 1000) return `${bp} bp`
  if (bp < 1_000_000) return `${(bp / 1000).toFixed(bp < 10_000 ? 1 : 0)} kb`
  return `${(bp / 1_000_000).toFixed(2)} Mb`
}

export function formatPip(p) {
  if (p === null || p === undefined) return ''
  if (p >= 0.995) return '1.00'
  if (p < 0.001) return '<0.001'
  return p < 0.1 ? p.toFixed(3) : p.toFixed(2)
}

export function formatP(p) {
  if (p === null || p === undefined) return ''
  if (p === 0) return '<1e-300'
  return p.toExponential(0).replace('e', '×10^').replace('^-', '⁻').replace(/\d+$/, d =>
    [...d].map(c => '⁰¹²³⁴⁵⁶⁷⁸⁹'[+c]).join(''))
}

// Minimal Markdown → HTML for our own help text (docs/gene-evidence.md):
// headings, paragraphs, bullet lists, **bold**. Input is escaped first.
export function renderMarkdown(md) {
  const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  const inline = s => esc(s).replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
  const out = []
  let para = [], list = []
  const flushPara = () => { if (para.length) { out.push(`<p>${inline(para.join(' '))}</p>`); para = [] } }
  const flushList = () => { if (list.length) { out.push(`<ul>${list.map(li => `<li>${inline(li)}</li>`).join('')}</ul>`); list = [] } }
  for (const raw of md.split('\n')) {
    const line = raw.trim()
    if (!line) { flushPara(); flushList(); continue }
    const h = line.match(/^(#{1,3})\s+(.*)$/)
    if (h) { flushPara(); flushList(); out.push(`<h${h[1].length + 2}>${inline(h[2])}</h${h[1].length + 2}>`); continue }
    if (line.startsWith('- ')) { flushPara(); list.push(line.slice(2)); continue }
    if (list.length) { list[list.length - 1] += ' ' + line; continue }
    para.push(line)
  }
  flushPara(); flushList()
  return out.join('\n')
}
