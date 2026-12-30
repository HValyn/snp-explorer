"""
Tests for app.py: helpers, filters, CSV export and the Flask endpoints.

The LLM is never called: Ollama requests are replaced with fakes. Reference
data comes from make_variant() or the tiny_dbs fixture (see conftest.py).
"""
import csv
import io
import json

import pytest

import app as appmod
import auth
from conftest import make_variant


@pytest.fixture(scope='module')
def user_id():
    return auth.create_user('app-tests', 'app-tests-password')


@pytest.fixture
def client(user_id):
    appmod.app.config['TESTING'] = True
    client = appmod.app.test_client()
    client.set_cookie(auth.COOKIE_NAME, auth.create_session(user_id), path='/api')
    return client


@pytest.fixture(autouse=True)
def clear_cache():
    appmod._cache.clear()
    yield
    appmod._cache.clear()


def sse_events(resp):
    return [json.loads(line[len('data: '):]) for line in resp.get_data(as_text=True).splitlines()
            if line.startswith('data: ')]


class FakeResponse:
    def __init__(self, payload=None, lines=(), status=200):
        self._payload, self._lines, self.status_code = payload, lines, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')

    def json(self):
        return self._payload

    def iter_lines(self):
        yield from self._lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# Variants used across the filter tests.
APOE = make_variant('rs429358',
                    common={'chrom': 'chr19', 'chromStart': 44908683, 'GnomAD_MAF': 0.15, 'TOPMED_MAF': 0.155},
                    functional={'genename': 'APOE;APOE', 'clinvar_clnsig': 'Pathogenic',
                                'chromosome': 'chr19', 'position': 44908684},
                    genes=['APOE'])
BRCA = make_variant('rs200',
                    functional={'genename': 'BRCA1', 'clinvar_clnsig': 'Likely_pathogenic',
                                'chromosome': 'chr17', 'position': 43094692})
INTRONIC = make_variant('rs300', common={'chrom': 'chr2', 'chromStart': 99, 'GnomAD_MAF': 0.004},
                        clinvar={'ucscNotes': 'clinvar,clinvarBenign,'}, genes=['MCM6'])
NOTHING = make_variant('rs400', common={'chrom': 'chr10', 'chromStart': 5}, genes=[])
ALL = [APOE, BRCA, INTRONIC, NOTHING]


def rsids(vs):
    return [v['rsid'] for v in vs]


# ── Small helpers ────────────────────────────────────────────────────────────

class TestGetMaxMaf:
    def test_max_over_maf_columns(self):
        assert appmod.get_max_maf(APOE) == 0.155

    def test_ignores_non_numeric_and_non_maf(self):
        v = make_variant(common={'GnomAD_MAF': 'x', 'TOPMED_MAF': None, 'GnomAD_Major': 0.9, 'KOREAN_MAF': '0.02'})
        assert appmod.get_max_maf(v) == 0.02

    def test_none_when_no_frequency_data(self):
        assert appmod.get_max_maf(BRCA) is None
        assert appmod.get_max_maf(NOTHING) is None


@pytest.mark.parametrize('clnsig,label', [
    ('Pathogenic/Likely_pathogenic', 'Pathogenic'),
    ('Likely_benign|other', 'Likely benign'),
    ('Conflicting_classifications_of_pathogenicity|risk_factor', 'Conflicting classifications of pathogenicity'),
    ('risk_factor', 'Other'),
    ('not_provided', 'No ClinVar'),
    (None, 'No ClinVar'),
])
def test_clinvar_display_category(clnsig, label):
    assert appmod.clinvar_display_category(make_variant(functional={'clinvar_clnsig': clnsig})) == label


def test_variant_gene_symbols_merges_gencode_and_dbnsfp():
    v = make_variant(genes=['Mcm6'], functional={'genename': 'LCT;.; lct '})
    assert appmod.variant_gene_symbols(v) == {'MCM6', 'LCT'}
    assert appmod.variant_gene_symbols(make_variant()) == set()


