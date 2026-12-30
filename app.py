import os
import sqlite3
import json
import requests
import re
from flask import Flask, request, jsonify, Response, stream_with_context
from pathlib import Path
from io import StringIO
import csv
import threading
import time

app = Flask(__name__)

# Every route below needs a login, except those in auth.PUBLIC_ENDPOINTS.
from auth import init_auth
init_auth(app)

from batch_api import batch_api
app.register_blueprint(batch_api)
from gene_evidence_api import gene_evidence_api
app.register_blueprint(gene_evidence_api)

# --- Configuration ---
# Reference DB locations (DATA_DIR, default ./data) live in config.py, shared with batch_api.
from config import DB_PATHS, DATA_DIR, OLLAMA_HOST, OLLAMA_MODEL, OLLAMA_NUM_CTX, OLLAMA_THINK, OLLAMA_THINK_BUDGET
from filter_plan import build_filter_prompt, normalize_filter_plan, resolve_gene_names

OLLAMA_API_URL   = f"{OLLAMA_HOST}/api/generate"

# ── Simple in-process rsID cache (TTL 30 min) ────────────────────────────────
# Avoids hitting SQLite for the same rsID multiple times in a session.
_cache: dict = {}
_cache_lock = threading.Lock()
CACHE_TTL = 1800  # seconds

def _cache_get(key):
    with _cache_lock:
        entry = _cache.get(key)
        if entry and (time.time() - entry['ts']) < CACHE_TTL:
            return entry['val']
    return None

def _cache_set(key, val):
    with _cache_lock:
        _cache[key] = {'val': val, 'ts': time.time()}

# ── Database helpers ──────────────────────────────────────────────────────────

def get_db_connection(db_name):
    db_path = DB_PATHS.get(db_name)
    if not db_path or not Path(db_path).exists():
        return None
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def query_snp_sqlite(db_type, rsid):
    cache_key = f"{db_type}:{rsid}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    conn = get_db_connection(db_type)
    if not conn:
        return []
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM snp_index WHERE rsid = ?", (rsid,))
        rows = [dict(r) for r in cursor.fetchall()]
        _cache_set(cache_key, rows)
        return rows
    except Exception as e:
        print(f"Error querying {db_type}: {e}")
        return []
    finally:
        conn.close()


def query_gencode_overlap(chrom, start, end):
    cache_key = f"gencode:{chrom}:{start}:{end}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    conn = get_db_connection('gencode')
    if not conn:
        return []
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT DISTINCT gene_name FROM gene_index "
            "WHERE chrom = ? AND txStart < ? AND txEnd > ? AND gene_name IS NOT NULL "
            "ORDER BY gene_name",
            (chrom, end, start)
        )
        rows = [dict(r) for r in cursor.fetchall()]
        _cache_set(cache_key, rows)
        return rows
    except Exception as e:
        print(f"Error querying GENCODE: {e}")
        return []
    finally:
        conn.close()


def query_dbnsfp_sqlite(rsid):
    cache_key = f"dbnsfp:{rsid}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    conn = get_db_connection('dbnsfp')
    if not conn:
        return []
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM rsid_index WHERE rsid = ?", (rsid,))
        rows = [dict(r) for r in cursor.fetchall()]
        _cache_set(cache_key, rows)
        return rows
    except Exception as e:
        print(f"Error querying dbNSFP: {e}")
        return []
    finally:
        conn.close()


# ── Variant lookup (reused by multiple endpoints) ─────────────────────────────

def lookup_variant(rsid: str) -> dict:
    """
    Returns a fully assembled variant dict for a single rsID.
    All DB hits are cached, so repeated lookups are free.
    """
    data = {"rsid": rsid, "sources_found": [], "data": {}}

    common = query_snp_sqlite('common', rsid)
    if common:
        data['sources_found'].append('dbSNP')
        data['data']['common'] = common[0]
        chrom, start, end = common[0]['chrom'], common[0]['chromStart'], common[0]['chromEnd']
        genes = query_gencode_overlap(chrom, start, end)
        data['data']['genes'] = [g['gene_name'] for g in genes]  # gene symbols

    clinvar = query_snp_sqlite('clinvar', rsid)
    if clinvar:
        data['sources_found'].append('ClinVar')
        data['data']['clinvar'] = clinvar[0]

    nsfp = query_dbnsfp_sqlite(rsid)
    if nsfp:
        data['sources_found'].append('dbNSFP')
        data['data']['functional'] = nsfp[0]

    return data


