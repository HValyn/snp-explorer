"""The made-up demo data must stay usable by both lookup paths, and stay fictional."""
import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import make_sample_data as demo  # noqa: E402
from bulk_annotate import (annotate_and_score, build_connection, register_input_variants,  # noqa: E402
                           resolve_rsids_to_variants)

FILES = {'common': 'dbsnp_common_index.db', 'clinvar': 'dbsnp_clinvar_index.db',
         'dbnsfp': 'dbnsfp_index_expanded.db', 'gencode': 'gencode_index.db'}


@pytest.fixture(scope='module')
def out(tmp_path_factory):
    return demo.build(tmp_path_factory.mktemp('demo'))


def test_batch_pipeline_ranks_demo_variants(out):
    con = build_connection({k: str(out / f) for k, f in FILES.items()})
    ids = [f'rs{demo.FIRST_ID + i}' for i in range(demo.N_VARIANTS)]
    resolved, unresolved = resolve_rsids_to_variants(con, ids)
    assert unresolved == [ids[demo.NO_POSITION - 1]]
    register_input_variants(con, resolved)
    rows = annotate_and_score(con)
    top = max(rows, key=lambda r: r['priority'])
    assert top['clinvar_sig'] == 'Pathogenic' and top['priority'] > 80
    assert min(r['priority'] for r in rows) < 20


def test_everything_is_fictional(out):
    con = sqlite3.connect(out / FILES['dbnsfp'])
    rows = con.execute('SELECT rsid, genename FROM rsid_index').fetchall()
    assert all(r.startswith('rs99000') and re.fullmatch(r'(DEMO\d+;?)+', g) for r, g in rows)
