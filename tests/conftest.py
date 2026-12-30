"""
Shared test setup.

Run from the repo root:  python -m pytest tests

Most tests need no reference data: they build variants in memory (make_variant)
or tiny SQLite fixture DBs (tiny_dbs). Tests marked `refdata` read the real DBs
under DATA_DIR and are skipped when those are missing (e.g. in CI).
"""
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# jobs.py creates jobs.db and job_results/ in the working directory at import
# time. Point it at a throwaway folder before anything imports it.
_TMP_RUN_DIR = Path(tempfile.mkdtemp(prefix='snp-explorer-tests-'))
_cwd = os.getcwd()
os.chdir(_TMP_RUN_DIR)
import jobs  # noqa: E402
os.chdir(_cwd)
jobs.JOBS_DB_PATH = str(_TMP_RUN_DIR / 'jobs.db')
jobs.RESULTS_DIR = _TMP_RUN_DIR / 'job_results'
jobs.RESULTS_DIR.mkdir(exist_ok=True)
jobs.init_jobs_db()

import auth  # noqa: E402
auth.USERS_DB_PATH = str(_TMP_RUN_DIR / 'users.db')   # never the real accounts

from config import DB_PATHS  # noqa: E402

REFDATA_AVAILABLE = all(os.path.exists(DB_PATHS[k]) for k in ('common', 'clinvar', 'gencode', 'dbnsfp'))


def pytest_configure(config):
    config.addinivalue_line('markers', 'refdata: needs the real reference DBs under DATA_DIR')


def pytest_unconfigure(config):
    shutil.rmtree(_TMP_RUN_DIR, ignore_errors=True)


def pytest_collection_modifyitems(config, items):
    if REFDATA_AVAILABLE:
        return
    skip = pytest.mark.skip(reason='reference DBs not available under DATA_DIR')
    for item in items:
        if 'refdata' in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def tmp_jobs(tmp_path, monkeypatch):
    """An empty job store in tmp_path."""
    monkeypatch.setattr(jobs, 'JOBS_DB_PATH', str(tmp_path / 'jobs.db'))
    monkeypatch.setattr(jobs, 'RESULTS_DIR', tmp_path / 'job_results')
    (tmp_path / 'job_results').mkdir()
    jobs.init_jobs_db()
    return jobs


def make_variant(rsid='rs1', *, common=None, clinvar=None, functional=None, genes=None, sources=None):
    """A variant in the shape the frontend sends back (lookup_variant() wrapped in {rsid, payload})."""
    data = {}
    if common is not None:
        data['common'] = common
    if clinvar is not None:
        data['clinvar'] = clinvar
    if functional is not None:
        data['functional'] = functional
    if genes is not None:
        data['genes'] = genes
    if sources is None:
        sources = [name for name, part in (('dbSNP', common), ('ClinVar', clinvar), ('dbNSFP', functional))
                   if part is not None]
    return {'rsid': rsid, 'payload': {'rsid': rsid, 'sources_found': sources, 'data': data}}


@pytest.fixture
def variant():
    return make_variant


# ── Tiny reference DBs for the DuckDB batch pipeline ─────────────────────────
# Same table and column names as the real DBs (only the columns the code reads).

COMMON_ROWS = [
    # rsid, chrom, chromStart (0-based), chromEnd, ref, alts, GnomAD, 1000G, TOPMED
    ('rs429358', 'chr19', 44908683, 44908684, 'T', 'C,', 0.15, 0.16, 0.14),
    ('rs100', 'chr1', 999, 1000, 'A', 'G,T,', None, 0.02, 0.03),
]
DBNSFP_ROWS = [
    # rsid, chromosome, position (1-based), ref, alt, genename, clnsig, review, CADD, REVEL, AM_score, AM_pred, gnomAD AF
    ('rs429358', 'chr19', 44908684, 'T', 'C', 'APOE;APOE', 'Conflicting_classifications_of_pathogenicity|other|risk_factor',
     'criteria_provided,_conflicting_classifications', '16.60', '0.229;0.229', '0.0349;0.0365', 'LB;B', None),
    ('rs200', 'chr17', 43094692, 'G', 'A', 'BRCA1', 'Pathogenic', 'reviewed_by_expert_panel',
     '35.0', '0.9', '0.99', 'P', '0.00001'),
]


@pytest.fixture
def tiny_dbs(tmp_path):
    """Builds minimal common/clinvar/dbnsfp/gencode SQLite DBs; returns a DB_PATHS-like dict."""
    paths = {k: str(tmp_path / f'{k}.db') for k in ('common', 'clinvar', 'dbnsfp', 'gencode')}

    for key in ('common', 'clinvar'):
        con = sqlite3.connect(paths[key])
        con.execute('CREATE TABLE snp_index (rsid TEXT, chrom TEXT, chromStart INTEGER, chromEnd INTEGER, '
                    'ref TEXT, alts TEXT, GnomAD_MAF REAL, Genomes1000_MAF REAL, TOPMED_MAF REAL)')
        con.executemany('INSERT INTO snp_index VALUES (?,?,?,?,?,?,?,?,?)', COMMON_ROWS)
        con.commit()
        con.close()

    con = sqlite3.connect(paths['dbnsfp'])
    con.execute('CREATE TABLE rsid_index (rsid TEXT, chromosome TEXT, position INTEGER, ref TEXT, alt TEXT, '
                'genename TEXT, aaref TEXT, aaalt TEXT, aapos TEXT, clinvar_clnsig TEXT, clinvar_id TEXT, '
                'clinvar_review TEXT, clinvar_trait TEXT, CADD_phred TEXT, REVEL_score TEXT, '
                'AlphaMissense_score TEXT, AlphaMissense_pred TEXT, gnomAD_genomes_AF TEXT, '
                'gnomAD_genomes_EUR_AF TEXT, gnomAD_genomes_AFR_AF TEXT, gnomAD_genomes_EAS_AF TEXT)')
    con.executemany(
        'INSERT INTO rsid_index (rsid, chromosome, position, ref, alt, genename, clinvar_clnsig, clinvar_review, '
        'CADD_phred, REVEL_score, AlphaMissense_score, AlphaMissense_pred, gnomAD_genomes_AF) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', DBNSFP_ROWS)
    con.commit()
    con.close()

    con = sqlite3.connect(paths['gencode'])
    con.execute('CREATE TABLE gene_index (transcript_id TEXT, gene_name TEXT, chrom TEXT, txStart INTEGER, txEnd INTEGER)')
    con.executemany('INSERT INTO gene_index VALUES (?,?,?,?,?)', [
        ('ENST1', 'APOE', 'chr19', 44905790, 44909393),
        ('ENST2', 'APOE', 'chr19', 44905795, 44909393),
        ('ENST3', 'APOC1', 'chr19', 44908000, 44912000),
        ('ENST4', None, 'chr19', 44908000, 44912000),
    ])
    con.commit()
    con.close()
    return paths
