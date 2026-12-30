"""
Batch annotation + report API — Flask blueprint.

Endpoints:
  POST /api/v2/batch/upload          submit a variant list or VCF for bulk annotation+scoring
  GET  /api/v2/batch/jobs            your jobs, newest first
  GET  /api/v2/batch/<job_id>/status poll job progress
  GET  /api/v2/batch/<job_id>/result full annotated+scored result (once done);
                                     ?summary=1 leaves out the per-variant rows
  GET  /api/v2/batch/<job_id>/leaderboard   top N by priority
  GET  /api/v2/batch/<job_id>/export.csv    CSV download of full result

Every job belongs to the account that submitted it. Someone else's job answers
404, the same as one that doesn't exist. g.user is set by auth.py.

Uses Pydantic directly for input validation (not FastAPI) — see the
Flask-vs-FastAPI discussion: this gets the validation benefit without adding
a second web framework to the app's dependency surface.
"""

from __future__ import annotations
from flask import Blueprint, g, request, jsonify, Response
from pydantic import BaseModel, Field, field_validator, ValidationError
from typing import Optional
import csv
import io

import jobs
import re
from bulk_annotate import (
    build_connection, register_input_variants, annotate_and_score,
    resolve_rsids_to_variants, deep_lookup_variant,
)
import variant_scoring

batch_api = Blueprint('batch_api', __name__, url_prefix='/api/v2/batch')

# Reference DB locations come from config.py (DATA_DIR) — shared with the main app.
from config import DB_PATHS

MAX_VARIANTS_PER_JOB = 500_000  # sanity ceiling, not a hard product limit — see note below

RESULT_MISSING = 'The result file of this report has been deleted.'

VALID_CHROMS = {f'chr{i}' for i in list(range(1, 23)) + ['X', 'Y', 'M']}
RSID_PATTERN = re.compile(r'^rs\d+$', re.IGNORECASE)


# ── Request validation ──────────────────────────────────────────────────────

class VariantIn(BaseModel):
    chrom: str
    pos: int = Field(gt=0)
    ref: str = Field(min_length=1)
    alt: str = Field(min_length=1)
    rsid: Optional[str] = None

    @field_validator('chrom')
    @classmethod
    def normalize_chrom(cls, v: str) -> str:
        v = v.strip()
        if not v.lower().startswith('chr'):
            v = f'chr{v}'
        if v not in VALID_CHROMS:
            raise ValueError(f"unrecognized chromosome '{v}'")
        return v

    @field_validator('ref', 'alt')
    @classmethod
    def upper_bases(cls, v: str) -> str:
        return v.strip().upper()


class BatchUploadIn(BaseModel):
    variants: list[VariantIn] = Field(min_length=1, max_length=MAX_VARIANTS_PER_JOB)


class RsidUploadIn(BaseModel):
    # Pre-filtered by filter_valid_rsids() before this model is constructed —
    # this only guards the degenerate "nothing valid at all" case. See that
    # function for why: a single stray token used to reject an entire
    # 150k-row upload, which is the wrong failure mode for real-world
    # exports that often have a header artifact or one bad row.
    rsids: list[str] = Field(min_length=1, max_length=MAX_VARIANTS_PER_JOB)


# Header/index artifacts that show up in real CSV exports and should never
# be treated as an rsID — e.g. pandas writing an unlabeled index column as
# "Unnamed: 0" when a CSV was saved without index=False and re-read.
HEADER_LIKE_PATTERN = re.compile(r'^(unnamed:?\s*\d*|index|rsid|rs_id|id)$', re.IGNORECASE)

# Column names worth searching for when a CSV has multiple columns and rsID
# isn't necessarily first.
RSID_COLUMN_NAMES = {'rsid', 'rs id', 'snp', 'snp id', 'variant id', 'id'}


def filter_valid_rsids(raw: list[str]) -> tuple[list[str], list[str]]:
    """
    Splits a raw token list into (valid_rsids, invalid_tokens) instead of
    raising on the first bad one. A handful of stray tokens in an otherwise-
    good 150k-row file shouldn't block the whole upload — the caller decides
    what to do with the invalid list (report it, warn if the ratio is high),
    rather than this function deciding for them by raising.
    """
    valid, invalid = [], []
    seen = set()
    for r in raw:
        r = (r or '').strip()
        if not r or HEADER_LIKE_PATTERN.match(r):
            continue  # header/index artifacts are silently skipped, not "invalid data"
        if RSID_PATTERN.match(r):
            key = r.lower()
            if key not in seen:
                seen.add(key)
                valid.append(key)
        else:
            invalid.append(r)
    return valid, invalid


# ── VCF parsing ──────────────────────────────────────────────────────────────

