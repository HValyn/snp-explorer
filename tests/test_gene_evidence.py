"""Tests for the gene evidence lookup (gene_evidence_api.py), on made-up demo data."""
import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import openpyxl  # noqa: E402
from flask import Flask  # noqa: E402

import gene_evidence_api as ge  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import make_sample_data as demo  # noqa: E402

A1, A2, MULTI, MULTI_B, CONFLICT = (f'rs{demo.FIRST_ID + i}' for i in range(5))
GWAS_NO_POSITION = f'rs{demo.FIRST_ID + demo.NO_POSITION - 1}'
NO_EVIDENCE = [f'rs{demo.FIRST_ID + i}' for i in (9, 10, 11, 12)]


@pytest.fixture(scope='module', autouse=True)
def demo_dbs(tmp_path_factory):
    """Points the lookup at freshly built, made-up databases."""
    out = demo.build(tmp_path_factory.mktemp('demo'))
    saved = ge.DB_PATHS, ge._ref
    ge.DB_PATHS = {**ge.DB_PATHS, 'gene_evidence': str(out / 'gene_evidence_lookup.db'),
                   'common': str(out / 'dbsnp_common_index.db')}
    ge._ref = None
    yield
    ge.DB_PATHS, ge._ref = saved


@pytest.fixture(scope='module')
def client():
    app = Flask(__name__)
    app.register_blueprint(ge.gene_evidence_api)
    return app.test_client()


def rows_for(result, rsid):
    return [r for r in result['rows'] if r['rsid'] == rsid]


# ── Spot checks ──────────────────────────────────────────────────────────────

def test_status_a():
    [r] = rows_for(ge.lookup([A1]), A1)
    assert (r['status'], r['l2g_gene'], r['max_pip']) == ('A', 'DEMO1', 1.0)
    assert r['chrom'] == 'chr1' and r['nearest_gene'] == 'DEMO1'


def test_status_c_names_both_genes():
    [r] = rows_for(ge.lookup([CONFLICT]), CONFLICT)
    assert (r['status'], r['l2g_gene'], r['coloc_genes']) == ('C', 'DEMO5', 'DEMO6')


def test_multi_allelic_status_differs():
    res = ge.lookup([MULTI])
    rows = rows_for(res, MULTI)
    assert {r['status'] for r in rows} == {'B', 'D'} and len({r['alt'] for r in rows}) == 2
    assert all(r['multi_allelic'] and r['note'] == ge.MULTI_ALLELIC_NOTE for r in rows)
    assert res['summary']['B'] == 1 and res['summary']['D'] == 1
    assert res['summary']['multi_allelic_rsids'] == 1


def test_multi_allelic_pip_differs():
    rows = rows_for(ge.lookup([MULTI_B]), MULTI_B)
    assert {r['max_pip'] for r in rows} == {0.95, 0.12}


def test_rsid_absent_from_dbsnp_common():
    res = ge.lookup(['rs9999999998', 'rs9999999999'])
    assert res['rows'] == []
    assert res['summary']['unresolved'] == 2
    assert res['summary']['resolved'] == 0


def test_absent_from_dbsnp_but_gwas_hit_is_f():
    res = ge.lookup([GWAS_NO_POSITION])
    [r] = res['rows']
    assert r['status'] == 'F' and r['pos'] is None and r['note'] == ge.NOT_IN_DBSNP_NOTE
    assert res['summary']['F'] == 1 and res['summary']['unresolved'] == 0


def test_none_counted_not_listed_unless_asked():
    sample = [A1, *NO_EVIDENCE]
    res = ge.lookup(sample)
    assert res['summary']['none'] >= 1
    assert all(r['status'] for r in res['rows'])
    res2 = ge.lookup(sample, include_none=True)
    assert len(res2['rows']) == len(res['rows']) + res['summary']['none']
    assert any(r['status'] is None and r['category'] == 'no_evidence' for r in res2['rows'])


def test_nearest_gene_cap():
    assert ge.nearest_gene('chr1', 10_000_900) == ('DEMO1', 900)
    assert ge.nearest_gene('chr1', 90_000_000) == (None, None)   # more than 2 Mb away
    assert ge.nearest_gene('chrUn', 1) == (None, None)


# ── Input parsing ────────────────────────────────────────────────────────────

