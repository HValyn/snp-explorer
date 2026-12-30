"""
Gene evidence API — Flask blueprint.

For each uploaded rsID: which gene public GWAS evidence points to, and how far
that can be trusted (status A–F). Everything is a lookup into the precomputed
`gene_evidence_lookup.db`. No science is recomputed here: if a rule needs
changing, the DB is rebuilt.

Endpoints:
  POST /api/v2/gene-evidence/lookup       rsID list → {summary, rows, meta, legend}
  POST /api/v2/gene-evidence/export.xlsx  same input → workbook (README, Summary, SNP gene evidence)

Input (both endpoints): multipart `file` (.txt/.csv/.tsv/.xlsx), or JSON
{"rsids": [...]} / {"text": "..."}, or a text/plain body. Optional
`include_none` (form field or JSON key) also lists resolved SNPs that have no
GWAS evidence.

Privacy: uploads are parsed in memory and only rsIDs are kept. Nothing is
written to disk and no job is created, so a genotype spreadsheet uploaded by
mistake leaves no trace (no jobs.db row, nothing in job_results/).
"""

from __future__ import annotations

import bisect
import gzip
import io
import json
import re
import sqlite3
import threading
from collections import defaultdict
from pathlib import Path

from flask import Blueprint, Response, jsonify, request

from config import DB_PATHS

HELP_MD = Path(__file__).resolve().parent / 'docs' / 'gene-evidence.md'

gene_evidence_api = Blueprint('gene_evidence_api', __name__, url_prefix='/api/v2/gene-evidence')

STATUSES = ['A', 'B', 'C', 'D', 'E', 'F']
RSID_RE = re.compile(r'^rs\d+$', re.IGNORECASE)
TOKEN_SPLIT_RE = re.compile(r'[\s,;|]+')
MAX_RSIDS = 1_000_000
NEAREST_GENE_MAX_BP = 2_000_000   # matches meta.nearest_gene in the lookup DB

# Display labels for the `category` sub-type. Presentation only; the
# categories themselves are assigned by the build script.
CATEGORY_LABELS = {
    'l2g_and_coloc_agree':         'L2G + coloc agree',
    'l2g_only':                    'single source: L2G only',
    'coloc_only_one_gene':         'single source: coloc only',
    'conflict_l2g_vs_coloc':       'conflict: L2G vs coloc',
    'coloc_only_multi_gene':       'conflict: several coloc genes',
    'conflict_l2g_across_studies': 'conflict: studies point to different genes',
    'weak_low_pip':                'weak: in a credible set, but PIP < 0.1',
    'credible_set_but_no_gene':    'in a credible set, no gene named',
    'gwas_catalog_only':           'GWAS Catalog hit, no credible set',
    'no_evidence':                 'no GWAS evidence',
}

# Researcher-facing text. Shown in the xlsx README; the page's
# help panel renders the same text from docs/gene-evidence.md.
README_TEXT = [
    ('What this shows.', 'For each SNP, the gene that public GWAS evidence points to, and how much to trust it. '
     'Sources: Open Targets Platform 26.09 (fine-mapped GWAS credible sets, locus-to-gene scores, '
     'eQTL/sQTL/pQTL colocalisation) and the GWAS Catalog (2026-11-19). Coordinates GRCh38.'),
    ('Status A–F', 'See legend. Only A is a reasonably confident gene assignment, and even A is not proof.'),
]
CAVEATS = [
    'Most array SNPs have no GWAS gene evidence. Arrays are built to tag variation, '
    'not to sit on causal variants.',
    'Being in a credible set means little on its own, because many common SNPs are in one. '
    'We therefore require a posterior probability (PIP) ≥ 0.1 before naming a gene (A–C).',
    "L2G's gene is the nearest gene about three-quarters of the time, and in a 2026 drug-outcome benchmark "
    'neither L2G nor eQTL colocalisation beat the nearest gene. Treat B as a lead.',
    '"Conflict" often means different traits act through different genes at the same locus. That is not an '
    'error. See the gene → traits column.',
    'Absence of evidence is not evidence of no effect.',
]
MULTI_ALLELIC_NOTE = 'multi-allelic: check which allele your array assays'
NOT_IN_DBSNP_NOTE = 'not in dbSNP common as an SNV: position unknown'


