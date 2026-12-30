"""
Stage 1+2 of the report pipeline: bulk position-based annotation + scoring.

Takes a list of (chrom, pos, ref, alt) — exactly what a VCF gives you, rsID
optional/absent — and returns every variant annotated and scored, without a
single per-variant Python-level SQLite query. This is the piece that makes
200,000 variants tractable: one DuckDB join instead of 200,000 round trips.

Requires: pip install duckdb --break-system-packages
"""

from __future__ import annotations
import duckdb
from variant_scoring import compute_priority_score


def build_connection(db_paths: dict[str, str]) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(':memory:')
    con.execute("INSTALL sqlite; LOAD sqlite;")
    con.execute(f"ATTACH '{db_paths['common']}'  AS common_db  (TYPE sqlite);")
    con.execute(f"ATTACH '{db_paths['clinvar']}' AS clinvar_db (TYPE sqlite);")
    con.execute(f"ATTACH '{db_paths['dbnsfp']}'  AS dbnsfp_db  (TYPE sqlite);")
    con.execute(f"ATTACH '{db_paths['gencode']}' AS gencode_db (TYPE sqlite);")
    return con


def register_input_variants(con: duckdb.DuckDBPyConnection, variants: list[dict]) -> None:
    """
    variants: list of {"chrom": "chr17", "pos": 43094692, "ref": "G", "alt": "A", "rsid": "rs..."(optional)}
    chrom is expected in "chrN" form to match how these DBs store it (confirmed via
    the snp_index/rsid_index schemas — both store chrom with the "chr" prefix).
    """
    con.execute("""
        CREATE OR REPLACE TABLE input_variants (
            chrom TEXT, pos INTEGER, ref TEXT, alt TEXT, rsid TEXT
        )
    """)
    con.executemany(
        "INSERT INTO input_variants VALUES (?, ?, ?, ?, ?)",
        [(v['chrom'], v['pos'], v.get('ref'), v.get('alt'), v.get('rsid')) for v in variants]
    )


# Joined on (chrom, pos) rather than also requiring exact ref/alt match on
# first pass — dbSNP/dbNSFP allele representation (left-alignment, multi-allelic
# splitting) doesn't always match a VCF's raw ref/alt string byte-for-byte.
# ref/alt agreement is checked afterwards in Python and flagged, not used as a
# join filter that could silently drop real matches.
JOIN_SQL = """
    SELECT
        iv.chrom, iv.pos, iv.ref AS input_ref, iv.alt AS input_alt, iv.rsid AS input_rsid,

        c.rsid       AS common_rsid,
        c.ref        AS common_ref,
        c.alts       AS common_alts,
        c.GnomAD_MAF, c.Genomes1000_MAF, c.TOPMED_MAF,

        n.rsid       AS dbnsfp_rsid,
        n.ref        AS dbnsfp_ref,
        n.alt        AS dbnsfp_alt,
        n.genename, n.aaref, n.aaalt, n.aapos,
        n.clinvar_clnsig, n.clinvar_id, n.clinvar_review, n.clinvar_trait,
        n.CADD_phred, n.REVEL_score, n.AlphaMissense_score, n.AlphaMissense_pred,
        n.gnomAD_genomes_AF, n.gnomAD_genomes_EUR_AF, n.gnomAD_genomes_AFR_AF, n.gnomAD_genomes_EAS_AF

    FROM input_variants iv
    LEFT JOIN common_db.snp_index c
        ON c.chrom = iv.chrom AND c.chromStart = iv.pos - 1   -- dbSNP chromStart is 0-based (BED-style)
    LEFT JOIN dbnsfp_db.rsid_index n
        ON n.chromosome = iv.chrom AND n.position = iv.pos
"""


def _best_maf(row) -> float | None:
    """Prefer gnomAD, then 1000G, then TOPMED, from the common track (all REAL, no parsing needed)."""
    for key in ('GnomAD_MAF', 'Genomes1000_MAF', 'TOPMED_MAF'):
        val = row.get(key)
        if val is not None:
            return val
    return None


RESOLVE_RSID_SQL = """
    SELECT c.rsid, c.chrom, c.chromStart, c.ref, c.alts
    FROM common_db.snp_index c
    WHERE c.rsid IN ({placeholders})
"""

RESOLVE_RSID_DBNSFP_SQL = """
    SELECT n.rsid, n.chromosome AS chrom, n.position, n.ref, n.alt
    FROM dbnsfp_db.rsid_index n
    WHERE n.rsid IN ({placeholders})
"""


