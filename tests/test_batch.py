"""
Tests for the batch pipeline: jobs.py (job store), bulk_annotate.py (DuckDB join
and scoring) and batch_api.py (parsing, validation, endpoints).

The DuckDB tests run against the tiny_dbs fixture; nothing here needs the real
reference data except the `refdata` test at the bottom.
"""
import csv
import io
import time

import pytest
from flask import Flask, g
from pydantic import ValidationError

import batch_api
import bulk_annotate as ba
import jobs
from config import DB_PATHS


# ── jobs.py ──────────────────────────────────────────────────────────────────

class TestJobs:
    def test_create_and_get(self, tmp_jobs):
        job_id = jobs.create_job(input_count=3)
        job = jobs.get_job(job_id)
        assert (job['status'], job['stage'], job['progress'], job['input_count']) == ('queued', 'Queued', 0, 3)

    def test_get_unknown(self, tmp_jobs):
        assert jobs.get_job('nope') is None
        assert jobs.load_job_result('nope') is None

    def test_update_touches_updated_at(self, tmp_jobs):
        job_id = jobs.create_job(1)
        before = jobs.get_job(job_id)['updated_at']
        time.sleep(0.01)
        jobs.update_job(job_id, stage='Working', progress=0.5)
        job = jobs.get_job(job_id)
        assert (job['stage'], job['progress']) == ('Working', 0.5)
        assert job['updated_at'] > before

    def test_update_without_fields_is_noop(self, tmp_jobs):
        job_id = jobs.create_job(1)
        jobs.update_job(job_id)
        assert jobs.get_job(job_id)['status'] == 'queued'

    def test_result_roundtrip(self, tmp_jobs):
        job_id = jobs.create_job(1)
        jobs.save_job_result(job_id, {'total': 1, 'variants': [{'rsid': 'rs1'}]})
        assert jobs.load_job_result(job_id) == {'total': 1, 'variants': [{'rsid': 'rs1'}]}

    def test_missing_result_file(self, tmp_jobs):
        job_id = jobs.create_job(1)
        jobs.save_job_result(job_id, {'x': 1})
        (jobs.RESULTS_DIR / f'{job_id}.json').unlink()
        assert jobs.load_job_result(job_id) is None


