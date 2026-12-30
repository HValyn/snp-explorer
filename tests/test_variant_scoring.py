"""Tests for variant_scoring.py (pure functions, no reference data needed)."""
import pytest

import variant_scoring as vs


# ── ClinVar ──────────────────────────────────────────────────────────────────

class TestAssessClinvar:
    def test_no_record_is_unknown_tier(self):
        for raw in (None, '', '   '):
            a = vs.assess_clinvar(raw, None)
            assert a.tier == vs.CLINVAR_TIER_UNKNOWN
            assert not a.has_record

    def test_combined_call_takes_most_severe_term(self):
        a = vs.assess_clinvar('Pathogenic/Likely_pathogenic', None)
        assert a.tier == vs.CLINVAR_TIER['pathogenic']
        assert a.matched_terms == ['pathogenic', 'likely pathogenic']

    def test_pipe_separated_other_terms_are_not_scored(self):
        a = vs.assess_clinvar('Benign|risk_factor', None)
        assert a.tier == vs.CLINVAR_TIER['benign']
        assert a.other_terms == ['risk factor']
        assert a.has_record

    def test_only_non_severity_terms(self):
        a = vs.assess_clinvar('drug_response', None)
        assert a.tier == vs.CLINVAR_TIER_UNKNOWN
        assert a.other_terms == ['drug response']
        assert a.has_record

    def test_unrecognised_term_is_not_a_record(self):
        a = vs.assess_clinvar('not_provided', None)
        assert a.tier == vs.CLINVAR_TIER_UNKNOWN
        assert not a.has_record

    def test_conflicting_from_significance(self):
        a = vs.assess_clinvar('Conflicting_classifications_of_pathogenicity|other|risk_factor', None)
        assert a.conflicting
        assert a.tier == 15

    def test_conflicting_from_review_status(self):
        a = vs.assess_clinvar('Pathogenic', 'criteria_provided,_conflicting_classifications')
        assert a.conflicting
        assert a.stars == 1 and a.confidence_bonus == 1

    @pytest.mark.parametrize('review,stars,bonus', [
        ('practice_guideline', 4, 5),
        ('reviewed_by_expert_panel', 3, 4),
        ('criteria_provided,_multiple_submitters,_no_conflicts', 2, 2),
        ('criteria_provided,_single_submitter', 1, 1),
        ('no_assertion_criteria_provided', 0, 0),
    ])
    def test_review_stars(self, review, stars, bonus):
        a = vs.assess_clinvar('Benign', review)
        assert (a.stars, a.confidence_bonus) == (stars, bonus)

    def test_unknown_review_status_gives_no_stars(self):
        a = vs.assess_clinvar('Benign', 'something_new')
        assert a.stars is None and a.confidence_bonus == 0


# ── dbNSFP multi-transcript values ───────────────────────────────────────────

@pytest.mark.parametrize('raw,expected', [
    (None, None),
    ('', None),
    ('.', None),
    ('.;.', None),
    ('16.60', 16.6),
    ('0.229;0.5;.;0.1', 0.5),
    ('abc;3', 3.0),
    (25, 25.0),
])
def test_max_transcript_score(raw, expected):
    assert vs.max_transcript_score(raw) == expected


@pytest.mark.parametrize('raw,expected', [
    (None, None),
    ('.;0.3;0.9', 0.3),
    ('0.01', 0.01),
])
def test_first_valid_value(raw, expected):
    assert vs.first_valid_value(raw) == expected


# ── Rarity ───────────────────────────────────────────────────────────────────

class TestAssessRarity:
    def test_common_track_wins_over_dbnsfp(self):
        r = vs.assess_rarity(0.2, '0.0001')
        assert (r.maf, r.source, r.rarity_term) == (0.2, 'gnomad_common_track', 0)

    def test_dbnsfp_backstop(self):
        r = vs.assess_rarity(None, '.;0.0005')
        assert (r.maf, r.source, r.rarity_term) == (0.0005, 'dbnsfp_gnomad', 20)

    def test_missing_everywhere_is_unknown_not_common(self):
        r = vs.assess_rarity(None, None)
        assert (r.maf, r.source, r.rarity_term) == (None, 'unknown', 0)

    @pytest.mark.parametrize('maf,points', [
        (0.0, 20), (0.0009, 20), (0.001, 10), (0.009, 10), (0.01, 5), (0.049, 5), (0.05, 0), (0.5, 0),
    ])
    def test_bands(self, maf, points):
        assert vs.assess_rarity(maf, None).rarity_term == points

    def test_zero_maf_from_common_track_is_kept(self):
        # 0.0 is falsy but is real data, not "missing".
        r = vs.assess_rarity(0.0, '0.3')
        assert r.maf == 0.0 and r.source == 'gnomad_common_track'


