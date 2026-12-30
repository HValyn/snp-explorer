import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useVariantStore } from '../../src/stores/variantStore.js'
import { useVariantDetailStore } from '../../src/stores/variantDetailStore.js'

function variant(rsid, { common, functional, genes, sources } = {}) {
  const data = {}
  if (common) data.common = common
  if (functional) data.functional = functional
  if (genes) data.genes = genes
  return { type: 'variant_found', rsid, payload: { rsid, sources_found: sources ?? ['dbSNP'], data } }
}

const APOE = variant('rs429358', {
  common: { chrom: 'chr19', GnomAD_MAF: 0.15, TOPMED_MAF: 0.155 },
  functional: { genename: 'APOE;APOE', clinvar_clnsig: 'Pathogenic/Likely_pathogenic' },
  genes: ['APOE'], sources: ['dbSNP', 'ClinVar', 'dbNSFP'],
})
const BRCA = variant('rs200', {
  functional: { genename: 'BRCA1', clinvar_clnsig: 'Benign|risk_factor' }, sources: ['dbNSFP'],
})
const INTRONIC = variant('rs300', { common: { GnomAD_MAF: '0.004' }, genes: ['MCM6'] })
const ALL = [APOE, BRCA, INTRONIC]
const ids = vs => vs.map(v => v.rsid)

const NO_FILTER = {
  clinical_significance: [], missing_databases: [], present_databases: [],
  maf_threshold: null, maf_min: null, min_cadd: null, genes: [],
}

// A fetch Response whose body streams the given string chunks.
function streamResponse(chunks) {
  const enc = new TextEncoder()
  let i = 0
  return {
    body: {
      getReader: () => ({
        read: async () => (i < chunks.length ? { done: false, value: enc.encode(chunks[i++]) } : { done: true }),
      }),
    },
  }
}
const sse = obj => `data: ${JSON.stringify(obj)}\n\n`

beforeEach(() => setActivePinia(createPinia()))
afterEach(() => vi.unstubAllGlobals())

describe('variantStore helpers', () => {
  it('getMaxMaf takes the max and returns null when unknown', () => {
    const s = useVariantStore()
    expect(s.getMaxMaf(APOE)).toBe(0.155)
    expect(s.getMaxMaf(INTRONIC)).toBe(0.004)
    expect(s.getMaxMaf(BRCA)).toBeNull()
  })
  it('clinvarTerms splits like the backend', () => {
    const s = useVariantStore()
    expect(s.clinvarTerms('Pathogenic/Likely_pathogenic|risk_factor')).toEqual(['pathogenic', 'likely pathogenic', 'risk factor'])
    expect(s.clinvarTerms(null)).toEqual([])
  })
})