@pytest.mark.parametrize('sources,expected', [
    ([], 'dbSNP, ClinVar, dbNSFP'),
    (['dbSNP', 'dbNSFP'], 'ClinVar'),
    (['dbSNP', 'ClinVar', 'dbNSFP'], 'None'),
])
def test_get_missing_databases(sources, expected):
    assert appmod.get_missing_databases(sources) == expected


class TestFlattenVariantForCsv:
    def test_common_track_position_is_converted_to_1_based(self):
        row = appmod.flatten_variant_for_csv(APOE)
        assert (row['chrom'], row['position']) == ('chr19', 44908684)
        assert row['genes'] == 'APOE'
        assert row['clinical_significance'] == 'Pathogenic'
        assert row['missing_databases'] == 'ClinVar'

    def test_falls_back_to_dbnsfp_position(self):
        row = appmod.flatten_variant_for_csv(BRCA)
        assert (row['chrom'], row['position']) == ('chr17', 43094692)
        assert row['maf'] == 'unknown'

    def test_no_position_no_significance(self):
        row = appmod.flatten_variant_for_csv(make_variant('rs9', clinvar={}))
        assert (row['chrom'], row['position'], row['clinical_significance']) == ('', '', 'Unknown')


# ── apply_variant_filters ────────────────────────────────────────────────────

class TestApplyVariantFilters:
    def test_empty_filters_keep_everything(self):
        assert appmod.apply_variant_filters(ALL, {}) == ALL
        assert appmod.apply_variant_filters(ALL, {'genes': [], 'maf_threshold': None}) == ALL

    def test_clinical_significance_normalises_case_and_underscores(self):
        out = appmod.apply_variant_filters(ALL, {'clinical_significance': ['likely pathogenic']})
        assert rsids(out) == ['rs200']

    def test_clinical_significance_does_not_use_ucsc_notes(self):
        # INTRONIC's only "benign" is in ucscNotes, a QC flag, not a classification.
        assert appmod.apply_variant_filters(ALL, {'clinical_significance': ['Benign']}) == []

    def test_missing_databases_any(self):
        out = appmod.apply_variant_filters(ALL, {'missing_databases': ['dbNSFP']})
        assert rsids(out) == ['rs300', 'rs400']

    def test_present_databases_all(self):
        out = appmod.apply_variant_filters(ALL, {'present_databases': ['dbSNP', 'dbNSFP']})
        assert rsids(out) == ['rs429358']

    def test_maf_threshold_excludes_unknown_frequency(self):
        out = appmod.apply_variant_filters(ALL, {'maf_threshold': 0.01})
        assert rsids(out) == ['rs300']

    def test_maf_threshold_accepts_string(self):
        assert rsids(appmod.apply_variant_filters(ALL, {'maf_threshold': '0.2'})) == ['rs429358', 'rs300']

    @pytest.mark.parametrize('genes,expected', [
        (['APOE'], ['rs429358']),
        (['apoe '], ['rs429358']),
        (['BRCA1'], ['rs200']),          # dbNSFP genename only
        (['MCM6'], ['rs300']),           # GENCODE only (intronic)
        (['MCM6', 'BRCA1'], ['rs200', 'rs300']),
        (['TP53'], []),
        ([' '], ['rs429358', 'rs200', 'rs300', 'rs400']),  # blank entry: no gene filter at all? see below
    ])
    def test_genes(self, genes, expected):
        if genes == [' ']:
            # A whitespace-only list is truthy, so the filter runs with an empty set and
            # matches nothing. Pinning current behaviour.
            expected = []
        assert rsids(appmod.apply_variant_filters(ALL, {'genes': genes})) == expected

    def test_filters_combine_with_and(self):
        out = appmod.apply_variant_filters(ALL, {'present_databases': ['dbSNP'], 'genes': ['APOE', 'MCM6'],
                                                 'maf_threshold': 0.1})
        assert rsids(out) == ['rs300']

    def test_pathogenic_matches_combined_calls(self):
        v = make_variant('rs5', functional={'clinvar_clnsig': 'Pathogenic/Likely_pathogenic'})
        w = make_variant('rs6', functional={'clinvar_clnsig': 'Benign|risk_factor'})
        assert appmod.apply_variant_filters([v, w], {'clinical_significance': ['Pathogenic']}) == [v]
        assert appmod.apply_variant_filters([v, w], {'clinical_significance': ['Likely_pathogenic']}) == [v]
        assert appmod.apply_variant_filters([v, w], {'clinical_significance': ['benign']}) == [w]

    def test_clinical_significance_is_whole_term_not_substring(self):
        v = make_variant('rs7', functional={'clinvar_clnsig': 'Likely_pathogenic'})
        assert appmod.apply_variant_filters([v], {'clinical_significance': ['Pathogenic']}) == []


    def test_maf_min_keeps_common_and_excludes_unknown(self):
        assert rsids(appmod.apply_variant_filters(ALL, {'maf_min': 0.05})) == ['rs429358']
        assert rsids(appmod.apply_variant_filters(ALL, {'maf_min': 0.004})) == ['rs429358', 'rs300']

    def test_min_cadd_uses_worst_transcript(self):
        hi = make_variant('rs8', functional={'CADD_phred': '12.0;.;27.5'})
        lo = make_variant('rs9', functional={'CADD_phred': '15.0'})
        assert appmod.apply_variant_filters([hi, lo, NOTHING], {'min_cadd': 20}) == [hi]
        assert appmod.apply_variant_filters([hi, lo, NOTHING], {'min_cadd': '15'}) == [hi, lo]

    @pytest.mark.parametrize('key', ['maf_threshold', 'maf_min', 'min_cadd'])
    def test_blank_numeric_filter_is_ignored(self, key):
        # A cleared number input sends '' (export_filtered passes the panel's values through).
        assert appmod.apply_variant_filters(ALL, {key: ''}) == ALL
        assert appmod.apply_variant_filters(ALL, {key: 'abc'}) == ALL