# ── Input parsing ────────────────────────────────────────────────────────────

def _norm_rsid(token) -> str | None:
    if token is None:
        return None
    t = str(token).strip().strip('"\'')
    return t.lower() if RSID_RE.match(t) else None


def extract_rsids_from_text(text: str) -> tuple[list[str], int]:
    """
    Returns (rsids, n_invalid_lines). Every token matching ^rs\\d+$ on a line
    is taken (so a CSV with an rsID column plus other columns works); a
    non-blank line with no rsID at all counts as invalid. Duplicates removed,
    first-seen order kept.
    """
    out: dict[str, None] = {}
    invalid = 0
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        found = False
        for tok in TOKEN_SPLIT_RE.split(line):
            r = _norm_rsid(tok)
            if r:
                out[r] = None
                found = True
        if not found:
            invalid += 1
    return list(out), invalid


def extract_rsids_from_xlsx(data: bytes) -> tuple[list[str], int]:
    """
    Reads every cell of every sheet, in memory, and keeps only rsID-shaped
    values. Works whether SNPs run down rows or across columns. Genotype
    calls and sample IDs are never stored: only the rsID strings leave here.
    A non-empty row with no rsID counts as invalid.
    """
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out: dict[str, None] = {}
    invalid = 0
    try:
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                found = False
                nonempty = False
                for v in row:
                    if v is None or v == '':
                        continue
                    nonempty = True
                    r = _norm_rsid(v)
                    if r:
                        out[r] = None
                        found = True
                if nonempty and not found:
                    invalid += 1
    finally:
        wb.close()
    return list(out), invalid


class InputError(ValueError):
    pass


def parse_request_input() -> tuple[list[str], int, bool]:
    """Returns (rsids, n_invalid, include_none) from the current Flask request."""
    include_none = False
    if 'file' in request.files:
        f = request.files['file']
        name = (f.filename or '').lower()
        data = f.read()
        include_none = _truthy(request.form.get('include_none'))
        if name.endswith('.xlsx') or data[:2] == b'PK':
            try:
                rsids, invalid = extract_rsids_from_xlsx(data)
            except Exception as e:   # corrupt / not really xlsx
                raise InputError(f'Could not read the spreadsheet: {e}') from None
        elif name.endswith('.xls'):
            raise InputError('Old .xls files are not supported; save as .xlsx or .csv.')
        else:
            rsids, invalid = extract_rsids_from_text(data.decode('utf-8', errors='replace'))
        del data
    elif request.is_json:
        body = request.get_json(silent=True) or {}
        include_none = _truthy(body.get('include_none'))
        if isinstance(body.get('rsids'), list):
            rsids, invalid = extract_rsids_from_text('\n'.join(str(x) for x in body['rsids']))
        else:
            rsids, invalid = extract_rsids_from_text(str(body.get('text') or ''))
    else:
        include_none = _truthy(request.form.get('include_none') or request.args.get('include_none'))
        text = request.form.get('text')
        if text is None:
            text = request.get_data(as_text=True) or ''
        rsids, invalid = extract_rsids_from_text(text)

    if not rsids:
        raise InputError('No rsIDs found. Expected IDs like rs7903146, one per line or in a column.')
    if len(rsids) > MAX_RSIDS:
        raise InputError(f'Too many rsIDs ({len(rsids):,}); the limit is {MAX_RSIDS:,}.')
    return rsids, invalid, include_none


def _truthy(v) -> bool:
    return v is True or str(v).lower() in ('1', 'true', 'yes', 'on')


# ── Reference data (small tables cached in memory) ───────────────────────────