describe('variantStore filters', () => {
  let s
  beforeEach(() => {
    s = useVariantStore()
    s.variants = [...ALL]
    s.filteredVariants = [...ALL]
  })

  it('no filter keeps everything', () => {
    s.applyLocalFilters({ ...NO_FILTER })
    expect(ids(s.filteredVariants)).toEqual(ids(ALL))
    expect(s.isFiltered).toBe(false)
  })

  it('clinical significance matches any term of a combined call', () => {
    s.applyLocalFilters({ ...NO_FILTER, clinical_significance: ['Pathogenic'] }, 'pathogenic only')
    expect(ids(s.filteredVariants)).toEqual(['rs429358'])
    expect(s.isFiltered).toBe(true)
    expect(s.activeFilterDescription).toBe('pathogenic only')
    expect(ids(s.chatContexts.custom.variants)).toEqual(['rs429358'])
  })

  it('missing / present databases', () => {
    s.applyLocalFilters({ ...NO_FILTER, missing_databases: ['ClinVar'] })
    expect(ids(s.filteredVariants)).toEqual(['rs200', 'rs300'])
    s.applyLocalFilters({ ...NO_FILTER, present_databases: ['dbSNP', 'dbNSFP'] })
    expect(ids(s.filteredVariants)).toEqual(['rs429358'])
  })

  it('MAF threshold excludes unknown frequencies and ignores junk', () => {
    s.applyLocalFilters({ ...NO_FILTER, maf_threshold: 0.01 })
    expect(ids(s.filteredVariants)).toEqual(['rs300'])
    s.applyLocalFilters({ ...NO_FILTER, maf_threshold: 'abc' })
    expect(ids(s.filteredVariants)).toEqual(ids(ALL))
  })

  it('MAF floor keeps common variants, excludes unknown, ignores blank', () => {
    s.applyLocalFilters({ ...NO_FILTER, maf_min: 0.05 })
    expect(ids(s.filteredVariants)).toEqual(['rs429358'])
    expect(s.isFiltered).toBe(true)
    s.applyLocalFilters({ ...NO_FILTER, maf_min: '' })
    expect(ids(s.filteredVariants)).toEqual(ids(ALL))
    expect(s.isFiltered).toBe(false)
  })

  it('min CADD uses the worst transcript and excludes unscored variants', () => {
    const hi = variant('rs8', { functional: { CADD_phred: '12.0;.;27.5' } })
    const lo = variant('rs9', { functional: { CADD_phred: '15.0' } })
    s.variants = [hi, lo, INTRONIC]
    s.applyLocalFilters({ ...NO_FILTER, min_cadd: 20 })
    expect(ids(s.filteredVariants)).toEqual(['rs8'])
    s.applyLocalFilters({ ...NO_FILTER, min_cadd: '15' })
    expect(ids(s.filteredVariants)).toEqual(['rs8', 'rs9'])
  })

  it('genes match GENCODE genes, case-insensitively', () => {
    s.applyLocalFilters({ ...NO_FILTER, genes: ['mcm6'] })
    expect(ids(s.filteredVariants)).toEqual(['rs300'])
  })

  it('genes also match the dbNSFP gene name, like the backend filter', () => {
    s.applyLocalFilters({ ...NO_FILTER, genes: ['BRCA1'] })
    expect(ids(s.filteredVariants)).toEqual(['rs200'])
  })

  it('clearFilters restores the full list', () => {
    s.applyLocalFilters({ ...NO_FILTER, genes: ['APOE'] }, 'x')
    s.clearFilters()
    expect(ids(s.filteredVariants)).toEqual(ids(ALL))
    expect(s.isFiltered).toBe(false)
    expect(s.activeFilterDescription).toBeNull()
    expect(s.chatContexts.custom.variants).toEqual([])
  })

  it('updateChatContexts builds the pathogenic and missing views', () => {
    s.updateChatContexts()
    expect(ids(s.chatContexts.all.variants)).toEqual(ids(ALL))
    expect(ids(s.chatContexts.pathogenic.variants)).toEqual(['rs429358'])
    expect(ids(s.chatContexts.missing.variants)).toEqual(['rs200', 'rs300'])
  })
})