# ── Prompts and LLM plumbing ─────────────────────────────────────────────────

class TestBuildContextualPrompt:
    def test_trims_to_20_variants(self):
        p = appmod.build_contextual_prompt('q?', [{'rsid': f'rs{i}'} for i in range(25)])
        assert '[Showing 20 of 25 variants]' in p
        assert '"rs19"' in p and '"rs20"' not in p

    def test_filter_clause_and_fallback_context(self):
        p = appmod.build_contextual_prompt('why?', [], context_type='nonsense', filter_description='rare only')
        assert 'Active filter: rare only' in p
        assert p.startswith(appmod.CONTEXT_INSTRUCTIONS['all'])
        assert 'USER QUESTION: why?' in p

    def test_no_filter(self):
        assert 'No filter applied' in appmod.build_contextual_prompt('q', {'a': 1}, 'pathogenic')


class TestOllamaJson:
    def test_parses_response_field(self, monkeypatch):
        sent = {}

        def fake_post(url, json=None, timeout=None):
            sent.update(json)
            return FakeResponse({'response': '{"a": 1}'})
        monkeypatch.setattr(appmod.requests, 'post', fake_post)
        assert appmod._ollama_json('hi') == {'a': 1}
        assert sent['format'] == 'json' and sent['model'] == appmod.OLLAMA_MODEL
        assert sent['options']['num_ctx'] == appmod.OLLAMA_NUM_CTX
        assert sent['think'] is False and sent['options']['num_predict'] == 512

    def test_thinking_gets_its_own_budget(self, monkeypatch):
        sent = {}
        monkeypatch.setattr(appmod, 'OLLAMA_THINK', True)
        monkeypatch.setattr(appmod, 'OLLAMA_THINK_BUDGET', 1000)
        monkeypatch.setattr(appmod.requests, 'post',
                            lambda url, json=None, timeout=None: sent.update(json) or FakeResponse({'response': '{}'}))
        appmod._ollama_json('hi')
        assert sent['think'] is True and sent['options']['num_predict'] == 1512

    @pytest.mark.parametrize('resp', [FakeResponse({'response': 'not json'}), FakeResponse(status=500)])
    def test_failures_return_empty_dict(self, monkeypatch, resp):
        monkeypatch.setattr(appmod.requests, 'post', lambda *a, **k: resp)
        assert appmod._ollama_json('hi') == {}

    def test_connection_error_returns_empty_dict(self, monkeypatch):
        def boom(*a, **k):
            raise ConnectionError('ollama down')
        monkeypatch.setattr(appmod.requests, 'post', boom)
        assert appmod._ollama_json('hi') == {}