# ── Prompt builders ───────────────────────────────────────────────────────────

DB_SCHEMA_DESC = """
Databases available:
1. Common (dbSNP): chrom, chromStart, ref, alts. Population MAF across several
   sources (GnomAD_MAF, Genomes1000_MAF, TOPMED_MAF, and others) — this table
   only contains variants at/above ~1% frequency; a variant's ABSENCE from
   this table does not mean it is rare, only that its frequency (if any) is
   below that threshold or unrecorded here.
2. GENCODE (v47): genes — symbols of every gene whose transcript overlaps the
   variant (e.g. APOE). Covers non-coding and intronic variants too.
3. dbNSFP: genename (gene symbol, only for coding variants), clinvar_clnsig (real ClinVar classification, e.g.
   "Pathogenic", "Pathogenic/Likely_pathogenic", "Benign|other"),
   clinvar_review (ClinVar review/confidence status), CADD_phred,
   REVEL_score, AlphaMissense_score, AlphaMissense_pred, SIFT_score,
   gnomAD_genomes_AF. Numeric score fields may contain multiple
   semicolon-separated values (one per overlapping transcript) — use the
   maximum value for severity assessment.
Clinical significance comes ONLY from dbNSFP's clinvar_clnsig field. Do not
use any "ucscNotes" field as a significance value — it is a QC/track-membership
flag (e.g. "clinvar,clinvarBenign,commonAll,"), not a pathogenicity call.
"""

SCORE_GUIDE = """
Score thresholds (use when data is present; if a field holds multiple
semicolon-separated values, use the most severe/highest one):
- CADD_phred ≥20 = likely deleterious, ≥30 = top 0.1% most damaging
- REVEL_score ≥0.5 = commonly used damaging threshold (0-1 scale)
- AlphaMissense_pred (one code per transcript): P or LP = likely pathogenic
  (damaging), A = ambiguous, B or LB = likely benign
- SIFT_score <0.05 = damaging
- clinvar_clnsig may combine terms with "/" (e.g. Pathogenic/Likely_pathogenic —
  treat as the more severe term) or list unrelated categories with "|" (e.g.
  "Benign|other", "Pathogenic|risk_factor" — risk_factor/association/
  drug_response/Affects are NOT pathogenicity calls, do not treat them as
  equivalent to Pathogenic/Benign)
- clinvar_review: "reviewed_by_expert_panel" or "practice_guideline" = high
  confidence; "criteria_provided,_conflicting_classifications" = explicitly
  flag as conflicting/low-confidence, do not state it as a settled call
Flag score conflicts and missing data explicitly rather than guessing.
"""

CONTEXT_INSTRUCTIONS = {
    'all': (
        "You are an expert genomics analyst. "
        "Give a concise overview: highlight pathogenic variants with rsIDs, "
        "use functional scores to assess severity, note missing annotations, "
        "and summarise MAF distribution. Be precise and scientific."
    ),
    'pathogenic': (
        "You are a clinical genomics specialist. "
        "Focus only on clinical actionability: disease/phenotype, ClinVar review strength, "
        "functional score corroboration. Flag any Pathogenic call where scores disagree. "
        "Recommend follow-up steps where evidence is strong."
    ),
    'missing': (
        "You are a bioinformatics QC specialist. "
        "Identify which databases are missing, assess impact, and recommend concrete "
        "follow-up: manual review targets, alternative sources (gnomAD v4, OMIM, ClinGen), "
        "and experimental validation priorities."
    ),
    'custom': (
        "You are an expert genomics analyst reviewing a user-defined subset. "
        "Identify shared characteristics, answer the user's question in that context, "
        "highlight outliers, and rank variants by likely impact using functional scores."
    ),
}