describe('variantStore.analyzeVariants', () => {
  it('parses the SSE stream, including events split across chunks', async () => {
    const body = sse({ type: 'status', message: 'x' }) + sse(APOE) + sse({ type: 'variant_missing', rsid: 'rs9' }) +
      sse({ type: 'complete', total: 2 })
    const cut = body.indexOf('rs429358') // split inside an event
    const fetchMock = vi.fn(async () => streamResponse([body.slice(0, cut), body.slice(cut)]))
    vi.stubGlobal('fetch', fetchMock)

    const s = useVariantStore()
    await s.analyzeVariants(['rs429358', 'rs9'])

    expect(ids(s.variants)).toEqual(['rs429358'])
    expect(ids(s.filteredVariants)).toEqual(['rs429358'])
    expect(s.missing).toEqual(['rs9'])
    expect(s.loading).toBe(false)
    expect(s.progress).toBe(100)
    const [url, opts] = fetchMock.mock.calls[0]
    expect(url).toMatch(/\/api\/stream_analysis$/)
    expect(JSON.parse(opts.body)).toEqual({ rs_id_list: ['rs429358', 'rs9'] })
  })

  it('sends rsIDs in chunks of 200', async () => {
    const fetchMock = vi.fn(async () => streamResponse([]))
    vi.stubGlobal('fetch', fetchMock)
    const s = useVariantStore()
    await s.analyzeVariants(Array.from({ length: 450 }, (_, i) => `rs${i}`))
    expect(fetchMock.mock.calls.map(([, o]) => JSON.parse(o.body).rs_id_list.length)).toEqual([200, 200, 50])
    expect(s.totalProcessed).toBe(450)
  })

  it('keeps going when one chunk fails', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    const fetchMock = vi.fn()
      .mockRejectedValueOnce(new Error('network'))
      .mockResolvedValueOnce(streamResponse([sse(APOE)]))
    vi.stubGlobal('fetch', fetchMock)
    const s = useVariantStore()
    await s.analyzeVariants(Array.from({ length: 201 }, (_, i) => `rs${i}`))
    expect(ids(s.variants)).toEqual(['rs429358'])
    expect(s.loading).toBe(false)
  })

  it('clearResults resets state', () => {
    const s = useVariantStore()
    s.variants = [...ALL]
    s.missing = ['rs1']
    s.applyLocalFilters({ ...NO_FILTER, genes: ['APOE'] })
    s.clearResults()
    expect(s.variants).toEqual([])
    expect(s.missing).toEqual([])
    expect(s.isFiltered).toBe(false)
  })
})

describe('variantDetailStore', () => {
  const row = { rsid: 'rs200', chrom: 'chr17', pos: 43094692, alt: 'A', gene: 'BRCA1', priority: 90, clinvar_sig: 'Pathogenic' }

  it('openLookup adapts and opens', () => {
    const d = useVariantDetailStore()
    d.openLookup(APOE)
    expect(d.isOpen).toBe(true)
    expect(d.detail.gene).toBe('APOE')
    d.close()
    expect(d.isOpen).toBe(false)
  })

  it('openBatch fetches the deep lookup and merges it', async () => {
    const fetchMock = vi.fn(async () => ({
      json: async () => ({ found: true, dbnsfp_primary: { clinvar_clnsig: 'Pathogenic' }, common: null, score: { priority: 95 } }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    const d = useVariantDetailStore()
    await d.openBatch(row, 'job-1')
    expect(fetchMock.mock.calls[0][0]).toMatch(/\/api\/v2\/batch\/job-1\/variant\/chr17\/43094692\/A$/)
    expect(d.detail.priority).toBe(95)
    expect(d.loadingDeep).toBe(false)
  })

  it('openBatch skips the fetch without a full position', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const d = useVariantDetailStore()
    await d.openBatch({ ...row, alt: null }, 'job-1')
    expect(fetchMock).not.toHaveBeenCalled()
    expect(d.detail.priority).toBe(90)
  })

  it('ignores a stale response for a variant no longer shown', async () => {
    let resolveFirst
    const fetchMock = vi.fn()
      .mockImplementationOnce(() => new Promise(r => { resolveFirst = r }))
      .mockResolvedValueOnce({ json: async () => ({ found: false }) })
    vi.stubGlobal('fetch', fetchMock)
    const d = useVariantDetailStore()

    const first = d.openBatch(row, 'job')
    await d.openBatch({ rsid: 'rs7', chrom: 'chr1', pos: 5, alt: 'G', priority: 10 }, 'job')
    resolveFirst({ json: async () => ({ found: true, dbnsfp_primary: {}, score: { priority: 99 } }) })
    await first
    expect(d.detail.rsid).toBe('rs7')
    expect(d.detail.priority).toBe(10)
  })

  it('logs and recovers from a failed fetch', async () => {
    const err = vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('down') }))
    const d = useVariantDetailStore()
    await d.openBatch(row, 'job')
    expect(d.loadingDeep).toBe(false)
    expect(d.detail.gene).toBe('BRCA1')
    expect(err).toHaveBeenCalled()
  })
})