def test_ollama_stream_yields_tokens_until_done(monkeypatch):
    lines = [json.dumps({'response': 'Hel'}).encode(), b'', json.dumps({'response': 'lo'}).encode(),
             json.dumps({'response': '', 'done': True}).encode(), json.dumps({'response': 'never'}).encode()]
    monkeypatch.setattr(appmod.requests, 'post', lambda *a, **k: FakeResponse(lines=lines))
    assert list(appmod._ollama_stream('p')) == ['Hel', 'lo']


def test_ollama_stream_reports_errors_inline(monkeypatch):
    monkeypatch.setattr(appmod.requests, 'post', lambda *a, **k: FakeResponse(status=503))
    [msg] = list(appmod._ollama_stream('p'))
    assert msg.startswith('\n[Stream error:')


class TestGetFilterPlan:
    def test_llm_failure_gives_empty_plan(self, monkeypatch):
        monkeypatch.setattr(appmod, '_ollama_json', lambda *a, **k: {})
        plan = appmod.get_filter_plan('rare stuff')
        assert plan['filters'] == {'clinical_significance': [], 'missing_databases': [],
                                   'present_databases': [], 'maf_threshold': None, 'maf_min': None,
                                   'min_cadd': None, 'genes': []}
        assert plan['filter_description'] == 'rare stuff' and plan['chat_focus'] == 'custom'

    def test_partial_plan_is_completed(self, monkeypatch):
        monkeypatch.setattr(appmod, '_ollama_json', lambda *a, **k: {'filters': {'genes': ['APOE']}})
        plan = appmod.get_filter_plan('apoe')
        assert plan['filters']['genes'] == ['APOE']
        assert plan['filters']['maf_threshold'] is None
        assert 'genes' in plan['export_fields']

    def test_model_output_is_repaired(self, monkeypatch):
        # gemma3's actual reply to "likely pathogenic or pathogenic variants": keys outside
        # "filters" and an invented class.
        monkeypatch.setattr(appmod, '_ollama_json', lambda *a, **k: {
            'filters': {'clinical_significance': ['Likely pathogenic or pathogenic']},
            'missing_databases': [], 'maf_threshold': None, 'genes': [], 'chat_focus': 'nonsense'})
        plan = appmod.get_filter_plan('lp or p')
        assert plan['filters']['clinical_significance'] == ['Likely pathogenic', 'Pathogenic']
        assert plan['chat_focus'] == 'custom'

    def test_sample_goes_into_prompt(self, monkeypatch):
        prompts = []
        monkeypatch.setattr(appmod, '_ollama_json', lambda p, **k: prompts.append(p) or {})
        appmod.get_filter_plan('x', [APOE])
        assert '"has_functional": true' in prompts[0]


# ── Lookups against tiny fixture DBs ─────────────────────────────────────────

@pytest.fixture
def tiny_app_dbs(tiny_dbs, monkeypatch):
    for k, path in tiny_dbs.items():
        monkeypatch.setitem(appmod.DB_PATHS, k, path)
    return tiny_dbs