def build_contextual_prompt(user_question, variant_context, context_type='all', filter_description=None):
    instructions = CONTEXT_INSTRUCTIONS.get(context_type, CONTEXT_INSTRUCTIONS['all'])
    filter_clause = (
        f"Active filter: {filter_description}" if filter_description
        else "No filter applied — full result set."
    )
    # Trim variant context to keep prompt small: max 20 variants
    if isinstance(variant_context, list) and len(variant_context) > 20:
        context_data = variant_context[:20]
        trimmed_note = f"[Showing 20 of {len(variant_context)} variants]"
    else:
        context_data = variant_context
        trimmed_note = ""

    return (
        f"{instructions}\n\n"
        f"{filter_clause}\n"
        f"{SCORE_GUIDE}\n"
        f"{trimmed_note}\n"
        f"USER QUESTION: {user_question}\n\n"
        f"DATA:\n{json.dumps(context_data, separators=(',', ':'))}\n\n"
        f"Reply in plain text. Be concise. No markdown headers."
    )


# ── LLM helpers ───────────────────────────────────────────────────────────────

def _ollama_options(temperature: float, num_predict: int) -> dict:
    """With thinking on, the reasoning counts against num_predict, so it gets its own budget on top."""
    return {"temperature": temperature, "num_ctx": OLLAMA_NUM_CTX,
            "num_predict": num_predict + (OLLAMA_THINK_BUDGET if OLLAMA_THINK else 0)}


def _ollama_json(prompt: str, temperature: float = 0.05) -> dict:
    """Blocking JSON call to Ollama. Returns parsed dict or {}."""
    try:
        resp = requests.post(OLLAMA_API_URL, json={
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "options": _ollama_options(temperature, 512), "think": OLLAMA_THINK,
            "format": "json"
        }, timeout=30)
        resp.raise_for_status()
        return json.loads(resp.json()['response'])
    except Exception as e:
        print(f"Ollama JSON call failed: {e}")
        return {}


def _ollama_stream(prompt: str, temperature: float = 0.3):
    """
    Generator that yields text tokens from Ollama's streaming API.
    Each yielded value is a plain string token.
    """
    try:
        with requests.post(OLLAMA_API_URL, json={
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": True,
            "options": _ollama_options(temperature, 768), "think": OLLAMA_THINK,
        }, stream=True, timeout=120) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if line:
                    chunk = json.loads(line)
                    token = chunk.get("response", "")
                    if token:
                        yield token
                    if chunk.get("done"):
                        break
    except Exception as e:
        yield f"\n[Stream error: {e}]"


# ── Filter planning ──────────────────────────────────────────────────────────


def get_filter_plan(natural_query: str, variants_sample=None) -> dict:
    sample_info = ""
    if variants_sample:
        fp = {
            "common_fields": list(variants_sample[0].get('payload', {}).get('data', {}).get('common', {}).keys())[:12],
            "has_clinvar":   bool(variants_sample[0].get('payload', {}).get('data', {}).get('clinvar')),
            "has_functional": bool(variants_sample[0].get('payload', {}).get('data', {}).get('functional')),
        }
        sample_info = f"\nDataset preview: {json.dumps(fp)}"

    return normalize_filter_plan(_ollama_json(build_filter_prompt(natural_query, sample_info), temperature=0.05),
                                 natural_query)


# ── Filter / export helpers ───────────────────────────────────────────────────

def get_max_maf(variant):
    """
    Returns the highest population MAF found across the common-track columns,
    or None when no frequency data exists anywhere for this variant.

    IMPORTANT: dbsnp_common_index.db is UCSC's MAF>=1% filtered track — a
    variant absent from it is NOT evidence that it's common. Previously this
    defaulted to 1.0 ("assume common") when no data was found, which silently
    penalized genuinely rare/novel variants in the rarity score. None is the
    honest answer; callers must handle it explicitly rather than treating it
    as a frequency value.
    """
    common_data = variant.get('payload', {}).get('data', {}).get('common', {})
    vals = []
    for k, v in common_data.items():
        if k.endswith('_MAF') and v is not None:
            try:
                vals.append(float(v))
            except (ValueError, TypeError):
                pass
    return max(vals) if vals else None