def resolve_rsids_to_variants(con: duckdb.DuckDBPyConnection, rsids: list[str]) -> tuple[list[dict], list[str]]:
    """
    Resolves a bare rsID list to (chrom, pos, ref, alt) variants by looking
    them up in the position-bearing tables — this is what makes an "upload
    an rsID CSV" input mode possible without duplicating the position-based
    join logic: resolved rsIDs feed straight into the same annotate_and_score
    pipeline everything else uses.

    A multi-allelic dbSNP entry (alts = "A,T") expands into one row per alt,
    matching how a VCF represents the same site. Checks the common track
    first (has proper 0-based chromStart), then dbNSFP for anything the
    common track doesn't cover (dbNSFP is not MAF-filtered).

    Returns (resolved_variants, unresolved_rsids) — unresolved ones are
    reported back rather than silently dropped, since a researcher's rsID
    list may reference variants this deployment's local DBs simply don't have.
    """
    rsids = list(dict.fromkeys(rsids))  # de-dupe, preserve order
    if not rsids:
        return [], []

    placeholders = ','.join(['?'] * len(rsids))
    resolved: dict[tuple[str, str], dict] = {}  # keyed by (rsid, alt) — a multi-allelic
    # site must produce one variant PER allele, not collapse to one.

    for rsid, chrom, chrom_start, ref, alts in con.execute(
        RESOLVE_RSID_SQL.format(placeholders=placeholders), rsids
    ).fetchall():
        for alt in (alts or '').split(','):
            alt = alt.strip()
            if not alt:
                continue
            resolved.setdefault((rsid, alt), {
                'chrom': chrom, 'pos': chrom_start + 1, 'ref': ref, 'alt': alt, 'rsid': rsid
            })

    rsids_found = {rsid for rsid, _ in resolved}
    still_missing = [r for r in rsids if r not in rsids_found]
    if still_missing:
        placeholders2 = ','.join(['?'] * len(still_missing))
        for rsid, chrom, pos, ref, alt in con.execute(
            RESOLVE_RSID_DBNSFP_SQL.format(placeholders=placeholders2), still_missing
        ).fetchall():
            resolved.setdefault((rsid, alt), {'chrom': chrom, 'pos': pos, 'ref': ref, 'alt': alt, 'rsid': rsid})

    rsids_found = {rsid for rsid, _ in resolved}
    unresolved = [r for r in rsids if r not in rsids_found]
    return list(resolved.values()), unresolved


DEEP_LOOKUP_SQL = """
    SELECT * FROM common_db.snp_index
    WHERE chrom = ? AND chromStart = ? - 1
"""
DEEP_LOOKUP_DBNSFP_SQL = """
    SELECT * FROM dbnsfp_db.rsid_index
    WHERE chromosome = ? AND position = ?
"""


def deep_lookup_variant(con: duckdb.DuckDBPyConnection, chrom: str, pos: int, alt: str | None = None) -> dict:
    """
    Full-depth lookup for the variant detail drawer: every population
    frequency column from the common track, and the RAW (un-reduced,
    still semicolon-delimited per-transcript) dbNSFP row, so the drawer can
    offer a "show all transcripts" view alongside the single reduced value
    used for scoring. Used by the batch-mode drawer's on-demand fetch —
    deliberately not precomputed for all 200k variants up front.
    """
    common_cols = [d[0] for d in con.execute(DEEP_LOOKUP_SQL, [chrom, pos]).description]
    common_rows = con.execute(DEEP_LOOKUP_SQL, [chrom, pos]).fetchall()
    common_matches = [dict(zip(common_cols, r)) for r in common_rows]

    dbnsfp_cols = [d[0] for d in con.execute(DEEP_LOOKUP_DBNSFP_SQL, [chrom, pos]).description]
    dbnsfp_rows = con.execute(DEEP_LOOKUP_DBNSFP_SQL, [chrom, pos]).fetchall()
    dbnsfp_matches = [dict(zip(dbnsfp_cols, r)) for r in dbnsfp_rows]

    if alt:
        alt_upper = alt.upper()
        common_filtered = [r for r in common_matches if alt_upper in (r.get('alts') or '').upper().split(',')]
        dbnsfp_filtered = [r for r in dbnsfp_matches if (r.get('alt') or '').upper() == alt_upper]
        # Fall back to the unfiltered set if allele-specific filtering finds
        # nothing — better to show a possible mismatch (flagged) than nothing.
        common_matches = common_filtered or common_matches
        dbnsfp_matches = dbnsfp_filtered or dbnsfp_matches

    return {
        'chrom': chrom, 'pos': pos, 'alt': alt,
        'common': common_matches[0] if common_matches else None,
        'dbnsfp': dbnsfp_matches[0] if dbnsfp_matches else None,
        'dbnsfp_all_transcripts': dbnsfp_matches,  # multiple rows = multiple overlapping transcripts
    }


def annotate_and_score(con: duckdb.DuckDBPyConnection) -> list[dict]:
    cols = [d[0] for d in con.execute(JOIN_SQL).description]
    rows = con.execute(JOIN_SQL).fetchall()

    results = []
    for r in rows:
        row = dict(zip(cols, r))

        allele_mismatch = False
        if row.get('dbnsfp_ref') and row.get('input_ref'):
            allele_mismatch = (
                row['dbnsfp_ref'].upper() != row['input_ref'].upper() or
                (row.get('dbnsfp_alt') or '').upper() != (row.get('input_alt') or '').upper()
            )

        score = compute_priority_score(row, common_maf=_best_maf(row))

        results.append({
            'chrom': row['chrom'],
            'pos':   row['pos'],
            'ref':   row['input_ref'],
            'alt':   row['input_alt'],
            'rsid':  row['input_rsid'] or row['common_rsid'] or row['dbnsfp_rsid'],
            'gene':  score.gene_symbol,
            'clinvar_sig':      row.get('clinvar_clnsig'),
            'clinvar_review':   row.get('clinvar_review'),
            'clinvar_stars':    score.clinvar.stars,
            'clinvar_conflicting': score.clinvar.conflicting,
            'clinvar_other_terms': score.clinvar.other_terms,
            'cadd':  score.cadd,
            'revel': score.revel,
            'alphamissense_pred': score.alphamissense_pred,
            'maf':   score.rarity.maf,
            'maf_source': score.rarity.source,
            'priority': score.priority,
            'warnings': score.warnings,
            'allele_mismatch': allele_mismatch,  # surfaced, not silently dropped
        })
    return results