def wait_for_job(job_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = jobs.get_job(job_id)
        if job['status'] in ('done', 'error'):
            return job
        time.sleep(0.02)
    raise TimeoutError(f'job {job_id} still {job["status"]}')


class TestRunJobInBackground:
    def test_success_saves_result(self, tmp_jobs):
        stages = []

        def work(job_id, n, progress_cb):
            progress_cb('Halfway', 0.5)
            stages.append(jobs.get_job(job_id)['stage'])
            return {'n': n}

        job_id = jobs.create_job(1)
        jobs.run_job_in_background(job_id, work, 7)
        job = wait_for_job(job_id)
        assert (job['status'], job['stage'], job['progress']) == ('done', 'Complete', 1.0)
        assert stages == ['Halfway']
        assert jobs.load_job_result(job_id) == {'n': 7}

    def test_exception_marks_error(self, tmp_jobs, capsys):
        def work(job_id, progress_cb):
            raise ValueError('bad input')

        job_id = jobs.create_job(1)
        jobs.run_job_in_background(job_id, work)
        job = wait_for_job(job_id)
        assert (job['status'], job['error_message']) == ('error', 'bad input')


# ── batch_api parsing and validation ─────────────────────────────────────────

class TestFilterValidRsids:
    def test_splits_valid_invalid_and_skips_headers(self):
        valid, invalid = batch_api.filter_valid_rsids(
            ['rsid', 'Unnamed: 0', 'rs1', 'RS2', ' rs1 ', '', None, 'chr1', 'rs12a'])
        assert valid == ['rs1', 'rs2']
        assert invalid == ['chr1', 'rs12a']


class TestParseVcfText:
    def test_basic_and_multiallelic(self):
        text = ('##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\n'
                'chr1\t100\trs1\tA\tG,T\n'
                '2\t200\t.\tC\t<NON_REF>\n'
                '3\t300\t.\tC\t.\n'
                'short\tline\n'
                'chrX\t5\t.\tG\tA\n')
        assert batch_api.parse_vcf_text(text) == [
            {'chrom': 'chr1', 'pos': 100, 'ref': 'A', 'alt': 'G', 'rsid': 'rs1'},
            {'chrom': 'chr1', 'pos': 100, 'ref': 'A', 'alt': 'T', 'rsid': 'rs1'},
            {'chrom': 'chrX', 'pos': 5, 'ref': 'G', 'alt': 'A', 'rsid': None},
        ]


class TestParseRsidFileText:
    def test_single_column(self):
        assert batch_api.parse_rsid_file_text('rs1\n\nrs2\n') == ['rs1', 'rs2']

    def test_finds_named_column(self):
        text = 'chrom,pos,SNP_ID,ref\nchr1,10,rs5,A\nchr2,20,rs6,C\nbroken\n'
        assert batch_api.parse_rsid_file_text(text) == ['SNP_ID', 'rs5', 'rs6']

    def test_headerless_csv_uses_first_column(self):
        assert batch_api.parse_rsid_file_text('rs1,foo\nrs2,bar') == ['rs1', 'rs2']

    def test_empty(self):
        assert batch_api.parse_rsid_file_text('\n  \n') == []


class TestVariantIn:
    def test_normalises(self):
        v = batch_api.VariantIn(chrom=' 7 ', pos=10, ref='a', alt=' t ')
        assert (v.chrom, v.ref, v.alt) == ('chr7', 'A', 'T')

    @pytest.mark.parametrize('kw', [
        {'chrom': 'chr23', 'pos': 1, 'ref': 'A', 'alt': 'G'},
        {'chrom': 'chr1', 'pos': 0, 'ref': 'A', 'alt': 'G'},
        {'chrom': 'chr1', 'pos': 1, 'ref': '', 'alt': 'G'},
    ])
    def test_rejects(self, kw):
        with pytest.raises(ValidationError):
            batch_api.VariantIn(**kw)


# ── bulk_annotate against tiny DBs ───────────────────────────────────────────

@pytest.fixture
def con(tiny_dbs):
    c = ba.build_connection(tiny_dbs)
    yield c
    c.close()


class TestResolveRsids:
    def test_multiallelic_common_and_dbnsfp_fallback(self, con):
        variants, unresolved = ba.resolve_rsids_to_variants(con, ['rs100', 'rs200', 'rs100', 'rs404'])
        assert sorted((v['rsid'], v['pos'], v['alt']) for v in variants) == [
            ('rs100', 1000, 'G'), ('rs100', 1000, 'T'),        # chromStart 999 -> 1-based 1000
            ('rs200', 43094692, 'A'),                          # from dbNSFP
        ]
        assert unresolved == ['rs404']

    def test_empty(self, con):
        assert ba.resolve_rsids_to_variants(con, []) == ([], [])


class TestAnnotateAndScore:
    def test_join_and_score(self, con):
        ba.register_input_variants(con, [
            {'chrom': 'chr19', 'pos': 44908684, 'ref': 'T', 'alt': 'C'},
            {'chrom': 'chr17', 'pos': 43094692, 'ref': 'G', 'alt': 'T', 'rsid': 'rs200'},
            {'chrom': 'chr5', 'pos': 1, 'ref': 'A', 'alt': 'C'},
        ])
        rows = {r['pos']: r for r in ba.annotate_and_score(con)}
        apoe, brca, nothing = rows[44908684], rows[43094692], rows[1]

        assert (apoe['rsid'], apoe['gene'], apoe['maf'], apoe['maf_source']) == \
            ('rs429358', 'APOE', 0.15, 'gnomad_common_track')
        assert apoe['clinvar_conflicting'] and not apoe['allele_mismatch']

        assert brca['allele_mismatch']          # input alt T vs dbNSFP alt A: flagged, not dropped
        assert brca['priority'] == 100 and brca['clinvar_stars'] == 3

        assert nothing['rsid'] is None and nothing['priority'] == 10
        assert set(nothing['warnings']) == {'no_frequency_data', 'no_annotation_found'}

    def test_best_maf_order(self):
        assert ba._best_maf({'GnomAD_MAF': None, 'Genomes1000_MAF': 0.0, 'TOPMED_MAF': 0.3}) == 0.0
        assert ba._best_maf({}) is None


class TestDeepLookup:
    def test_alt_specific_match(self, con):
        d = ba.deep_lookup_variant(con, 'chr1', 1000, 't')
        assert d['common']['rsid'] == 'rs100' and d['dbnsfp'] is None

    def test_unknown_alt_falls_back_to_site(self, con):
        d = ba.deep_lookup_variant(con, 'chr19', 44908684, 'G')
        assert d['common']['rsid'] == 'rs429358' and d['dbnsfp']['rsid'] == 'rs429358'

    def test_nothing_there(self, con):
        d = ba.deep_lookup_variant(con, 'chr2', 5)
        assert d['common'] is None and d['dbnsfp_all_transcripts'] == []


def test_run_batch_job_from_rsids(tiny_dbs, monkeypatch):
    monkeypatch.setattr(batch_api, 'DB_PATHS', tiny_dbs)
    stages = []
    res = batch_api._run_batch_job('job', None, lambda s, p: stages.append(p), rsids=['rs429358', 'rs200', 'rs9'])
    assert res['total'] == 2 and res['unresolved_rsids'] == ['rs9']
    assert res['high_priority_count'] == 1
    assert res['leaderboard'][0]['rsid'] == 'rs200'
    assert [g['gene'] for g in res['gene_summary']] == ['BRCA1', 'APOE']
    assert stages == sorted(stages)


def test_run_batch_job_nothing_resolves(tiny_dbs, monkeypatch):
    monkeypatch.setattr(batch_api, 'DB_PATHS', tiny_dbs)
    with pytest.raises(ValueError, match='None of the 1 submitted rsIDs'):
        batch_api._run_batch_job('job', None, lambda s, p: None, rsids=['rs9'])


# ── Endpoints ────────────────────────────────────────────────────────────────

@pytest.fixture
def client(tmp_jobs):
    """Logged in as user 1. Login itself is tested in test_auth.py."""
    app = Flask(__name__)
    app.before_request(lambda: setattr(g, 'user', {'id': 1, 'username': 'one'}))
    app.register_blueprint(batch_api.batch_api)
    return app.test_client()


VCF = b'#CHROM\tPOS\tID\tREF\tALT\nchr19\t44908684\trs429358\tT\tC\n'


class TestPreview:
    def test_rsid_json(self, client):
        d = client.post('/api/v2/batch/preview', json={'rsids': ['rsid', 'rs1', 'bad', 'rs2']}).get_json()
        assert (d['kind'], d['total'], d['invalid_count'], d['input_count']) == ('rsids', 2, 1, 4)

    def test_rsid_file(self, client):
        r = client.post('/api/v2/batch/preview', data={'mode': 'rsid_list', 'file': (io.BytesIO(b'rs1\nrs2\n'), 'x.txt')})
        assert r.get_json()['preview'] == ['rs1', 'rs2']

    def test_no_valid_rsids(self, client):
        r = client.post('/api/v2/batch/preview', json={'rsids': ['foo']})
        assert r.status_code == 400 and 'foo' in r.get_json()['details'][0]['msg']

    def test_vcf_file(self, client):
        r = client.post('/api/v2/batch/preview', data={'file': (io.BytesIO(VCF), 'x.vcf')})
        d = r.get_json()
        assert (d['kind'], d['total'], d['preview'][0]['chrom']) == ('variants', 1, 'chr19')

    def test_invalid_variants(self, client):
        r = client.post('/api/v2/batch/preview', json={'variants': [{'chrom': 'chrQ', 'pos': 1, 'ref': 'A', 'alt': 'G'}]})
        assert r.status_code == 400 and r.get_json()['error'] == 'Invalid variant data'

    def test_empty_body(self, client):
        assert client.post('/api/v2/batch/preview', json={}).status_code == 400


class TestUpload:
    @pytest.fixture
    def submitted(self, monkeypatch):
        calls = []
        monkeypatch.setattr(jobs, 'run_job_in_background', lambda *a, **k: calls.append((a, k)))
        return calls

    def test_rsids(self, client, submitted):
        r = client.post('/api/v2/batch/upload', json={'rsids': ['rs1', 'nope']})
        d = r.get_json()
        assert r.status_code == 202 and (d['input_count'], d['invalid_count']) == (1, 1)
        (args, kwargs), = submitted
        assert args[2] is None and kwargs == {'rsids': ['rs1']}
        assert jobs.get_job(d['job_id'])['status'] == 'queued'

    def test_vcf_file(self, client, submitted):
        r = client.post('/api/v2/batch/upload', data={'file': (io.BytesIO(VCF), 'x.vcf')})
        assert r.status_code == 202
        (args, _), = submitted
        assert args[2] == [{'chrom': 'chr19', 'pos': 44908684, 'ref': 'T', 'alt': 'C', 'rsid': 'rs429358'}]

    @pytest.mark.parametrize('kwargs, expected', [
        ({'json': {'rsids': ['rs1'], 'name': ' my list.csv '}}, 'my list.csv'),
        ({'json': {'rsids': ['rs1'], 'name': 'x' * 500}}, 'x' * 200),
        ({'json': {'rsids': ['rs1'], 'name': 5}}, None),
        ({'json': {'rsids': ['rs1']}}, None),
        ({'data': {'file': (io.BytesIO(VCF), 'x.vcf')}}, 'x.vcf'),
    ])
    def test_keeps_the_file_name(self, client, submitted, kwargs, expected):
        job_id = client.post('/api/v2/batch/upload', **kwargs).get_json()['job_id']
        assert jobs.get_job(job_id)['name'] == expected

    @pytest.mark.parametrize('kwargs', [
        {'data': {'file': (io.BytesIO(b'#only header\n'), 'x.vcf')}},
        {'data': {'mode': 'rsid_list', 'file': (io.BytesIO(b'\n'), 'x.txt')}},
        {'json': {'rsids': ['junk']}},
        {'json': {'variants': []}},
    ])
    def test_rejects(self, client, submitted, kwargs):
        assert client.post('/api/v2/batch/upload', **kwargs).status_code == 400
        assert submitted == []


class TestJobRoutes:
    @pytest.fixture
    def done_job(self, tmp_jobs):
        job_id = jobs.create_job(2, owner_id=1)
        jobs.save_job_result(job_id, {
            'variants': [{'rsid': 'rs1', 'chrom': 'chr1', 'pos': 5, 'priority': 80, 'warnings': ['a', 'b'],
                          'extra': 'ignored'}],
            'leaderboard': [{'rsid': 'rs1'}], 'gene_summary': [],
        })
        jobs.update_job(job_id, status='done')
        return job_id

    def test_unknown_job_404(self, client):
        for path in ('status', 'result', 'leaderboard', 'export.csv'):
            assert client.get(f'/api/v2/batch/nope/{path}').status_code == 404

    def test_unfinished_job_409(self, client):
        job_id = jobs.create_job(1, owner_id=1)
        for path in ('result', 'leaderboard', 'export.csv'):
            assert client.get(f'/api/v2/batch/{job_id}/{path}').status_code == 409
        assert client.get(f'/api/v2/batch/{job_id}/status').get_json()['status'] == 'queued'

    def test_result_and_leaderboard(self, client, done_job):
        assert client.get(f'/api/v2/batch/{done_job}/result').get_json()['variants'][0]['rsid'] == 'rs1'
        assert client.get(f'/api/v2/batch/{done_job}/leaderboard').get_json() == {
            'leaderboard': [{'rsid': 'rs1'}], 'gene_summary': []}

    def test_export_csv(self, client, done_job):
        r = client.get(f'/api/v2/batch/{done_job}/export.csv')
        assert f'variant_report_{done_job[:8]}.csv' in r.headers['Content-Disposition']
        [row] = list(csv.DictReader(io.StringIO(r.get_data(as_text=True))))
        assert (row['rsid'], row['priority'], row['warnings']) == ('rs1', '80', 'a;b')

    def test_result_summary_leaves_out_the_variants(self, client, done_job):
        d = client.get(f'/api/v2/batch/{done_job}/result?summary=1').get_json()
        assert d == {'leaderboard': [{'rsid': 'rs1'}], 'gene_summary': []}

    def test_deleted_result_file(self, client, done_job):
        (jobs.RESULTS_DIR / f'{done_job}.json').unlink()
        for path in ('result', 'leaderboard', 'export.csv'):
            r = client.get(f'/api/v2/batch/{done_job}/{path}')
            assert r.status_code == 410 and 'deleted' in r.get_json()['error']
        [job] = client.get('/api/v2/batch/jobs').get_json()['jobs']
        assert (job['status'], job['has_result']) == ('done', False)

    def test_list_is_newest_first_and_only_yours(self, client, done_job):
        jobs.create_job(9, owner_id=2)
        jobs.create_job(9)   # no owner
        newer = jobs.create_job(3, owner_id=1, name='new.vcf')
        listed = client.get('/api/v2/batch/jobs').get_json()['jobs']
        assert [j['job_id'] for j in listed] == [newer, done_job]
        assert (listed[0]['name'], listed[0]['status'], listed[0]['has_result']) == ('new.vcf', 'queued', False)
        assert (listed[1]['name'], listed[1]['input_count'], listed[1]['has_result']) == (None, 2, True)

    def test_variant_detail(self, client, tiny_dbs, monkeypatch):
        monkeypatch.setattr(batch_api, 'DB_PATHS', tiny_dbs)
        job_id = jobs.create_job(1, owner_id=1)
        d = client.get(f'/api/v2/batch/{job_id}/variant/17/43094692/A').get_json()
        assert d['chrom'] == 'chr17' and d['found']
        assert d['score']['priority'] == 100 and d['score']['clinvar_stars'] == 3
        d = client.get(f'/api/v2/batch/{job_id}/variant/chr2/5/A').get_json()
        assert not d['found'] and d['score'] is None


# ── Real reference data ──────────────────────────────────────────────────────

@pytest.mark.refdata
def test_real_batch_rsids():
    res = batch_api._run_batch_job('job', None, lambda s, p: None, rsids=['rs429358', 'rs7412', 'rs1801133'])
    by_rsid = {r['rsid']: r for r in res['variants']}
    assert by_rsid['rs429358']['gene'] == 'APOE' and by_rsid['rs1801133']['gene'] == 'MTHFR'
    assert DB_PATHS['common'].endswith('dbsnp_common_index.db')


def test_interrupted_jobs_fail_at_startup(tmp_jobs):
    ids = {status: jobs.create_job(1, owner_id=1) for status in ('queued', 'running', 'done', 'error')}
    for status, job_id in ids.items():
        jobs.update_job(job_id, status=status)
    jobs.fail_interrupted_jobs()
    assert {s: jobs.get_job(i)['status'] for s, i in ids.items()} == {
        'queued': 'error', 'running': 'error', 'done': 'done', 'error': 'error'}
    assert 'submit it again' in jobs.get_job(ids['running'])['error_message']
    assert jobs.get_job(ids['error'])['error_message'] is None