# ── Variant priority scoring ────────────────────────────────────────────────
# The actual scoring logic lives in variant_scoring.py (shared with the bulk
# VCF/DuckDB pipeline in bulk_annotate.py) so the single-rsid lookup path and
# the batch path can never drift into scoring variants differently. This is
# a thin adapter: it maps lookup_variant()'s nested shape onto the flat dict
# variant_scoring.compute_priority_score expects.
#
# v1 of this block scored off dbsnp_clinvar_index.db's `ucscNotes`, which
# turned out (confirmed against real data) to be a QC/track-membership flag
# — e.g. "clinvar,clinvarBenign,commonAll," — not a significance value. It
# never contains "pathogenic" as a standalone term, so every pathogenic and
# uncertain-significance variant was silently scoring as if unclassified.
# It also read a `Polyphen2_HVAR_score` column that doesn't exist in this
# dbNSFP subset (the real column is `Polyphen2_HDIV_score`; REVEL/AlphaMissense
# are used instead here as they're stronger predictors and are what's
# actually present). Real ClinVar significance now comes from dbNSFP's
# `clinvar_clnsig` / `clinvar_review`, which are genuine ClinVar fields.
import variant_scoring


def compute_priority_score(variant) -> int:
    """Backward-compatible wrapper: same signature/return type v1 callers expect."""
    return score_variant(variant).priority


def score_variant(variant) -> variant_scoring.VariantScore:
    """Full scoring detail (ClinVar terms, stars, warnings, MAF source) for one variant."""
    fn = variant.get('payload', {}).get('data', {}).get('functional', {})
    return variant_scoring.compute_priority_score(fn, common_maf=get_max_maf(variant))


def get_missing_databases(sources_found):
    missing = [db for db in ['dbSNP', 'ClinVar', 'dbNSFP'] if db not in sources_found]
    return ', '.join(missing) if missing else 'None'


def flatten_variant_for_csv(variant):
    payload = variant.get('payload', {})
    data    = payload.get('data', {})
    common  = data.get('common', {})
    fn      = data.get('functional', {})
    maf     = get_max_maf(variant)

    # Same fallback + 0-based->1-based fix as viz_data's scored[] loop.
    if common.get('chrom') and common.get('chromStart') is not None:
        chrom, pos = common['chrom'], common['chromStart'] + 1
    elif fn.get('chromosome') and fn.get('position') is not None:
        chrom, pos = fn['chromosome'], fn['position']
    else:
        chrom, pos = '', ''

    return {
        'rsid':                  variant.get('rsid', ''),
        'chrom':                 chrom,
        'position':              pos,
        # ucscNotes is a QC/track-membership flag ("clinvar,clinvarBenign,commonAll,"),
        # NOT a significance value — dbNSFP's clinvar_clnsig is the real classification.
        'clinical_significance': fn.get('clinvar_clnsig') or 'Unknown',
        'clinvar_review_status': fn.get('clinvar_review') or '',
        'genes':                 ', '.join(data.get('genes', [])),
        'maf':                   maf if maf is not None else 'unknown',
        'databases_found':       ', '.join(payload.get('sources_found', [])),
        'missing_databases':     get_missing_databases(payload.get('sources_found', [])),
    }


def clinvar_display_category(variant) -> str:
    """One ClinVar label per variant for charts: its most severe recognised term
    (e.g. 'Pathogenic/Likely_pathogenic' -> 'Pathogenic'), 'Other' when it only has
    non-pathogenicity terms (risk_factor, drug_response...), else 'No ClinVar'."""
    fn = variant.get('payload', {}).get('data', {}).get('functional') or {}
    a = variant_scoring.assess_clinvar(fn.get('clinvar_clnsig'), None)
    if a.matched_terms:
        term = max(a.matched_terms, key=lambda t: variant_scoring.CLINVAR_TIER[t])
        return term[0].upper() + term[1:]
    return 'Other' if a.other_terms else 'No ClinVar'


def variant_gene_symbols(variant) -> set:
    """Upper-cased gene symbols for a variant: GENCODE overlaps plus dbNSFP genename."""
    data = variant.get('payload', {}).get('data', {})
    symbols = {g.upper() for g in data.get('genes', []) if g}
    genename = (data.get('functional') or {}).get('genename') or ''
    symbols.update(g.strip().upper() for g in genename.split(';') if g.strip() not in ('', '.'))
    return symbols


def _number(value):
    """A numeric filter value; None for unset, blank ('' from a cleared input) or junk."""
    try:
        return float(value) if value not in (None, '') else None
    except (TypeError, ValueError):
        return None