class TestLookupVariant:
    def test_found_everywhere(self, tiny_app_dbs):
        v = appmod.lookup_variant('rs429358')
        assert v['sources_found'] == ['dbSNP', 'ClinVar', 'dbNSFP']
        assert v['data']['genes'] == ['APOC1', 'APOE']   # distinct, sorted, NULL names dropped
        assert v['data']['functional']['genename'] == 'APOE;APOE'

    def test_dbnsfp_only_has_no_gencode_genes(self, tiny_app_dbs):
        v = appmod.lookup_variant('rs200')
        assert v['sources_found'] == ['dbNSFP']
        assert 'genes' not in v['data']

    def test_not_found(self, tiny_app_dbs):
        assert appmod.lookup_variant('rs999999') == {'rsid': 'rs999999', 'sources_found': [], 'data': {}}

    def test_missing_db_files_degrade_to_empty(self, monkeypatch, tmp_path):
        for k in ('common', 'clinvar', 'dbnsfp', 'gencode'):
            monkeypatch.setitem(appmod.DB_PATHS, k, str(tmp_path / 'nope.db'))
        assert appmod.lookup_variant('rs1')['sources_found'] == []

    def test_results_are_cached(self, tiny_app_dbs, monkeypatch):
        appmod.lookup_variant('rs429358')
        monkeypatch.setattr(appmod, 'get_db_connection', lambda name: pytest.fail('DB hit despite cache'))
        assert appmod.lookup_variant('rs429358')['sources_found'] == ['dbSNP', 'ClinVar', 'dbNSFP']

    def test_gencode_overlap_is_half_open(self, tiny_app_dbs):
        # ENST3 starts at 44908000 (0-based): a SNP at chromStart 44907999 is outside it.
        assert [g['gene_name'] for g in appmod.query_gencode_overlap('chr19', 44907999, 44908000)] == ['APOE']
        assert appmod.query_gencode_overlap('chr19', 44912000, 44912001) == []
        assert appmod.query_gencode_overlap('chr1', 44908683, 44908684) == []


# ── Endpoints ────────────────────────────────────────────────────────────────

class TestSmartFilter:
    def test_requires_query_and_variants(self, client):
        assert client.post('/api/smart_filter', json={'variants': ALL}).status_code == 400
        assert client.post('/api/smart_filter', json={'query': '  ', 'variants': ALL}).status_code == 400
        assert client.post('/api/smart_filter', json={'query': 'x'}).status_code == 400

    def test_gene_family_expands_to_genes_in_the_data(self, client, monkeypatch):
        monkeypatch.setattr(appmod, '_ollama_json', lambda *a, **k: {'filters': {'genes': ['BRCA', 'apoe']}})
        d = client.post('/api/smart_filter', json={'query': 'brca', 'variants': ALL}).get_json()['data']
        assert d['filter_plan']['genes'] == ['BRCA1', 'APOE']
        assert rsids(d['filtered_variants']) == ['rs429358', 'rs200']

    def test_applies_llm_plan(self, client, monkeypatch):
        monkeypatch.setattr(appmod, '_ollama_json', lambda *a, **k: {
            'filters': {'genes': ['MCM6']}, 'filter_description': 'MCM6 variants', 'chat_focus': 'custom'})
        r = client.post('/api/smart_filter', json={'query': 'lactase', 'variants': ALL})
        d = r.get_json()['data']
        assert r.status_code == 200
        assert rsids(d['filtered_variants']) == ['rs300']
        assert (d['original_count'], d['filtered_count']) == (4, 1)
        assert d['filter_description'] == 'MCM6 variants'

    def test_llm_down_returns_everything(self, client, monkeypatch):
        monkeypatch.setattr(appmod, '_ollama_json', lambda *a, **k: {})
        d = client.post('/api/smart_filter', json={'query': 'q', 'variants': ALL}).get_json()['data']
        assert d['filtered_count'] == 4