def parse_vcf_text(text: str) -> list[dict]:
    """
    Minimal VCF parser: pulls CHROM/POS/ID/REF/ALT from data lines, skips
    headers (## and #CHROM). Multi-allelic ALT ("A,T") is split into one
    variant per alt allele, since that's how the annotation DBs represent them.
    Does not attempt full VCF spec compliance (INFO/FORMAT parsing, structural
    variants) — those aren't needed for the annotation join and can be added
    later if a specific report needs them.
    """
    out = []
    for line in text.splitlines():
        if not line or line.startswith('#'):
            continue
        fields = line.split('\t')
        if len(fields) < 5:
            continue
        chrom, pos, vcf_id, ref, alt_field = fields[0], fields[1], fields[2], fields[3], fields[4]
        for alt in alt_field.split(','):
            if alt in ('.', '<NON_REF>'):
                continue
            out.append({
                'chrom': chrom,
                'pos': int(pos),
                'ref': ref,
                'alt': alt,
                'rsid': vcf_id if vcf_id and vcf_id != '.' else None,
            })
    return out


def parse_rsid_file_text(text: str) -> list[str]:
    """
    Parses a plain rsID list — one per line, or a CSV. For multi-column CSVs,
    auto-detects which column holds the rsID by name (rsid/snp_id/variant_id/...)
    rather than assuming it's always column 0 — a file structured as
    "chrom,pos,rsid,ref,alt" would otherwise silently pull chromosome values
    instead of rsIDs. Falls back to column 0 when no header row is present
    or no column name matches (single-column files, the common case).
    Returns raw tokens, NOT yet filtered for validity — filter_valid_rsids()
    does that separately so this function's only job is "which column".
    """
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return []

    rsid_col = 0
    first_fields = lines[0].split(',')
    if len(first_fields) > 1:
        for i, field in enumerate(first_fields):
            if field.strip().lower().replace('_', ' ') in RSID_COLUMN_NAMES:
                rsid_col = i
                break

    out = []
    for line in lines:
        fields = line.split(',')
        if rsid_col >= len(fields):
            continue
        out.append(fields[rsid_col].strip())
    return out


# ── Job execution ───────────────────────────────────────────────────────────

def _run_batch_job(job_id: str, variants: list[dict] | None, progress_cb, rsids: list[str] | None = None) -> dict:
    progress_cb('Connecting to reference databases', 0.05)
    con = build_connection(DB_PATHS)

    unresolved_rsids = []
    if rsids:
        progress_cb(f'Resolving {len(rsids)} rsIDs to positions', 0.1)
        variants, unresolved_rsids = resolve_rsids_to_variants(con, rsids)
        if not variants:
            raise ValueError(
                f"None of the {len(rsids)} submitted rsIDs were found in the local reference "
                f"databases. Check that they're valid dbSNP rsIDs."
            )

    progress_cb('Registering input variants', 0.15)
    register_input_variants(con, variants)

    progress_cb(f'Joining and scoring {len(variants)} variants', 0.3)
    scored = annotate_and_score(con)

    progress_cb('Building leaderboard and gene summary', 0.85)
    leaderboard = sorted(scored, key=lambda r: (-r['priority'], -(r['cadd'] or 0)))[:100]

    gene_summary: dict[str, dict] = {}
    for r in scored:
        gene = r.get('gene')
        if not gene:
            continue
        g = gene_summary.setdefault(gene, {'gene': gene, 'variant_count': 0, 'max_priority': 0, 'high_priority_count': 0})
        g['variant_count'] += 1
        g['max_priority'] = max(g['max_priority'], r['priority'])
        if r['priority'] >= 70:
            g['high_priority_count'] += 1
    gene_summary_list = sorted(gene_summary.values(), key=lambda g: -g['max_priority'])[:50]

    progress_cb('Finalizing', 0.98)
    return {
        'total': len(scored),
        'high_priority_count': sum(1 for r in scored if r['priority'] >= 70),
        'unresolved_count': sum(1 for r in scored if 'no_annotation_found' in r['warnings']),
        'unresolved_rsids': unresolved_rsids,  # rsIDs that resolved to nothing at all (rsID-mode only)
        'variants': scored,
        'leaderboard': leaderboard,
        'gene_summary': gene_summary_list,
    }


# ── Routes ───────────────────────────────────────────────────────────────────