_ref_lock = threading.Lock()
_ref: dict | None = None


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB_PATHS['gene_evidence']}?mode=ro", uri=True)
    con.execute('ATTACH DATABASE ? AS dbsnp', (f"file:{DB_PATHS['common']}?mode=ro",))
    return con


def reference_data() -> dict:
    """status_legend, meta and the protein-coding TSS index, loaded once."""
    global _ref
    with _ref_lock:
        if _ref is None:
            con = sqlite3.connect(f"file:{DB_PATHS['gene_evidence']}?mode=ro", uri=True)
            try:
                legend = [dict(code=c, label=l, meaning=m) for c, l, m in
                          con.execute('SELECT code, label, meaning FROM status_legend ORDER BY code')]
                meta = dict(con.execute('SELECT key, value FROM meta').fetchall())
                tss: dict[str, tuple[list[int], list[str]]] = {}
                by_chrom = defaultdict(list)
                for sym, chrom, pos in con.execute('SELECT symbol, chrom, tss FROM protein_coding_tss'):
                    by_chrom[chrom].append((pos, sym))
                for chrom, lst in by_chrom.items():
                    lst.sort()
                    tss[chrom] = ([p for p, _ in lst], [s for _, s in lst])
            finally:
                con.close()
            _ref = {'legend': legend, 'meta': meta, 'tss': tss}
    return _ref


def nearest_gene(chrom: str, pos: int) -> tuple[str | None, int | None]:
    """Nearest protein-coding TSS on the same chromosome, within 2 Mb."""
    entry = reference_data()['tss'].get(chrom.removeprefix('chr'))
    if not entry:
        return None, None
    positions, symbols = entry
    i = bisect.bisect_left(positions, pos)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(positions):
            d = abs(positions[j] - pos)
            if best is None or d < best[0]:
                best = (d, symbols[j])
    if best is None or best[0] > NEAREST_GENE_MAX_BP:
        return None, None
    return best[1], best[0]


# ── Lookup ───────────────────────────────────────────────────────────────────

def _is_primary(chrom: str) -> bool:
    return '_' not in chrom


def _chrom_sort_key(chrom: str):
    c = chrom.removeprefix('chr')
    return (0, int(c)) if c.isdigit() else (1, {'X': 23, 'Y': 24, 'M': 25, 'MT': 25}.get(c, 99))


