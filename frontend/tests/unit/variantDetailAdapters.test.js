import { describe, it, expect } from 'vitest'
import {
  splitClinvarTerms, assessClinvar, parseMultiValue, maxTranscriptValue, firstCategorical,
  buildTranscriptTable, extractFrequencies, worstAlphaMissense, adaptLookupVariant, adaptBatchRow, mergeDeepDetail,
} from '../../src/utils/variantDetailAdapters.js'

// rs429358 as the backend returns it from lookup_variant().
const APOE_LOOKUP = {
  rsid: 'rs429358',
  payload: {
    sources_found: ['dbSNP', 'ClinVar', 'dbNSFP'],
    data: {
      common: { chrom: 'chr19', chromStart: 44908683, ref: 'T', alts: 'C,', GnomAD_MAF: 0.15, TOPMED_MAF: null },
      functional: {
        genename: 'APOE;APOE;APOE;APOE',
        clinvar_clnsig: 'Conflicting_classifications_of_pathogenicity|other|risk_factor',
        clinvar_review: 'criteria_provided,_conflicting_classifications',
        clinvar_trait: 'Alzheimer_disease',
        CADD_phred: '16.60', REVEL_score: '0.229;0.229;0.229;0.229',
        AlphaMissense_pred: 'LB;B;LB;LB', SIFT_score: '1.0;1.0;.;1.0',
      },
      genes: ['APOE'],
    },
  },
}

describe('splitClinvarTerms', () => {
  it('splits combined and multi-category calls', () => {
    expect(splitClinvarTerms('Pathogenic/Likely_pathogenic|risk_factor'))
      .toEqual(['pathogenic', 'likely pathogenic', 'risk factor'])
  })
  it('handles empty input', () => {
    expect(splitClinvarTerms(null)).toEqual([])
    expect(splitClinvarTerms('')).toEqual([])
  })
})

describe('assessClinvar', () => {
  it('separates severity and other terms and reads stars', () => {
    const a = assessClinvar('Benign|drug_response', 'reviewed_by_expert_panel')
    expect(a).toEqual({ severityTerms: ['benign'], otherTerms: ['drug response'], conflicting: false, stars: 3, hasRecord: true })
  })
  it('flags conflicts from either field', () => {
    expect(assessClinvar('Conflicting_classifications_of_pathogenicity', null).conflicting).toBe(true)
    expect(assessClinvar('Pathogenic', 'criteria_provided,_conflicting_classifications').conflicting).toBe(true)
  })
  it('no record', () => {
    expect(assessClinvar(null, null)).toMatchObject({ hasRecord: false, stars: null, conflicting: false })
    expect(assessClinvar('not_provided', 'unknown_status')).toMatchObject({ hasRecord: false, stars: null })
  })
})

describe('multi-transcript values', () => {
  it('parses numbers, skipping "." and junk', () => {
    expect(parseMultiValue('0.2;.;abc; 0.5 ')).toEqual([0.2, 0.5])
    expect(parseMultiValue(null)).toEqual([])
    expect(parseMultiValue(7)).toEqual([7])
  })
  it('max matches the backend reduction', () => {
    expect(maxTranscriptValue('0.229;0.5;.')).toBe(0.5)
    expect(maxTranscriptValue('.;.')).toBeNull()
  })
  it('first categorical', () => {
    expect(firstCategorical('LB;B')).toBe('LB')
    expect(firstCategorical('.;P')).toBeNull()
    expect(firstCategorical(undefined)).toBeNull()
  })
})

describe('worstAlphaMissense', () => {
  it.each([
    [null, null], ['.;.', null], ['LB;B;LB;LB', 'LB'], ['B;A', 'A'], ['LB;lp', 'LP'], ['A;P;LP', 'P'], ['junk', null],
  ])('%s -> %s', (raw, out) => expect(worstAlphaMissense(raw)).toBe(out))
})

describe('buildTranscriptTable', () => {
  it('builds one row per transcript, dropping all-empty rows', () => {
    const rows = buildTranscriptTable({ CADD_phred: '20', REVEL_score: '0.1;.', AlphaMissense_pred: 'B;.', SIFT_score: '.;.' })
    expect(rows).toEqual([{ cadd: '20', revel: '0.1', alphamissense: 'B', sift: '.' }])
  })
  it('handles missing input', () => {
    expect(buildTranscriptTable(null)).toEqual([])
    expect(buildTranscriptTable({})).toEqual([])
  })
})