def apply_variant_filters(variants, filters):
    filtered = variants

    if filters.get('clinical_significance'):
        # ucscNotes (dbsnp_clinvar_index.db) is a QC/track-membership flag —
        # e.g. "clinvar,clinvarBenign,commonAll," — and never contains terms
        # like "pathogenic" as a standalone value, so filtering against it
        # silently matched nothing for anything but a coincidental "benign"
        # substring hit. dbNSFP's clinvar_clnsig carries the real
        # classification and is the correct field to filter on.
        # Matches any term of a combined call, so "Pathogenic" also keeps
        # "Pathogenic/Likely_pathogenic" and "Pathogenic|risk_factor" (same as the frontend).
        wanted = {s.replace('_', ' ').strip().lower() for s in filters['clinical_significance']}
        filtered = [
            v for v in filtered
            if wanted & set(variant_scoring._split_clinvar_terms(
                (v.get('payload', {}).get('data', {}).get('functional') or {}).get('clinvar_clnsig') or ''))
        ]

    if filters.get('missing_databases'):
        missing_dbs = filters['missing_databases']
        filtered = [
            v for v in filtered
            if any(db not in v.get('payload', {}).get('sources_found', []) for db in missing_dbs)
        ]

    if filters.get('present_databases'):
        present_dbs = filters['present_databases']
        filtered = [
            v for v in filtered
            if all(db in v.get('payload', {}).get('sources_found', []) for db in present_dbs)
        ]

    if (threshold := _number(filters.get('maf_threshold'))) is not None:
        # get_max_maf() now returns None for "no frequency data anywhere"
        # rather than defaulting to 1.0. Excluding unknowns from a rarity
        # filter is a deliberate, conservative choice (we genuinely don't
        # know if they're rare) — revisit if you'd rather surface them.
        filtered = [
            v for v in filtered
            if (m := get_max_maf(v)) is not None and m < threshold
        ]

    if (floor := _number(filters.get('maf_min'))) is not None:
        filtered = [v for v in filtered if (m := get_max_maf(v)) is not None and m >= floor]

    if (min_cadd := _number(filters.get('min_cadd'))) is not None:
        filtered = [
            v for v in filtered
            if (c := variant_scoring.max_transcript_score(
                (v.get('payload', {}).get('data', {}).get('functional') or {}).get('CADD_phred'))) is not None
            and c >= min_cadd
        ]

    if filters.get('genes'):
        wanted = {g.strip().upper() for g in filters['genes'] if g.strip()}
        filtered = [v for v in filtered if wanted & variant_gene_symbols(v)]

    return filtered


# ── Stream variant lookup ──────────────────────────────────────────────────────

def unified_variant_stream(rsid_list):
    total = len(rsid_list)
    yield f"data: {json.dumps({'type': 'status', 'message': f'Analysing {total} variants...'})}\n\n"
    for i, rsid in enumerate(rsid_list, 1):
        vd = lookup_variant(rsid)
        progress = int((i / total) * 100)
        if vd['sources_found']:
            yield f"data: {json.dumps({'type': 'variant_found', 'rsid': rsid, 'payload': vd, 'progress': progress})}\n\n"
        else:
            yield f"data: {json.dumps({'type': 'variant_missing', 'rsid': rsid})}\n\n"
    yield f"data: {json.dumps({'type': 'complete', 'total': total})}\n\n"


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.route('/api/stream_analysis', methods=['POST'])
def stream_analysis():
    data   = request.json
    rs_ids = data.get('rs_id_list', [])
    if not rs_ids:
        return jsonify({"error": "No rsIDs provided"}), 400
    return Response(
        stream_with_context(unified_variant_stream(rs_ids)),
        mimetype='text/event-stream'
    )