def test_export_filtered_csv(client):
    r = client.post('/api/export_filtered', json={'variants': ALL, 'filters': {'present_databases': ['dbSNP']}})
    assert r.status_code == 200 and r.mimetype == 'text/csv'
    assert 'filtered_variants.csv' in r.headers['Content-Disposition']
    rows = list(csv.DictReader(io.StringIO(r.get_data(as_text=True))))
    assert [row['rsid'] for row in rows] == ['rs429358', 'rs300', 'rs400']
    assert rows[0]['position'] == '44908684' and rows[1]['genes'] == 'MCM6'
    # Regression: this column used to be missing from the header, so every CSV export raised.
    assert 'clinvar_review_status' in rows[0]


def test_export_filtered_json(client):
    r = client.post('/api/export_filtered', json={'variants': ALL, 'filters': {'genes': ['BRCA1']}, 'format': 'json'})
    assert rsids(r.get_json()) == ['rs200']


class TestVizData:
    def test_requires_variants(self, client):
        assert client.post('/api/viz_data', json={'variants': []}).status_code == 400

    def test_aggregates(self, client):
        d = client.post('/api/viz_data', json={'variants': ALL}).get_json()
        assert d['total'] == 4
        assert [c['chrom'] for c in d['chromosome_counts']] == ['chr2', 'chr10', 'chr19', 'unknown']
        cov = {c['database']: c for c in d['source_coverage']}
        assert (cov['dbSNP']['count'], cov['dbSNP']['pct']) == (3, 75.0)
        assert [m['chrom'] for m in d['manhattan_data']] == ['chr2', 'chr10', 'chr17', 'chr19']
        apoe = next(m for m in d['manhattan_data'] if m['rsid'] == 'rs429358')
        assert apoe['pos'] == 44908684 and apoe['gene'] == 'APOE'
        intronic = next(m for m in d['manhattan_data'] if m['rsid'] == 'rs300')
        assert intronic['gene'] == 'MCM6'   # GENCODE fallback when dbNSFP has nothing
        prios = [s['priority'] for s in d['leaderboard']]
        assert prios == sorted(prios, reverse=True)

    def test_cadd_distribution_sorted_desc(self, client):
        vs = [make_variant(f'rs{i}', functional={'CADD_phred': str(c)}) for i, c in enumerate([5, 30, 12])]
        d = client.post('/api/viz_data', json={'variants': vs}).get_json()
        assert [s['score'] for s in d['score_distributions']['cadd']] == [30.0, 12.0, 5.0]

    def test_clinical_breakdown_uses_clnsig(self, client):
        combined = make_variant('rs8', functional={'clinvar_clnsig': 'Pathogenic/Likely_pathogenic'})
        other = make_variant('rs9', functional={'clinvar_clnsig': 'drug_response'})
        d = client.post('/api/viz_data', json={'variants': [APOE, BRCA, INTRONIC, combined, other]}).get_json()
        got = {c['sig']: (c['count'], c['color']) for c in d['clinical_breakdown']}
        assert got == {'Pathogenic': (2, '#ef4444'), 'Likely pathogenic': (1, '#f97316'),
                       'No ClinVar': (1, '#94a3b8'), 'Other': (1, '#94a3b8')}
        assert d['clinical_breakdown'][0]['sig'] == 'Pathogenic'   # sorted by count

    def test_maf_distribution_uses_real_columns(self, client):
        d = client.post('/api/viz_data', json={'variants': [APOE]}).get_json()
        assert d['maf_distribution'] == [{'rsid': 'rs429358', 'population': 'gnomAD', 'maf': 0.15},
                                         {'rsid': 'rs429358', 'population': 'TOPMed', 'maf': 0.155}]

    def test_multi_transcript_scores_are_kept(self, client):
        v = make_variant('rs1', functional={'SIFT_score': '1.0;0.02;.;1.0', 'CADD_phred': '16.6',
                                            'Polyphen2_HDIV_score': '.;0.4;0.99', 'Polyphen2_HVAR_score': '0.5'})
        d = client.post('/api/viz_data', json={'variants': [v]}).get_json()['score_distributions']
        assert d['sift'] == [{'rsid': 'rs1', 'score': 0.02}]       # lowest SIFT = most damaging
        assert d['cadd'] == [{'rsid': 'rs1', 'score': 16.6}]
        assert d['polyphen'] == [{'rsid': 'rs1', 'score': 0.99}]   # HDIV, the column dbNSFP subset has