def lookup(rsids: list[str], include_none: bool = False) -> dict:
    """
    rsIDs → gene evidence rows + summary. Batched: the input goes into a temp
    table and every step is a single join, so 160k rsIDs take seconds.

    Rules: rsID → dbSNP common (pos = chromStart + 1, one
    candidate per ALT, SNVs only) → vkey → variant_evidence. An rsID with no
    variant_evidence row but a GWAS Catalog hit is status F. A multi-allelic
    rsID with evidence for more than one allele gets one row per allele,
    flagged.
    """
    rsids = list(dict.fromkeys(rsids))
    con = _connect()
    try:
        con.execute('CREATE TEMP TABLE input_rsid(rsid TEXT PRIMARY KEY)')
        con.executemany('INSERT INTO input_rsid VALUES (?)', ((r,) for r in rsids))

        # 1. rsID → SNV candidates
        cand: dict[str, list[tuple]] = defaultdict(list)   # rsid → [(chrom, pos, ref, alt)]
        seen = set()
        for rsid, chrom, start, ref, alts in con.execute(
                'SELECT i.rsid, c.chrom, c.chromStart, c.ref, c.alts '
                # CROSS JOIN pins the loop order: without it SQLite scans all ~15M
                # snp_index rows instead of probing idx_rsid per input rsID.
                'FROM input_rsid i CROSS JOIN dbsnp.snp_index c ON c.rsid = i.rsid'):
            if not ref or len(ref) != 1:
                continue
            for alt in (alts or '').split(','):
                alt = alt.strip()
                if len(alt) != 1:
                    continue
                key = (rsid, chrom, start + 1, ref, alt)
                if key in seen:
                    continue
                seen.add(key)
                cand[rsid].append((chrom, start + 1, ref, alt))

        con.execute('CREATE TEMP TABLE cand(rsid TEXT, vkey TEXT)')
        con.executemany('INSERT INTO cand VALUES (?, ?)', (
            (rsid, f"{chrom.removeprefix('chr')}_{pos}_{ref}_{alt}")
            for rsid, lst in cand.items() for chrom, pos, ref, alt in lst))

        # 2. vkey → variant_evidence
        ev_cols = ['chrom', 'pos', 'ref', 'alt', 'category', 'status_code', 'l2g_gene', 'l2g_score',
                   'coloc_genes', 'genes_by_trait', 'max_pip', 'n_credible_sets', 'ot_traits']
        evidence = defaultdict(list)
        for row in con.execute(
                f"SELECT c.rsid, {', '.join('v.' + c for c in ev_cols)} "
                'FROM cand c CROSS JOIN variant_evidence v ON v.vkey = c.vkey'):
            evidence[row[0]].append(dict(zip(ev_cols, row[1:])))

        # 3. GWAS Catalog, for every input rsID (shown alongside A–E too)
        gwas = {r: (p, n, t) for r, p, n, t in con.execute(
            'SELECT g.rsid, g.min_p, g.n_traits, g.top_traits '
            'FROM input_rsid i CROSS JOIN gwas_catalog_hits g ON g.rsid = i.rsid')}
    finally:
        con.close()

    rows = []
    status_rsids = {s: set() for s in STATUSES}
    none_rsids, unresolved = [], []
    empty = {'l2g_gene': None, 'l2g_score': None, 'coloc_genes': None, 'genes_by_trait': None,
             'max_pip': None, 'n_credible_sets': None, 'ot_traits': None}

    for rsid in rsids:
        g = gwas.get(rsid)
        gw = {'gwas_min_p': g[0] if g else None, 'gwas_n_traits': g[1] if g else None,
              'gwas_top_traits': g[2] if g else None}
        if rsid not in cand:
            if not g:
                unresolved.append(rsid)
                continue
            # Status F is rsID-level (rule 4), so it applies even when dbSNP
            # common has no SNV record and the position is unknown.
            status_rsids['F'].add(rsid)
            rows.append({
                'rsid': rsid, 'chrom': None, 'pos': None, 'ref': None, 'alt': None,
                'status': 'F', 'category': 'gwas_catalog_only',
                'category_label': CATEGORY_LABELS['gwas_catalog_only'], **empty,
                'nearest_gene': None, 'nearest_gene_distance': None,
                'multi_allelic': False, 'note': NOT_IN_DBSNP_NOTE, **gw,
            })
            continue
        ev = evidence.get(rsid)
        if ev:
            multi = len(ev) > 1
            for e in ev:
                status = e.pop('status_code')
                status_rsids[status].add(rsid)
                e['chrom'] = _chr(e['chrom'])
                ng, nd = nearest_gene(e['chrom'], e['pos'])
                rows.append({
                    'rsid': rsid, **e, 'status': status,
                    'category_label': CATEGORY_LABELS.get(e['category'], e['category']),
                    'nearest_gene': ng, 'nearest_gene_distance': nd,
                    'multi_allelic': multi, 'note': MULTI_ALLELIC_NOTE if multi else None, **gw,
                })
            continue
        # no credible-set evidence: report at the primary-assembly position
        lst = sorted(cand[rsid], key=lambda c: (not _is_primary(c[0]),))
        chrom, pos, ref, _ = lst[0]
        alts = sorted({c[3] for c in lst if c[0] == chrom and c[1] == pos})
        if g:
            status, category = 'F', 'gwas_catalog_only'
            status_rsids['F'].add(rsid)
        else:
            none_rsids.append(rsid)
            if not include_none:
                continue
            status, category = None, 'no_evidence'
        ng, nd = nearest_gene(chrom, pos)
        rows.append({
            'rsid': rsid, 'chrom': _chr(chrom), 'pos': pos, 'ref': ref, 'alt': ','.join(alts),
            'status': status, 'category': category, 'category_label': CATEGORY_LABELS[category],
            **empty, 'nearest_gene': ng, 'nearest_gene_distance': nd,
            'multi_allelic': False, 'note': None, **gw,
        })

    order = {s: i for i, s in enumerate(STATUSES)}
    rows.sort(key=lambda r: (order.get(r['status'], 99), _chrom_sort_key(r['chrom'] or 'chrZZ'),
                             r['pos'] or 0, r['alt'] or '', r['rsid']))
    for r in rows:
        for k in ('genes_by_trait', 'coloc_genes', 'ot_traits', 'gwas_top_traits', 'l2g_gene'):
            if r.get(k) == '':
                r[k] = None

    summary = {s: len(status_rsids[s]) for s in STATUSES}
    summary.update({
        'none': len(none_rsids),
        'unresolved': len(unresolved),
        'input': len(rsids),
        'resolved': len(cand),
        'with_evidence': len(set().union(*status_rsids.values())),
        'multi_allelic_rsids': len({r['rsid'] for r in rows if r['multi_allelic']}),
        'rows': len(rows),
    })
    ref = reference_data()
    return {'summary': summary, 'rows': rows, 'meta': ref['meta'], 'legend': ref['legend'],
            'unresolved_examples': unresolved[:20]}