describe('extractFrequencies', () => {
  it('keeps non-null known population columns, including 0', () => {
    expect(extractFrequencies({ GnomAD_MAF: 0.15, TOPMED_MAF: null, KOREAN_MAF: 0, Foo_MAF: 0.3 }))
      .toEqual([{ label: 'GnomAD', value: 0.15 }, { label: 'KOREAN', value: 0 }])
    expect(extractFrequencies(null)).toEqual([])
  })
})

describe('adaptLookupVariant', () => {
  it('normalises a real lookup payload', () => {
    const d = adaptLookupVariant(APOE_LOOKUP)
    expect(d).toMatchObject({
      rsid: 'rs429358', chrom: 'chr19', pos: 44908684, ref: 'T', gene: 'APOE',
      sourcesFound: ['dbSNP', 'ClinVar', 'dbNSFP'],
    })
    expect(d.clinvar).toMatchObject({ conflicting: true, stars: 1, traitRaw: 'Alzheimer_disease' })
    expect(d.functional).toMatchObject({ cadd: 16.6, revel: 0.229, alphamissensePred: 'LB', sift: 1 })
    expect(d.functional.transcripts).toHaveLength(4)
    expect(d.frequencies).toEqual([{ label: 'GnomAD', value: 0.15 }])
  })

  it('chromStart 0 still converts to position 1', () => {
    expect(adaptLookupVariant({ payload: { data: { common: { chromStart: 0 } } } }).pos).toBe(1)
  })

  it('falls back to dbNSFP position and GENCODE gene', () => {
    const d = adaptLookupVariant({
      rsid: 'rs1',
      payload: { data: { functional: { chromosome: 'chr2', position: 10, ref: 'A', alt: 'G' }, genes: ['MCM6', 'LCT'] } },
    })
    expect(d).toMatchObject({ chrom: 'chr2', pos: 10, ref: 'A', alt: 'G', gene: 'MCM6' })
  })

  it('copes with an empty variant', () => {
    expect(adaptLookupVariant({})).toMatchObject({ rsid: null, chrom: null, pos: null, gene: null, sourcesFound: [] })
  })
})

describe('adaptBatchRow and mergeDeepDetail', () => {
  const row = {
    rsid: 'rs200', chrom: 'chr17', pos: 43094692, ref: 'G', alt: 'A', gene: 'BRCA1',
    clinvar_sig: 'Pathogenic', clinvar_stars: 3, clinvar_conflicting: false, cadd: 35,
    maf: 0.00001, maf_source: 'dbnsfp_gnomad', priority: 100, warnings: ['w'], allele_mismatch: 1,
  }

  it('adapts a batch row', () => {
    const d = adaptBatchRow(row)
    expect(d).toMatchObject({ gene: 'BRCA1', priority: 100, alleleMismatch: true, warnings: ['w'] })
    expect(d.clinvar).toMatchObject({ severityTerms: ['pathogenic'], stars: 3, conflicting: false })
    expect(d.frequencies).toEqual([{ label: 'dbnsfp_gnomad', value: 0.00001 }])
  })

  it('no MAF means no frequencies', () => {
    expect(adaptBatchRow({ ...row, maf: null }).frequencies).toEqual([])
  })

  it('merges the deep lookup', () => {
    const deep = {
      found: true,
      common: { GnomAD_MAF: 0.001 },
      dbnsfp_primary: { clinvar_clnsig: 'Pathogenic', clinvar_review: 'reviewed_by_expert_panel', AlphaMissense_pred: 'A;P', SIFT_score: '0.0' },
      dbnsfp_all_transcripts: [{ CADD_phred: '35', REVEL_score: '0.9', AlphaMissense_pred: 'P', SIFT_score: '0.0', genename: 'BRCA1' }],
      score: { cadd: 35, revel: 0.9, priority: 99 },
    }
    const d = mergeDeepDetail(adaptBatchRow(row), deep)
    expect(d.priority).toBe(99)
    expect(d.functional).toMatchObject({ cadd: 35, revel: 0.9, alphamissensePred: 'P', sift: 0 })
    expect(d.functional.transcripts[0].gene).toBe('BRCA1')
    expect(d.frequencies).toEqual([{ label: 'GnomAD', value: 0.001 }])
    expect(d.alleleMismatch).toBe(true)  // kept from the batch row
  })

  it('marks a missing deep lookup instead of wiping the row', () => {
    const base = adaptBatchRow(row)
    expect(mergeDeepDetail(base, { found: false })).toEqual({ ...base, deepLookupMissing: true })
    expect(mergeDeepDetail(base, null).deepLookupMissing).toBe(true)
  })
})