@app.route('/api/chat_analysis', methods=['POST'])
def chat_analysis():
    """
    Streams the LLM response token-by-token so the frontend can display
    output progressively rather than waiting 20+ seconds for the full reply.

    Request body:
        user_question     str   – the user's question
        variant_context   any   – variant data (list or dict)
        context_type      str   – all | pathogenic | missing | custom
        filter_description str  – optional plain-English filter label
        stream            bool  – default true; set false for blocking response

    Streaming response (text/event-stream):
        data: {"type": "token",  "text": "..."}
        data: {"type": "done"}

    Non-streaming response (application/json):
        {"answer": "..."}
    """
    body               = request.json
    user_q             = body.get('user_question')
    variant_context    = body.get('variant_context')
    context_type       = body.get('context_type', 'all')
    filter_description = body.get('filter_description')
    do_stream          = body.get('stream', True)   # stream by default

    if not user_q:
        return jsonify({"error": "Missing user_question"}), 400

    prompt = build_contextual_prompt(user_q, variant_context, context_type, filter_description)

    if do_stream:
        def generate():
            for token in _ollama_stream(prompt, temperature=0.3):
                yield f"data: {json.dumps({'type': 'token', 'text': token})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        return Response(stream_with_context(generate()), mimetype='text/event-stream')

    # Blocking fallback
    try:
        resp = requests.post(OLLAMA_API_URL, json={
            "model":   OLLAMA_MODEL,
            "prompt":  prompt,
            "stream":  False,
            "options": _ollama_options(0.3, 768), "think": OLLAMA_THINK,
        }, timeout=120)
        resp.raise_for_status()
        return jsonify({"answer": resp.json().get('response', 'No response.')})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/chat_brief', methods=['POST'])
def chat_brief():
    """
    Returns a single-sentence answer fast (~80 tokens, non-streaming).
    Frontend calls this first; user presses "Full Analysis" to get the
    full streaming response from /api/chat_analysis.
    """
    body            = request.json
    user_q          = body.get('user_question')
    variant_context = body.get('variant_context')
    context_type    = body.get('context_type', 'all')

    if not user_q:
        return jsonify({"error": "Missing user_question"}), 400

    instructions = CONTEXT_INSTRUCTIONS.get(context_type, CONTEXT_INSTRUCTIONS['all'])
    brief_prompt = (
        f"{instructions}\n\n"
        f"DATA: {json.dumps(variant_context, separators=(',', ':'))}\n\n"
        f"USER QUESTION: {user_q}\n\n"
        f"Respond in EXACTLY ONE concise sentence (max 30 words). "
        f"State the single most important finding only. No caveats, no lists."
    )

    try:
        resp = requests.post(OLLAMA_API_URL, json={
            "model":   OLLAMA_MODEL,
            "prompt":  brief_prompt,
            "stream":  False,
            "options": _ollama_options(0.1, 80), "think": OLLAMA_THINK,
        }, timeout=30)
        resp.raise_for_status()
        answer = resp.json().get("response", "").strip()
        for sep in [". ", ".\n", "! ", "? "]:
            idx = answer.find(sep)
            if idx != -1 and idx > 20:
                answer = answer[:idx + 1]
                break
        return jsonify({"brief": answer})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/viz_data', methods=['POST'])