def _chr(chrom: str) -> str:
    return chrom if chrom.startswith('chr') else f'chr{chrom}'


# ── xlsx export ──────────────────────────────────────────────────────────────

XLSX_COLUMNS = [
    ('rsID', 'rsid', 12), ('chrom', 'chrom', 7), ('pos (GRCh38)', 'pos', 12), ('ref', 'ref', 5),
    ('alt', 'alt', 5), ('status', None, 30), ('L2G gene (≥0.5)', 'l2g_gene', 14),
    ('L2G score', 'l2g_score', 9), ('QTL-coloc genes', 'coloc_genes', 28),
    ('nearest protein-coding gene', 'nearest_gene', 14),
    ('distance to its TSS (bp)', 'nearest_gene_distance', 12),
    ('conflict: gene → traits', 'genes_by_trait', 45), ('max PIP', 'max_pip', 8),
    ('# credible sets', 'n_credible_sets', 9), ('Open Targets traits (≤5)', 'ot_traits', 60),
    ('GWAS Catalog traits (top 5, p<5e-8)', 'gwas_top_traits', 50), ('GWAS Catalog min p', 'gwas_min_p', 11),
    ('note', 'note', 40),
]


def build_xlsx(result: dict, invalid: int = 0) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    bold = Font(bold=True)
    head_fill = PatternFill('solid', fgColor='DDE4EE')
    wrap = Alignment(wrap_text=True, vertical='top')
    legend = {l['code']: l for l in result['legend']}
    s = result['summary']

    wb = Workbook()

    # README
    ws = wb.active
    ws.title = 'README'
    ws.column_dimensions['A'].width = 28
    ws.column_dimensions['B'].width = 110
    r = 1
    for head, body in README_TEXT:
        ws.cell(r, 1, head).font = bold
        ws.cell(r, 2, body).alignment = wrap
        r += 1
    r += 1
    ws.cell(r, 1, 'STATUS (sort by this column)').font = bold
    r += 1
    for code in STATUSES:
        l = legend.get(code)
        if l:
            ws.cell(r, 1, f"{code}  {l['label']}").font = bold
            ws.cell(r, 2, l['meaning']).alignment = wrap
            r += 1
    r += 1
    ws.cell(r, 1, 'Things to keep in mind').font = bold
    r += 1
    for c in CAVEATS:
        ws.cell(r, 2, f'• {c}').alignment = wrap
        r += 1
    ws.cell(r, 2, f'• Rows flagged "{MULTI_ALLELIC_NOTE}" have evidence for more than one allele at that '
                  'rsID; the status can differ by allele.').alignment = wrap
    r += 2
    ws.cell(r, 1, 'About this data').font = bold
    r += 1
    for k, v in result['meta'].items():
        ws.cell(r, 1, k)
        ws.cell(r, 2, v).alignment = wrap
        r += 1

    # Summary
    ws = wb.create_sheet('Summary')
    ws.append(['status', 'SNPs (distinct rsIDs)', 'meaning'])
    for c in ws[1]:
        c.font, c.fill = bold, head_fill
    for code in STATUSES:
        l = legend.get(code, {'label': '', 'meaning': ''})
        ws.append([f"{code}  {l['label']}", s[code], l['meaning']])
    ws.append(['no GWAS evidence', s['none'], 'Resolved in dbSNP, but in no credible set and not a GWAS Catalog hit.'])
    ws.append([])
    ws.append(['input rsIDs (distinct)', s['input']])
    ws.append(['resolved to an SNV in dbSNP common', s['resolved']])
    ws.append(['not resolved and no GWAS hit (absent from dbSNP common, or not an SNV)', s['unresolved']])
    ws.append(['lines / rows without an rsID (ignored)', invalid])
    ws.append(['multi-allelic rsIDs (one row per allele)', s['multi_allelic_rsids']])
    ws.column_dimensions['A'].width = 52
    ws.column_dimensions['B'].width = 20
    ws.column_dimensions['C'].width = 100
    for row in ws.iter_rows(min_row=2, max_row=1 + len(STATUSES) + 1, min_col=3, max_col=3):
        for c in row:
            c.alignment = wrap

    # SNP gene evidence
    ws = wb.create_sheet('SNP gene evidence')
    ws.append([c[0] for c in XLSX_COLUMNS])
    for c in ws[1]:
        c.font, c.fill = bold, head_fill
        c.alignment = Alignment(wrap_text=True, vertical='top')
    for row in result['rows']:
        out = []
        for _, key, _w in XLSX_COLUMNS:
            if key is not None:
                out.append(row.get(key))
        status = f"{row['status']}  {row['category_label']}" if row['status'] else row['category_label']
        out.insert(5, status)
        ws.append(out)
    for i, (_, _, w) in enumerate(XLSX_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = 'B2'
    ws.auto_filter.ref = f'A1:{get_column_letter(len(XLSX_COLUMNS))}{max(1, len(result["rows"]) + 1)}'

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── Routes ───────────────────────────────────────────────────────────────────

@gene_evidence_api.route('/lookup', methods=['POST'])
def lookup_route():
    try:
        rsids, invalid, include_none = parse_request_input()
    except InputError as e:
        return jsonify({'error': str(e)}), 400
    result = lookup(rsids, include_none=include_none)
    result['summary']['invalid'] = invalid
    body = json.dumps(result, separators=(',', ':')).encode()
    # ~25 MB for a ~160k-SNP list, ~3 MB gzipped (mostly trait text).
    if 'gzip' in request.headers.get('Accept-Encoding', ''):
        return Response(gzip.compress(body, compresslevel=5), mimetype='application/json',
                        headers={'Content-Encoding': 'gzip', 'Vary': 'Accept-Encoding'})
    return Response(body, mimetype='application/json')


@gene_evidence_api.route('/help', methods=['GET'])
def help_route():
    """Researcher note (docs/gene-evidence.md) plus legend and meta, for the help panel."""
    ref = reference_data()
    return jsonify({'markdown': HELP_MD.read_text(encoding='utf-8'),
                    'legend': ref['legend'], 'meta': ref['meta']})


@gene_evidence_api.route('/export.xlsx', methods=['POST'])
def export_route():
    try:
        rsids, invalid, include_none = parse_request_input()
    except InputError as e:
        return jsonify({'error': str(e)}), 400
    result = lookup(rsids, include_none=include_none)
    result['summary']['invalid'] = invalid
    data = build_xlsx(result, invalid=invalid)
    return Response(
        data,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': 'attachment; filename="snp_gene_evidence.xlsx"'},
    )