@batch_api.route('/preview', methods=['POST'])
def preview():
    """
    Lightweight, synchronous parse-and-validate — no job, no DB join. Lets the
    frontend show "here's what we parsed, N variants, first 5 shown" before
    committing to a real (multi-minute) background job. This exists because
    a column-order mismatch between input modes previously produced a job
    that ran to completion on garbage input with no warning until the results
    came back wrong — validating before submission catches that immediately
    instead of after a multi-minute wait.
    """
    mode = request.form.get('mode') or (request.get_json(silent=True) or {}).get('mode', 'variants')

    if 'file' in request.files:
        text = request.files['file'].read().decode('utf-8', errors='replace')
        if mode == 'rsid_list':
            raw_rsids = parse_rsid_file_text(text)
            raw_variants = None
        else:
            raw_variants = parse_vcf_text(text)
            raw_rsids = None
    else:
        body = request.get_json(silent=True) or {}
        raw_variants = body.get('variants')
        raw_rsids = body.get('rsids')

    if raw_rsids is not None:
        valid, invalid = filter_valid_rsids(raw_rsids)
        if not valid:
            return jsonify({
                'error': 'No valid rsIDs found.',
                'details': [{'loc': ['rsids'], 'msg': f"None of the {len(raw_rsids)} lines looked like an rsID "
                             f"(expected format: rs1234567). First few: {invalid[:5]}"}]
            }), 400
        return jsonify({
            'kind': 'rsids',
            'total': len(valid),
            'preview': valid[:5],
            'invalid_count': len(invalid),
            'invalid_examples': invalid[:10],
            'input_count': len(raw_rsids),
        })

    raw_variants = raw_variants or []
    try:
        validated = BatchUploadIn(variants=raw_variants)
    except ValidationError as e:
        errors = [{'loc': err['loc'], 'msg': err['msg']} for err in e.errors()[:10]]
        return jsonify({'error': 'Invalid variant data', 'details': errors}), 400
    return jsonify({
        'kind': 'variants',
        'total': len(validated.variants),
        'preview': [v.model_dump() for v in validated.variants[:5]],
    })


@batch_api.route('/upload', methods=['POST'])
def upload():
    mode = request.form.get('mode', 'variants')
    name = None

    if 'file' in request.files:
        name = request.files['file'].filename
        text = request.files['file'].read().decode('utf-8', errors='replace')
        if mode == 'rsid_list':
            raw_rsids = parse_rsid_file_text(text)
            if not raw_rsids:
                return jsonify({'error': 'No rsIDs found in uploaded file.'}), 400
            raw_variants, raw_rsids_final = None, raw_rsids
        else:
            raw_variants = parse_vcf_text(text)
            if not raw_variants:
                return jsonify({'error': 'No variant records found in uploaded file.'}), 400
            raw_rsids_final = None
    else:
        body = request.get_json(silent=True) or {}
        raw_variants = body.get('variants')
        raw_rsids_final = body.get('rsids')
        name = body.get('name')
    name = name.strip()[:200] or None if isinstance(name, str) else None

    if raw_rsids_final:
        valid, invalid = filter_valid_rsids(raw_rsids_final)
        if not valid:
            return jsonify({
                'error': 'No valid rsIDs found.',
                'details': [{'loc': ['rsids'], 'msg': f"None of the {len(raw_rsids_final)} lines looked like an "
                             f"rsID (expected format: rs1234567). First few: {invalid[:5]}"}]
            }), 400
        if len(valid) > MAX_VARIANTS_PER_JOB:
            return jsonify({'error': f'Too many rsIDs for a single job (max {MAX_VARIANTS_PER_JOB}).'}), 400
        job_id = jobs.create_job(input_count=len(valid), owner_id=g.user['id'], name=name)
        jobs.run_job_in_background(job_id, _run_batch_job, None, rsids=valid)
        return jsonify({
            'job_id': job_id, 'input_count': len(valid),
            'invalid_count': len(invalid), 'invalid_examples': invalid[:10],
        }), 202

    raw_variants = raw_variants or []
    try:
        validated = BatchUploadIn(variants=raw_variants)
    except ValidationError as e:
        errors = [{'loc': err['loc'], 'msg': err['msg']} for err in e.errors()[:10]]
        return jsonify({'error': 'Invalid variant data', 'details': errors}), 400

    variant_dicts = [v.model_dump() for v in validated.variants]

    if len(variant_dicts) > MAX_VARIANTS_PER_JOB:
        # Note: at genuinely large scale (multi-million, whole-genome), this
        # single-job-single-thread approach should be chunked rather than run
        # as one job — flagged here rather than silently accepted.
        return jsonify({'error': f'Too many variants for a single job (max {MAX_VARIANTS_PER_JOB}).'}), 400

    job_id = jobs.create_job(input_count=len(variant_dicts), owner_id=g.user['id'], name=name)
    jobs.run_job_in_background(job_id, _run_batch_job, variant_dicts)
    return jsonify({'job_id': job_id, 'input_count': len(variant_dicts)}), 202


@batch_api.route('/jobs', methods=['GET'])
def list_jobs():
    return jsonify({'jobs': [{
        'job_id': job['id'],
        'name': job['name'],
        'status': job['status'],
        'progress': job['progress'],
        'input_count': job['input_count'],
        'created_at': job['created_at'],
        'error_message': job['error_message'],
        'has_result': jobs.has_result(job),
    } for job in jobs.list_jobs(g.user['id'])]})