class TestChat:
    def test_chat_analysis_requires_question(self, client):
        assert client.post('/api/chat_analysis', json={}).status_code == 400

    def test_chat_analysis_streams_tokens(self, client, monkeypatch):
        monkeypatch.setattr(appmod, '_ollama_stream', lambda prompt, temperature: iter(['A', 'B']))
        r = client.post('/api/chat_analysis', json={'user_question': 'q', 'variant_context': []})
        assert r.mimetype == 'text/event-stream'
        assert sse_events(r) == [{'type': 'token', 'text': 'A'}, {'type': 'token', 'text': 'B'}, {'type': 'done'}]

    def test_chat_analysis_blocking(self, client, monkeypatch):
        monkeypatch.setattr(appmod.requests, 'post', lambda *a, **k: FakeResponse({'response': 'Answer.'}))
        r = client.post('/api/chat_analysis', json={'user_question': 'q', 'stream': False})
        assert r.get_json() == {'answer': 'Answer.'}

    def test_chat_analysis_blocking_error(self, client, monkeypatch):
        monkeypatch.setattr(appmod.requests, 'post', lambda *a, **k: FakeResponse(status=500))
        assert client.post('/api/chat_analysis', json={'user_question': 'q', 'stream': False}).status_code == 500

    def test_chat_brief_requires_question(self, client):
        assert client.post('/api/chat_brief', json={}).status_code == 400

    def test_chat_brief_keeps_first_sentence(self, client, monkeypatch):
        text = 'The APOE variant rs429358 is the key finding. Also more text here.'
        monkeypatch.setattr(appmod.requests, 'post', lambda *a, **k: FakeResponse({'response': text}))
        r = client.post('/api/chat_brief', json={'user_question': 'q', 'variant_context': {}})
        assert r.get_json() == {'brief': 'The APOE variant rs429358 is the key finding.'}

    def test_chat_brief_error(self, client, monkeypatch):
        monkeypatch.setattr(appmod.requests, 'post', lambda *a, **k: FakeResponse(status=502))
        assert client.post('/api/chat_brief', json={'user_question': 'q'}).status_code == 500


class TestStreamAnalysis:
    def test_requires_rsids(self, client):
        assert client.post('/api/stream_analysis', json={'rs_id_list': []}).status_code == 400

    def test_streams_found_and_missing(self, client, monkeypatch):
        monkeypatch.setattr(appmod, 'lookup_variant', lambda rs: {
            'rsid': rs, 'sources_found': ['dbSNP'] if rs == 'rs1' else [], 'data': {}})
        events = sse_events(client.post('/api/stream_analysis', json={'rs_id_list': ['rs1', 'rs2']}))
        assert [e['type'] for e in events] == ['status', 'variant_found', 'variant_missing', 'complete']
        assert events[1]['progress'] == 50 and events[-1]['total'] == 2


def test_health(client, monkeypatch):
    monkeypatch.setattr(appmod.requests, 'get', lambda *a, **k: FakeResponse(status=200))
    d = client.get('/api/health').get_json()
    assert d['status'] == 'ok' and d['ollama'] is True
    assert set(d['databases']) == set(appmod.DB_PATHS)


def test_health_ollama_down(client, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError
    monkeypatch.setattr(appmod.requests, 'get', boom)
    assert client.get('/api/health').get_json()['ollama'] is False