def viz_data():
    """
    Pre-aggregates variant data for frontend charts.
    Returns clinical breakdown, MAF distribution, functional scores,
    chromosome counts, and database coverage stats.
    """
    body     = request.json
    variants = body.get('variants', [])

    if not variants:
        return jsonify({"error": "No variants provided"}), 400

    total = len(variants)

    # Clinical significance
    sig_colors = {
        'pathogenic':             '#ef4444',
        'likely pathogenic':      '#f97316',
        'uncertain significance': '#eab308',
        'likely benign':          '#84cc16',
        'benign':                 '#22c55e',
    }
    sig_colors['conflicting classifications of pathogenicity'] = '#eab308'
    sig_counts = {}
    for v in variants:
        sig = clinvar_display_category(v)
        sig_counts[sig] = sig_counts.get(sig, 0) + 1

    clinical_breakdown = [
        {"sig": sig, "count": count, "color": sig_colors.get(sig.lower(), '#94a3b8')}
        for sig, count in sorted(sig_counts.items(), key=lambda x: -x[1])
    ]

    # MAF across populations
    pop_keys = {'GnomAD_MAF': 'gnomAD', 'GnomAD_exomes_MAF': 'gnomAD exomes',
                'Genomes1000_MAF': '1000 Genomes', 'TOPMED_MAF': 'TOPMed'}
    maf_rows = []
    for v in variants:
        common = v.get('payload', {}).get('data', {}).get('common', {})
        rsid   = v.get('rsid', '')
        for pop, label in pop_keys.items():
            val = common.get(pop)
            if val is not None:
                try:
                    maf_rows.append({
                        "rsid": rsid,
                        "population": label,
                        "maf": round(float(val), 6)
                    })
                except (ValueError, TypeError):
                    pass

    # Functional scores (top 50 most damaging each)
    cadd, sift, polyphen = [], [], []
    for v in variants:
        fn   = v.get('payload', {}).get('data', {}).get('functional', {})
        rsid = v.get('rsid', '')
        # dbNSFP holds one value per transcript ('1.0;1.0;.;1.0'): take the most
        # damaging one (highest CADD/PolyPhen, lowest SIFT), as variant_scoring does.
        for store_list, key, reduce_fn in [(cadd, 'CADD_phred', max), (sift, 'SIFT_score', min),
                                           (polyphen, 'Polyphen2_HDIV_score', max)]:
            vals = variant_scoring._parse_multi(fn.get(key))
            if vals:
                store_list.append({"rsid": rsid, "score": reduce_fn(vals)})

    cadd    = sorted(cadd,    key=lambda x: -x['score'])[:50]
    sift    = sorted(sift,    key=lambda x:  x['score'])[:50]
    polyphen= sorted(polyphen,key=lambda x: -x['score'])[:50]

    # Chromosome distribution
    chrom_counts = {}
    for v in variants:
        chrom = v.get('payload', {}).get('data', {}).get('common', {}).get('chrom', 'unknown')
        if chrom:
            chrom_counts[chrom] = chrom_counts.get(chrom, 0) + 1

    def chrom_key(item):
        c = item['chrom'].replace('chr', '')
        try:    return (0, int(c))
        except: return (1, c)

    chromosome_counts = sorted(
        [{"chrom": k, "count": v} for k, v in chrom_counts.items()], key=chrom_key
    )

    # Database coverage
    db_counts = {"dbSNP": 0, "ClinVar": 0, "dbNSFP": 0}
    for v in variants:
        for db in v.get('payload', {}).get('sources_found', []):
            if db in db_counts:
                db_counts[db] += 1

    source_coverage = [
        {"database": db, "count": cnt, "pct": round(cnt / total * 100, 1)}
        for db, cnt in db_counts.items()
    ]

    # Priority scoring: one pass, reused for the Manhattan plot, the
    # rarity/impact scatter, and the leaderboard so the score is computed
    # exactly once per variant.
    scored = []
    for v in variants:
        payload = v.get('payload', {})
        data    = payload.get('data', {})
        common  = data.get('common', {})
        fn      = data.get('functional', {})
        genes   = data.get('genes', [])  # GENCODE v47 gene symbols overlapping the variant

        vscore = score_variant(v)
        maf    = get_max_maf(v)

        # chrom/pos: prefer the common (dbSNP) track, converting its 0-based
        # BED-style chromStart to a 1-based genomic position; fall back to
        # dbNSFP's own chromosome/position (already 1-based) for variants
        # the common track doesn't cover — that track is MAF>=1% filtered,
        # so exactly the rare variants this tool is meant to surface are the
        # ones most likely to need this fallback. Previously this only ever
        # read the common track and showed "unknown:—" for anything else.
        if common.get('chrom') and common.get('chromStart') is not None:
            chrom, pos = common['chrom'], common['chromStart'] + 1
        elif fn.get('chromosome') and fn.get('position') is not None:
            chrom, pos = fn['chromosome'], fn['position']
        else:
            chrom, pos = 'unknown', None

        scored.append({
            "rsid":     v.get('rsid', ''),
            # Prefer dbNSFP's gene for coding variants (it is the gene the
            # scores refer to); otherwise the first overlapping GENCODE gene.
            "gene":     vscore.gene_symbol or (genes[0] if genes else ''),
            "chrom":    chrom,
            "pos":      pos,
            "sig":      fn.get('clinvar_clnsig') or 'Unknown',
            "clinvar_stars": vscore.clinvar.stars,
            "clinvar_conflicting": vscore.clinvar.conflicting,
            "cadd":     vscore.cadd,  # already max-across-transcripts via variant_scoring
            "maf":      round(maf, 6) if maf is not None else None,
            "maf_unknown": maf is None,
            "priority": vscore.priority,
            "warnings": vscore.warnings,
        })

    # Manhattan plot: every variant with a known chromosome + position,
    # ordered for cumulative x-axis placement on the frontend.
    manhattan_data = [
        {k: s[k] for k in ('rsid', 'gene', 'chrom', 'pos', 'sig', 'priority')}
        for s in scored if s['chrom'] != 'unknown' and s['pos'] is not None
    ]
    manhattan_data.sort(key=lambda s: chrom_key({'chrom': s['chrom']}))

    # Rarity vs impact scatter: only variants with both a known MAF and a CADD score.
    # (maf can now legitimately be None — "no frequency data anywhere" — since
    # get_max_maf no longer defaults unknowns to 1.0.)
    rarity_impact_data = [
        {k: s[k] for k in ('rsid', 'gene', 'sig', 'maf', 'cadd')}
        for s in scored if s['cadd'] is not None and s['maf'] is not None
    ]

    # Leaderboard: top 25 by priority score, ties broken by CADD.
    leaderboard = sorted(
        scored, key=lambda s: (-s['priority'], -(s['cadd'] or 0))
    )[:25]

    return jsonify({
        "total":               total,
        "clinical_breakdown":  clinical_breakdown,
        "maf_distribution":    maf_rows[:300],
        "score_distributions": {"cadd": cadd, "sift": sift, "polyphen": polyphen},
        "chromosome_counts":   chromosome_counts,
        "source_coverage":     source_coverage,
        "manhattan_data":      manhattan_data,
        "rarity_impact_data":  rarity_impact_data,
        "leaderboard":         leaderboard,
    })