@batch_api.route('/<job_id>/status', methods=['GET'])
def status(job_id):
    job = jobs.get_owned_job(job_id, g.user['id'])
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    return jsonify({
        'job_id': job['id'],
        'status': job['status'],
        'stage': job['stage'],
        'progress': job['progress'],
        'input_count': job['input_count'],
        'error_message': job['error_message'],
    })


@batch_api.route('/<job_id>/result', methods=['GET'])
def result(job_id):
    job = jobs.get_owned_job(job_id, g.user['id'])
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if job['status'] != 'done':
        return jsonify({'error': f"Job not finished (status: {job['status']})"}), 409
    data = jobs.load_job_result(job_id)
    if data is None:
        return jsonify({'error': RESULT_MISSING}), 410
    if request.args.get('summary') == '1':
        data.pop('variants', None)
    return jsonify(data)


@batch_api.route('/<job_id>/leaderboard', methods=['GET'])
def leaderboard(job_id):
    job = jobs.get_owned_job(job_id, g.user['id'])
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if job['status'] != 'done':
        return jsonify({'error': f"Job not finished (status: {job['status']})"}), 409
    data = jobs.load_job_result(job_id)
    if data is None:
        return jsonify({'error': RESULT_MISSING}), 410
    return jsonify({'leaderboard': data['leaderboard'], 'gene_summary': data['gene_summary']})


@batch_api.route('/<job_id>/export.csv', methods=['GET'])
def export_csv(job_id):
    job = jobs.get_owned_job(job_id, g.user['id'])
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if job['status'] != 'done':
        return jsonify({'error': f"Job not finished (status: {job['status']})"}), 409
    data = jobs.load_job_result(job_id)
    if data is None:
        return jsonify({'error': RESULT_MISSING}), 410

    buf = io.StringIO()
    fieldnames = ['rsid', 'chrom', 'pos', 'gene', 'clinvar_sig', 'clinvar_stars',
                  'clinvar_conflicting', 'cadd', 'revel', 'maf', 'maf_source',
                  'priority', 'warnings', 'allele_mismatch']
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction='ignore')
    writer.writeheader()
    for row in data['variants']:
        r = dict(row)
        r['warnings'] = ';'.join(r.get('warnings', []))
        writer.writerow(r)

    return Response(
        buf.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=variant_report_{job_id[:8]}.csv'}
    )


@batch_api.route('/<job_id>/variant/<chrom>/<int:pos>/<alt>', methods=['GET'])
def variant_detail(job_id, chrom, pos, alt):
    """
    On-demand full-depth lookup for one variant, for the detail drawer.
    Deliberately not precomputed for every row in a batch job — a 200k-variant
    job returns 200k reduced summaries; this re-queries just the one variant
    someone actually clicked into, for the raw multi-transcript scores and
    full population-frequency breakdown the summary view doesn't carry.
    job_id only decides access (it must be one of your jobs); the lookup itself
    is the same regardless of which job you came from.
    """
    if not jobs.get_owned_job(job_id, g.user['id']):
        return jsonify({'error': 'Job not found'}), 404
    if not chrom.lower().startswith('chr'):
        chrom = f'chr{chrom}'

    con = build_connection(DB_PATHS)
    raw = deep_lookup_variant(con, chrom, pos, alt)

    score = None
    if raw['dbnsfp']:
        common_maf = None
        if raw['common']:
            for key in ('GnomAD_MAF', 'Genomes1000_MAF', 'TOPMED_MAF'):
                if raw['common'].get(key) is not None:
                    common_maf = raw['common'][key]
                    break
        vscore = variant_scoring.compute_priority_score(raw['dbnsfp'], common_maf=common_maf)
        score = {
            'priority': vscore.priority,
            'clinvar_tier_terms': vscore.clinvar.matched_terms,
            'clinvar_other_terms': vscore.clinvar.other_terms,
            'clinvar_conflicting': vscore.clinvar.conflicting,
            'clinvar_stars': vscore.clinvar.stars,
            'clinvar_confidence_bonus': vscore.clinvar.confidence_bonus,
            'cadd': vscore.cadd,
            'revel': vscore.revel,
            'concordant': vscore.concordant,
            'warnings': vscore.warnings,
        }

    return jsonify({
        'chrom': chrom, 'pos': pos, 'alt': alt,
        'common': raw['common'],
        'dbnsfp_primary': raw['dbnsfp'],
        'dbnsfp_all_transcripts': raw['dbnsfp_all_transcripts'],
        'score': score,
        'found': raw['common'] is not None or raw['dbnsfp'] is not None,
    })