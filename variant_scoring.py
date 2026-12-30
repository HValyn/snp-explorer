"""
Variant priority scoring — v2.

Rebuilt against the actual schemas confirmed on the deployed .db files:
  - dbsnp_common_index.db / dbsnp_clinvar_index.db : snp_index   (UCSC .bb derived)
  - dbnsfp_index_expanded.db                        : rsid_index (dbNSFP subset)
  - gencode_index.db                                : gene_index (one row per transcript,
                                                        with transcript_id and gene_name)

Key corrections vs. the original compute_priority_score:
  1. ucscNotes is a QC/track-membership flag ("clinvar,clinvarBenign,commonAll,...")
     and NOT a significance value. It never contains "pathogenic" as a standalone
     term, so substring-matching against it silently failed for every
     pathogenic/uncertain-significance variant. Significance now comes only from
     dbNSFP's clinvar_clnsig, which carries real ClinVar classifications.
  2. clinvar_clnsig uses '/' for combined calls (Pathogenic/Likely_pathogenic) and
     '|' for multi-category calls (Benign|other). Both are split; the most severe
     *recognized pathogenicity term* wins. Non-severity categories (risk_factor,
     association, drug_response, Affects) are surfaced as a separate flag, not
     folded into the severity tier.
  3. clinvar_review is mapped onto ClinVar's real star-rating system and
     contributes a small, separate, transparent confidence bonus — it does not
     silently multiply/hide the base tier.
  4. dbNSFP score columns (CADD_phred, REVEL_score, AlphaMissense_score,
     gnomAD_genomes_AF, ...) are TEXT and semicolon-delimited across overlapping
     transcripts. Scores are parsed and reduced (max for severity scores, first
     valid value for allele frequency) before use — a naive float() cast on
     these silently fails or errors on multi-valued rows.
  5. Missing MAF is reported as "unknown", not defaulted to 1.0 ("assume
     common"). dbsnp_common_index.db is a MAF>=1% filtered UCSC track, so a
     variant absent from it is NOT evidence that it's common.
  6. Gene grouping uses dbnsfp.genename (the gene the scores refer to) first,
     then the GENCODE gene symbols overlapping the variant.

Every function here is pure (no DB/network access) so it can be unit-tested
directly and reused identically in the bulk DuckDB pipeline and the
single-rsid lookup path.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Optional


# ── ClinVar significance tiers ──────────────────────────────────────────────
# Only true pathogenicity-spectrum terms get a severity tier. Anything else
# observed in clinvar_clnsig (risk_factor, association, drug_response,
# Affects, other, not_provided, no_classification_for_the_single_variant) is
# real ClinVar vocabulary but answers a different clinical question than
# "how likely is this variant to be disease-causing" — surfaced separately
# via `other_clinvar_terms` instead of being scored.
CLINVAR_TIER = {
    'pathogenic':          40,
    'likely pathogenic':   30,
    'uncertain significance': 15,
    'conflicting classifications of pathogenicity': 15,
    'likely benign':       5,
    'benign':              0,
}
CLINVAR_TIER_UNKNOWN = 10  # no ClinVar record at all (distinct from "uncertain significance")

# Non-severity ClinVar categories worth surfacing but not scoring as pathogenicity.
CLINVAR_OTHER_TERMS = {'risk factor', 'association', 'drug response', 'affects', 'other'}

# ClinVar review status -> star rating (mirrors ClinVar's own system exactly).
REVIEW_STARS = {
    'practice_guideline':                                    4,
    'reviewed_by_expert_panel':                               3,
    'criteria_provided,_multiple_submitters,_no_conflicts':   2,
    'criteria_provided,_single_submitter':                    1,
    'criteria_provided,_conflicting_classifications':         1,  # 1 star, but flagged as conflicting
    'no_assertion_criteria_provided':                         0,
    'no_classification_provided':                             0,
    'no_classification_for_the_single_variant':               0,
    'no_classifications_from_unflagged_records':              0,
}
STAR_CONFIDENCE_BONUS = {4: 5, 3: 4, 2: 2, 1: 1, 0: 0}


def _split_clinvar_terms(raw: str) -> list[str]:
    """clinvar_clnsig uses both '/' (combined calls) and '|' (multi-category)."""
    normalized = raw.replace('_', ' ').strip()
    terms = []
    for chunk in normalized.split('|'):
        terms.extend(chunk.split('/'))
    return [t.strip().lower() for t in terms if t.strip()]


@dataclass
class ClinVarAssessment:
    tier: int
    matched_terms: list[str] = field(default_factory=list)
    other_terms: list[str] = field(default_factory=list)
    conflicting: bool = False
    stars: Optional[int] = None
    confidence_bonus: int = 0
    has_record: bool = False


def assess_clinvar(clnsig: Optional[str], review: Optional[str]) -> ClinVarAssessment:
    """
    Score ClinVar significance from dbNSFP's clinvar_clnsig / clinvar_review.
    Takes the MOST SEVERE recognized term when multiple are present (a
    combined call like "Pathogenic/Likely_pathogenic" should not be diluted
    towards the milder term — for a triage tool, worst-case is the safe
    default; genuinely conflicting calls are flagged separately below).
    """
    if not clnsig or not clnsig.strip():
        return ClinVarAssessment(tier=CLINVAR_TIER_UNKNOWN, has_record=False)

    terms = _split_clinvar_terms(clnsig)
    matched = [t for t in terms if t in CLINVAR_TIER]
    other = [t for t in terms if t in CLINVAR_OTHER_TERMS]

    tier = max((CLINVAR_TIER[t] for t in matched), default=CLINVAR_TIER_UNKNOWN)
    conflicting = 'conflicting classifications of pathogenicity' in terms

    stars = None
    bonus = 0
    if review:
        review_key = review.strip()
        if review_key in REVIEW_STARS:
            stars = REVIEW_STARS[review_key]
            bonus = STAR_CONFIDENCE_BONUS[stars]
        if 'conflicting_classifications' in review_key:
            conflicting = True

    return ClinVarAssessment(
        tier=tier,
        matched_terms=matched,
        other_terms=other,
        conflicting=conflicting,
        stars=stars,
        confidence_bonus=bonus,
        has_record=bool(matched or other),
    )


# ── dbNSFP semicolon-delimited multi-transcript value parsing ──────────────

def _parse_multi(raw: Optional[str]) -> list[float]:
    """
    dbNSFP repeats scores per overlapping transcript, delimited by ';', with
    '.' meaning "not applicable for this transcript". Returns the parseable
    floats only.
    """
    if raw is None:
        return []
    out = []
    for piece in str(raw).split(';'):
        piece = piece.strip()
        if piece in ('', '.'):
            continue
        try:
            out.append(float(piece))
        except ValueError:
            continue
    return out


def max_transcript_score(raw: Optional[str]) -> Optional[float]:
    """Worst-case (most damaging) value across transcripts — used for CADD/REVEL/AlphaMissense."""
    vals = _parse_multi(raw)
    return max(vals) if vals else None


def first_valid_value(raw: Optional[str]) -> Optional[float]:
    """
    For fields that shouldn't vary by transcript (allele frequency) but are
    still stored in the same semicolon-delimited format — take the first
    parseable value rather than max, since AF has no "worst case" direction.
    """
    vals = _parse_multi(raw)
    return vals[0] if vals else None


# ── Rarity ───────────────────────────────────────────────────────────────

RARITY_BANDS = [(0.001, 20), (0.01, 10), (0.05, 5)]


@dataclass
class RarityAssessment:
    maf: Optional[float]   # None = genuinely unknown, not "assumed common"
    source: str            # 'gnomad_common_track' | 'dbnsfp_gnomad' | 'unknown'
    rarity_term: float


def assess_rarity(common_row_maf: Optional[float], dbnsfp_af_raw: Optional[str]) -> RarityAssessment:
    """
    common_row_maf: a MAF value already present as REAL in dbsnp_common_index.db
                     (only populated for variants at/above ~1% MAF — that table's
                     own inclusion criterion).
    dbnsfp_af_raw:   raw (possibly semicolon-delimited) gnomAD_genomes_AF text
                     from dbNSFP, used as a backstop when the variant isn't in
                     the common track at all.
    IMPORTANT: absence from both sources means "no frequency data available",
    which is NOT evidence of being common. It's scored as unknown (no rarity
    bonus, no penalty) rather than defaulted to MAF=1.0.
    """
    if common_row_maf is not None:
        maf = common_row_maf
        source = 'gnomad_common_track'
    else:
        maf = first_valid_value(dbnsfp_af_raw)
        source = 'dbnsfp_gnomad' if maf is not None else 'unknown'

    if maf is None:
        return RarityAssessment(maf=None, source='unknown', rarity_term=0)

    rarity_term = 0
    for threshold, points in RARITY_BANDS:
        if maf < threshold:
            rarity_term = points
            break
    return RarityAssessment(maf=maf, source=source, rarity_term=rarity_term)


# ── Composite priority score ────────────────────────────────────────────

CADD_WEIGHT, CADD_CAP = 30, 40
CONCORDANCE_BONUS = 10
CADD_DAMAGING_MIN = 20
REVEL_DAMAGING_MIN = 0.5           # REVEL: 0-1, >0.5 commonly used as damaging threshold

# AlphaMissense_pred in dbNSFP, per transcript. Checked against AlphaMissense_score in
# dbnsfp_index_expanded.db: B and LB are both < 0.34 (likely benign), A is 0.34-0.564
# (ambiguous), P and LP are both > 0.564 (likely pathogenic) -- AlphaMissense's own cutoffs.
# Ordered mildest -> most damaging; the long-form names are accepted too.
ALPHAMISSENSE_CLASSES = {
    'b': ('B', 0), 'lb': ('LB', 0), 'likely_benign': ('LB', 0),
    'a': ('A', 1), 'ambiguous': ('A', 1),
    'lp': ('LP', 2), 'p': ('P', 2), 'likely_pathogenic': ('LP', 2),
}
ALPHAMISSENSE_DAMAGING_RANK = 2


def worst_alphamissense(raw: Optional[str]) -> Optional[str]:
    """Most damaging AlphaMissense class across transcripts ('B','LB','A','LP','P'), or None."""
    best = None
    for piece in str(raw or '').split(';'):
        cls = ALPHAMISSENSE_CLASSES.get(piece.strip().lower())
        if cls and (best is None or cls[1] > best[1]):
            best = cls
    return best[0] if best else None


@dataclass
class VariantScore:
    priority: int
    clinvar: ClinVarAssessment
    rarity: RarityAssessment
    cadd: Optional[float]
    revel: Optional[float]
    alphamissense_pred: Optional[str]
    concordant: bool
    gene_symbol: Optional[str]
    warnings: list[str] = field(default_factory=list)


def compute_priority_score(row: dict, common_maf: Optional[float] = None) -> VariantScore:
    """
    row: a dict-like record from dbnsfp.rsid_index (or equivalent joined row)
         with keys: clinvar_clnsig, clinvar_review, CADD_phred, REVEL_score,
         AlphaMissense_score, AlphaMissense_pred, gnomAD_genomes_AF, genename.
    common_maf: MAF pulled from dbsnp_common_index.db for this position, if
         a matching row exists there (None if not found).
    """
    warnings = []

    cv = assess_clinvar(row.get('clinvar_clnsig'), row.get('clinvar_review'))
    rarity = assess_rarity(common_maf, row.get('gnomAD_genomes_AF'))
    if rarity.source == 'unknown':
        warnings.append('no_frequency_data')

    cadd = max_transcript_score(row.get('CADD_phred'))
    revel = max_transcript_score(row.get('REVEL_score'))
    am_pred = worst_alphamissense(row.get('AlphaMissense_pred'))
    am_damaging = am_pred is not None and ALPHAMISSENSE_CLASSES[am_pred.lower()][1] >= ALPHAMISSENSE_DAMAGING_RANK

    cadd_term = min(cadd / CADD_CAP * CADD_WEIGHT, CADD_WEIGHT) if cadd is not None else 0

    concordant = (
        cadd is not None and cadd >= CADD_DAMAGING_MIN and (
            (revel is not None and revel >= REVEL_DAMAGING_MIN) or
            am_damaging
        )
    )
    concordance_term = CONCORDANCE_BONUS if concordant else 0

    if cv.conflicting:
        warnings.append('conflicting_clinvar_classifications')
    if not cv.has_record and cadd is None and revel is None:
        warnings.append('no_annotation_found')

    priority = round(min(
        100,
        cv.tier + cv.confidence_bonus + cadd_term + rarity.rarity_term + concordance_term
    ))

    return VariantScore(
        priority=priority,
        clinvar=cv,
        rarity=rarity,
        cadd=cadd,
        revel=revel,
        alphamissense_pred=am_pred,
        concordant=concordant,
        gene_symbol=(row.get('genename') or '').split(';')[0].strip() or None,
        warnings=warnings,
    )