# ── Composite score ──────────────────────────────────────────────────────────

class TestComputePriorityScore:
    def test_empty_row(self):
        s = vs.compute_priority_score({})
        assert s.priority == vs.CLINVAR_TIER_UNKNOWN
        assert set(s.warnings) == {'no_frequency_data', 'no_annotation_found'}
        assert s.gene_symbol is None and not s.concordant

    def test_pathogenic_rare_damaging_caps_at_100(self):
        row = {'clinvar_clnsig': 'Pathogenic', 'clinvar_review': 'practice_guideline',
               'CADD_phred': '40', 'REVEL_score': '0.9', 'gnomAD_genomes_AF': '0.00001'}
        s = vs.compute_priority_score(row)
        # 40 tier + 5 stars + 30 CADD + 20 rarity + 10 concordance = 105 -> capped
        assert s.priority == 100
        assert s.concordant

    def test_cadd_term_is_proportional_and_capped(self):
        assert vs.compute_priority_score({'CADD_phred': '20'}, common_maf=0.3).priority == 10 + 15
        assert vs.compute_priority_score({'CADD_phred': '80'}, common_maf=0.3).priority == 10 + 30

    def test_concordance_needs_cadd_and_revel(self):
        assert not vs.compute_priority_score({'CADD_phred': '25', 'REVEL_score': '0.4'}).concordant
        assert not vs.compute_priority_score({'CADD_phred': '19', 'REVEL_score': '0.9'}).concordant
        assert vs.compute_priority_score({'CADD_phred': '25', 'REVEL_score': '.;0.6'}).concordant

    def test_gene_symbol_is_first_dbnsfp_gene(self):
        assert vs.compute_priority_score({'genename': 'APOE;APOE'}).gene_symbol == 'APOE'

    def test_conflicting_warning(self):
        s = vs.compute_priority_score({'clinvar_clnsig': 'Conflicting_classifications_of_pathogenicity'})
        assert 'conflicting_clinvar_classifications' in s.warnings

    def test_real_apoe_row(self):
        # rs429358 as stored in dbnsfp_index_expanded.db, with its common-track MAF.
        row = {'genename': 'APOE;APOE;APOE;APOE',
               'clinvar_clnsig': 'Conflicting_classifications_of_pathogenicity|other|risk_factor',
               'clinvar_review': 'criteria_provided,_conflicting_classifications',
               'CADD_phred': '16.60', 'REVEL_score': '0.229;0.229;0.229;0.229',
               'AlphaMissense_pred': 'LB;B;LB;LB'}
        s = vs.compute_priority_score(row, common_maf=0.468354)
        assert s.priority == round(15 + 1 + 16.6 / 40 * 30)
        assert s.gene_symbol == 'APOE'
        assert s.clinvar.conflicting and s.clinvar.other_terms == ['other', 'risk factor']
        assert s.alphamissense_pred == 'LB' and not s.concordant


@pytest.mark.parametrize('raw,expected', [
    (None, None), ('', None), ('.;.', None),
    ('LB;B;LB;LB', 'LB'),                 # B and LB are both "likely benign": first of the tied wins
    ('B;A;.', 'A'),
    ('LB;LP', 'LP'), ('P', 'P'), ('A;P;LP', 'P'),
    ('likely_pathogenic', 'LP'), (' lp ', 'LP'), ('junk;B', 'B'),
])
def test_worst_alphamissense(raw, expected):
    assert vs.worst_alphamissense(raw) == expected


@pytest.mark.parametrize('am,concordant', [
    ('LP;LP', True), ('P', True), ('B;LP', True),   # any transcript likely pathogenic
    ('A', False), ('LB;B', False), (None, False),
])
def test_alphamissense_concordance(am, concordant):
    # REVEL below threshold, so AlphaMissense alone decides concordance.
    s = vs.compute_priority_score({'CADD_phred': '30', 'REVEL_score': '0.1', 'AlphaMissense_pred': am})
    assert s.concordant is concordant


def test_alphamissense_needs_damaging_cadd_too():
    assert not vs.compute_priority_score({'CADD_phred': '15', 'AlphaMissense_pred': 'P'}).concordant