def test_text_parsing_dedup_case_and_invalid():
    rsids, invalid = ge.extract_rsids_from_text(
        'rsid,genotype\nRS7412,CT\nrs7412\n"rs7903146"\nhello world\n\n# comment\nrs12x\n')
    assert rsids == ['rs7412', 'rs7903146']
    assert invalid == 3   # header, "hello world", "rs12x"


def test_xlsx_parsing_reads_only_rsids():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(['sample', 'rs7412', 'rs7903146'])   # SNPs across columns
    ws.append(['S001', 'CT', 'TT'])                 # genotype row: no rsID
    ws.append(['rs7553', None, None])
    buf = io.BytesIO()
    wb.save(buf)
    rsids, invalid = ge.extract_rsids_from_xlsx(buf.getvalue())
    assert rsids == ['rs7412', 'rs7903146', 'rs7553']
    assert invalid == 1


# ── HTTP ─────────────────────────────────────────────────────────────────────

def test_lookup_json(client):
    r = client.post('/api/v2/gene-evidence/lookup', json={'rsids': [A1, 'junk', MULTI]})
    assert r.status_code == 200
    body = r.get_json()
    assert body['summary']['A'] == 1 and body['summary']['invalid'] == 1
    assert {l['code'] for l in body['legend']} == set(ge.STATUSES)
    assert 'sources' in body['meta']


def test_lookup_plain_text_and_file(client):
    r = client.post('/api/v2/gene-evidence/lookup', data=f'{A1}\n{A2}\n', content_type='text/plain')
    assert r.get_json()['summary']['A'] == 2
    r = client.post('/api/v2/gene-evidence/lookup',
                    data={'file': (io.BytesIO(f'{A1}\n{A2}\n'.encode()), 'list.txt')},
                    content_type='multipart/form-data')
    assert r.get_json()['summary']['A'] == 2


@pytest.mark.parametrize('payload', [
    {'json': {'rsids': ['hello', '12345', '']}},
    {'json': {}},
    {'data': b'\x00\x01\x02 garbage', 'content_type': 'application/octet-stream'},
    {'data': {'file': (io.BytesIO(b'PK\x03\x04not really a zip'), 'x.xlsx')},
     'content_type': 'multipart/form-data'},
    {'data': {'file': (io.BytesIO(b'whatever'), 'old.xls')}, 'content_type': 'multipart/form-data'},
])
def test_garbage_input_is_400(client, payload):
    r = client.post('/api/v2/gene-evidence/lookup', **payload)
    assert r.status_code == 400
    assert 'error' in r.get_json()


def test_export_xlsx(client):
    r = client.post('/api/v2/gene-evidence/export.xlsx', json={'rsids': [A1, MULTI, GWAS_NO_POSITION]})
    assert r.status_code == 200
    assert r.mimetype == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    wb = openpyxl.load_workbook(io.BytesIO(r.data))
    assert wb.sheetnames == ['README', 'Summary', 'SNP gene evidence']
    ws = wb['SNP gene evidence']
    assert ws.freeze_panes == 'B2' and ws.auto_filter.ref
    header = [c.value for c in ws[1]]
    data = [dict(zip(header, [c.value for c in row])) for row in ws.iter_rows(min_row=2)]
    assert len(data) == 4   # A + two alleles of the multi-allelic SNP + F
    assert data[0]['rsID'] == A1 and data[0]['status'].startswith('A')
    readme = ' '.join(str(c.value) for row in wb['README'].iter_rows() for c in row if c.value)
    assert 'Absence of evidence is not evidence of no effect.' in readme
    assert 'built_on' in readme


def test_lookup_gzip(client):
    import gzip, json
    r = client.post('/api/v2/gene-evidence/lookup', json={'rsids': [A1]},
                    headers={'Accept-Encoding': 'gzip, deflate'})
    assert r.headers['Content-Encoding'] == 'gzip'
    assert json.loads(gzip.decompress(r.data))['summary']['A'] == 1


def test_help_and_xlsx_caveats_match_doc(client):
    body = client.get('/api/v2/gene-evidence/help').get_json()
    md = body['markdown']
    assert len(body['legend']) == 6 and 'built_on' in body['meta']
    # The xlsx README carries the same caveats as docs/gene-evidence.md.
    for caveat in ge.CAVEATS:
        assert caveat in md, caveat