@app.route('/api/smart_filter', methods=['POST'])
def smart_filter():
    data          = request.json
    natural_query = data.get('query', '').strip()
    variants      = data.get('variants', [])

    if not natural_query:
        return jsonify({"status": "error", "message": "No query provided"}), 400
    if not variants:
        return jsonify({"status": "error", "message": "No variants to filter"}), 400

    plan     = get_filter_plan(natural_query, variants[:3])
    if plan['filters']['genes']:
        present = set().union(*(variant_gene_symbols(v) for v in variants))
        plan['filters']['genes'] = resolve_gene_names(plan['filters']['genes'], present)
    filtered = apply_variant_filters(variants, plan['filters'])

    return jsonify({
        "status": "success",
        "data": {
            "filter_plan":        plan['filters'],
            "export_fields":      plan['export_fields'],
            "filter_description": plan['filter_description'],
            "chat_focus":         plan['chat_focus'],
            "filtered_variants":  filtered,
            "original_count":     len(variants),
            "filtered_count":     len(filtered),
        }
    })


@app.route('/api/export_filtered', methods=['POST'])
def export_filtered():
    data          = request.json
    variants      = data.get('variants', [])
    filters       = data.get('filters', {})
    export_format = data.get('format', 'csv')

    filtered = apply_variant_filters(variants, filters)

    if export_format == 'csv':
        output = StringIO()
        writer = csv.DictWriter(output, fieldnames=[
            'rsid', 'chrom', 'position', 'clinical_significance', 'clinvar_review_status',
            'genes', 'maf', 'databases_found', 'missing_databases'
        ])
        writer.writeheader()
        for v in filtered:
            writer.writerow(flatten_variant_for_csv(v))
        return Response(
            output.getvalue(),
            mimetype='text/csv',
            headers={'Content-Disposition': 'attachment; filename=filtered_variants.csv'}
        )
    return jsonify(filtered)


@app.route('/api/health', methods=['GET'])
def health():
    """Quick liveness check — useful for monitoring scripts."""
    db_status = {}
    for name, path in DB_PATHS.items():
        db_status[name] = Path(path).exists()
    try:
        r = requests.get(f"{OLLAMA_HOST}/api/tags", timeout=3)
        ollama_ok = r.status_code == 200
    except Exception:
        ollama_ok = False
    return jsonify({
        "status":  "ok",
        "databases": db_status,
        "ollama":  ollama_ok,
        "ollama_model": OLLAMA_MODEL,
    })


if __name__ == '__main__':
    import jobs
    jobs.fail_interrupted_jobs()
    host = os.environ.get('HOST', '127.0.0.1')   # 0.0.0.0 to serve other machines
    print(f"SNP Explorer API running on http://{host}:5000")
    # Use threaded=True so concurrent requests don't block each other
    app.run(host=host, debug=False, port=5000, threaded=True)