"""filter_plan: the smart filter's prompt and the repair of what the model returns."""
import pytest

from filter_plan import (build_filter_prompt, empty_filters, normalize_filter_plan, normalize_filters,
                         resolve_gene_names)


@pytest.mark.parametrize('raw,expected', [
    (['Likely pathogenic or pathogenic'], ['Likely pathogenic', 'Pathogenic']),
    (['pathogenic', 'likely pathogenic'], ['Pathogenic', 'Likely pathogenic']),
    (['Pathogenic/Likely_pathogenic'], ['Pathogenic', 'Likely pathogenic']),
    ('Benign', ['Benign']),
    (['Benign', 'benign', 'VUS', 7], ['Benign']),
    (None, []),
])
def test_clinical_classes(raw, expected):
    assert normalize_filters({'clinical_significance': raw})['clinical_significance'] == expected


def test_databases_canonical_and_clinvar_contradiction_dropped():
    f = normalize_filters({'clinical_significance': ['Pathogenic'], 'missing_databases': ['clinvar', 'DBNSFP', 'x']})
    assert f['missing_databases'] == ['dbNSFP']
    assert normalize_filters({'missing_databases': ['ClinVar']})['missing_databases'] == ['ClinVar']


@pytest.mark.parametrize('raw,expected', [(0.05, 0.05), ('5%', 0.05), (5, 0.05), ('0.01', 0.01),
                                          (0, None), (-1, None), (500, None), ('rare', None), (None, None)])
def test_maf_fractions(raw, expected):
    f = normalize_filters({'maf_threshold': raw, 'maf_min': raw})
    assert f['maf_threshold'] == expected and f['maf_min'] == expected


def test_cadd_and_genes():
    f = normalize_filters({'min_cadd': '20', 'genes': 'brca1, BRCA2 ,brca1'})
    assert f['min_cadd'] == 20.0 and f['genes'] == ['BRCA1', 'BRCA2']
    assert normalize_filters({'min_cadd': 'high'})['min_cadd'] is None


def test_plan_hoists_keys_written_outside_filters():
    plan = normalize_filter_plan({'filters': {'clinical_significance': ['Benign']}, 'maf_threshold': 0.01,
                                  'genes': ['APOE'], 'export_fields': 'rsid'}, 'q')
    assert plan['filters'] == {**empty_filters(), 'clinical_significance': ['Benign'],
                               'maf_threshold': 0.01, 'genes': ['APOE']}
    assert 'rsid' in plan['export_fields'] and plan['filter_description'] == 'q'


def test_plan_from_nothing():
    assert normalize_filter_plan({}, 'q') == normalize_filter_plan(None, 'q')
    assert normalize_filter_plan(None, 'q')['filters'] == empty_filters()


@pytest.mark.parametrize('genes,expected', [
    (['BRCA'], ['BRCA1', 'BRCA2']),
    (['BRCA1', 'BRCA'], ['BRCA1', 'BRCA2']),
    (['TP53'], ['TP53']),          # not in the data: kept, matches nothing
    (['BR'], ['BR']),              # too short to expand
    (['APOE'], ['APOE']),
])
def test_resolve_gene_names(genes, expected):
    assert resolve_gene_names(genes, {'BRCA1', 'brca2', 'APOE', 'APOC1'}) == expected


def test_prompt_mentions_every_filter_key():
    p = build_filter_prompt('common variants with MAF above 5%')
    for key in empty_filters():
        assert key in p
    assert 'MAF above 5%' in p
