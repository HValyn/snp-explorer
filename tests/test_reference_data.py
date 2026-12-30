"""
Sanity checks on the real reference DBs under DATA_DIR (skipped when absent).

These catch a bad rebuild of a DB, like the 2025-11-18 gencode_index.db that
stored chrom='0' on every row so no gene overlap ever matched.
"""
import sqlite3

import pytest

import app as appmod
from config import DB_PATHS

pytestmark = pytest.mark.refdata


def ro(name):
    return sqlite3.connect(f'file:{DB_PATHS[name]}?mode=ro', uri=True)


def test_gencode_index_looks_sane():
    con = ro('gencode')
    n, n_chrom, bad_chrom, no_name, inverted = con.execute(
        "SELECT count(*), count(DISTINCT chrom), sum(chrom NOT LIKE 'chr%'), "
        "sum(gene_name IS NULL), sum(txEnd <= txStart) FROM gene_index").fetchone()
    assert n > 400_000 and n_chrom >= 25
    assert bad_chrom == 0 and inverted == 0
    assert no_name < n * 0.01


@pytest.mark.parametrize('rsid,chrom,genes,sources', [
    ('rs429358', 'chr19', ['APOE'], {'dbSNP', 'ClinVar', 'dbNSFP'}),   # coding (APOE e4)
    ('rs1801133', 'chr1', ['MTHFR'], {'dbSNP', 'ClinVar', 'dbNSFP'}),  # coding
    ('rs4988235', 'chr2', ['MCM6'], {'dbSNP', 'ClinVar'}),             # intronic, LCT enhancer
    ('rs12913832', 'chr15', ['HERC2'], {'dbSNP', 'ClinVar'}),          # intronic, OCA2 enhancer
])
def test_lookup_variant_real(rsid, chrom, genes, sources):
    appmod._cache.clear()
    v = appmod.lookup_variant(rsid)
    assert set(v['sources_found']) == sources
    assert v['data']['common']['chrom'] == chrom
    assert v['data']['genes'] == genes


def test_gene_filter_real():
    appmod._cache.clear()
    variants = [{'rsid': rs, 'payload': appmod.lookup_variant(rs)} for rs in ('rs429358', 'rs4988235', 'rs7412')]
    out = appmod.apply_variant_filters(variants, {'genes': ['APOE']})
    assert [v['rsid'] for v in out] == ['rs429358', 'rs7412']


def test_common_track_coordinates_match_dbnsfp():
    """dbSNP chromStart is 0-based, dbNSFP position 1-based: the batch join relies on this."""
    c = ro('common').execute("SELECT chromStart FROM snp_index WHERE rsid='rs429358'").fetchone()[0]
    n = ro('dbnsfp').execute("SELECT position FROM rsid_index WHERE rsid='rs429358'").fetchone()[0]
    assert n == c + 1
