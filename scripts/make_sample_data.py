"""
Create a small, entirely made-up dataset so the app can be tried without the real databases.

  python scripts/make_sample_data.py [OUT_DIR]        (default: sample_data)
  DATA_DIR=sample_data python app.py

NOTHING here is real. The rsIDs (rs9900000001 and up), genes (DEMO1, ...), positions, scores,
frequencies, conditions and GWAS results are invented, and no value was copied from dbSNP,
ClinVar, dbNSFP, GENCODE or Open Targets. Only the table layouts match what the app expects.
Never use this data for research or health decisions.

Writes the five databases plus demo_rsids.csv and demo.vcf to upload on the Batch Report page.
The output is the same on every run.
"""
import random
import sqlite3
import sys
from pathlib import Path

N_VARIANTS = 120
FIRST_ID = 9900000001
CHROMS = ['chr1', 'chr2', 'chr7', 'chr10', 'chr17', 'chr19']
GENES_PER_CHROM = 4
GENE_LENGTH = 40_000
FREQ_SOURCES = ['GnomAD', 'Genomes1000', 'TOPMED', 'ALSPAC', 'TWINSUK', 'KOREAN']
CONDITIONS = ['Demo condition A', 'Demo condition B', 'Demo condition C']
TRAITS = ['demo trait one', 'demo trait two', 'demo trait three']
# (ClinVar significance, review status, CADD range), from most to least severe
CLINICAL = [
    ('Pathogenic', 'reviewed_by_expert_panel', (26, 38)),
    ('Likely_pathogenic', 'criteria_provided,_multiple_submitters,_no_conflicts', (23, 33)),
    ('Uncertain_significance', 'criteria_provided,_single_submitter', (10, 27)),
    ('Conflicting_classifications_of_pathogenicity', 'criteria_provided,_conflicting_classifications', (12, 25)),
    ('Likely_benign', 'criteria_provided,_single_submitter', (2, 14)),
    ('Benign', 'criteria_provided,_multiple_submitters,_no_conflicts', (0, 9)),
    (None, None, (0, 24)),
]
STATUS_LEGEND = [
    ('A', 'L2G + coloc agree', 'Two sources name the same gene and the SNP is a plausible causal variant (PIP ≥ 0.1).'),
    ('B', 'Single source', 'Only one source names a gene. A lead, not an answer.'),
    ('C', 'Conflict', 'Studies or sources name different genes.'),
    ('D', 'Weak link', 'In a credible set, but with PIP < 0.1.'),
    ('E', 'Credible set, no gene', 'In a credible set, but no gene could be named.'),
    ('F', 'GWAS hit, no credible set', 'A GWAS hit that is not in any credible set.'),
]
# Gene evidence by variant number: (alt index, category, status, max PIP). Alt index 1 is the
# second ALT of a multi-allelic site. Numbers 8 and 9 have only a GWAS hit; 9 has no position.
EVIDENCE = {
    1: [(0, 'l2g_and_coloc_agree', 'A', 1.0)],
    2: [(0, 'l2g_and_coloc_agree', 'A', 0.62)],
    3: [(0, 'l2g_only', 'B', 0.41), (1, 'weak_low_pip', 'D', 0.03)],
    4: [(0, 'l2g_only', 'B', 0.95), (1, 'coloc_only_one_gene', 'B', 0.12)],
    5: [(0, 'conflict_l2g_vs_coloc', 'C', 0.35)],
    6: [(0, 'weak_low_pip', 'D', 0.02)],
    7: [(0, 'credible_set_but_no_gene', 'E', 0.2)],
}
GWAS_ONLY = (8, 9)
NO_POSITION = 9


def make_genes():
    genes = []
    for ci, chrom in enumerate(CHROMS):
        for gi in range(GENES_PER_CHROM):
            start = 10_000_000 + gi * 5_000_000
            genes.append((f'DEMO{ci * GENES_PER_CHROM + gi + 1}', chrom, start, start + GENE_LENGTH))
    return genes


def make_variants(rng, genes):
    variants = []
    for n in range(1, N_VARIANTS + 1):
        gene, chrom, start, end = genes[(n - 1) % len(genes)]
        ref = rng.choice('ACGT')
        alts = rng.sample([b for b in 'ACGT' if b != ref], 2 if n in (3, 4) else 1)
        clinical = CLINICAL[(n * 3) % len(CLINICAL)]
        severe = clinical[0] in ('Pathogenic', 'Likely_pathogenic')
        variants.append({
            'n': n, 'rsid': f'rs{FIRST_ID + n - 1}', 'gene': gene, 'chrom': chrom,
            'pos': start + 500 + n * 137, 'ref': ref, 'alts': alts, 'clinical': clinical,
            # Severe variants are rare, so like the real common-variant table it lacks them.
            'maf': rng.uniform(0.00001, 0.0008) if severe else round(rng.uniform(0.01, 0.48), 4),
            'in_common': n != NO_POSITION and (n < 11 or not severe),
            'in_dbnsfp': n != NO_POSITION and (severe or n % 5 != 0),
        })
    return variants


def create(path, statements):
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    for s in statements:
        con.execute(s)
    return con


def insert(con, table, rows):
    con.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)


def write_dbsnp(path, variants, rng, notes):
    freq_cols = ', '.join(f'{s}_MAF REAL, {s}_Major TEXT, {s}_Minor TEXT' for s in FREQ_SOURCES)
    con = create(path, [
        'CREATE TABLE snp_index (rsid TEXT, chrom TEXT, chromStart INTEGER, chromEnd INTEGER, ref TEXT, '
        'altCount TEXT, alts TEXT, class TEXT, maxFuncImpact TEXT, ucscNotes TEXT, shiftBases TEXT, '
        f'freqSourceCount TEXT, {freq_cols})',
        'CREATE INDEX idx_rsid ON snp_index(rsid)',
        'CREATE INDEX idx_chrom_pos ON snp_index(chrom, chromStart, chromEnd)'])
    rows = []
    for v in variants:
        row = [v['rsid'], v['chrom'], v['pos'] - 1, v['pos'], v['ref'], str(len(v['alts'])),
               ','.join(v['alts']) + ',', 'snv', '', notes, '0', str(len(FREQ_SOURCES))]
        for _ in FREQ_SOURCES:
            row += [round(min(0.5, v['maf'] * rng.uniform(0.8, 1.2)), 6), v['ref'], v['alts'][0]]
        rows.append(row)
    insert(con, 'snp_index', rows)
    con.commit()
    con.close()


def write_dbnsfp(path, variants, rng):
    con = create(path, [
        'CREATE TABLE rsid_index (rsid TEXT, chromosome TEXT, position INTEGER, ref TEXT, alt TEXT, '
        'genename TEXT, aaref TEXT, aaalt TEXT, aapos TEXT, clinvar_clnsig TEXT, clinvar_id TEXT, '
        'clinvar_review TEXT, clinvar_trait TEXT, SIFT_score TEXT, SIFT_pred TEXT, '
        'Polyphen2_HDIV_score TEXT, Polyphen2_HDIV_pred TEXT, CADD_phred TEXT, REVEL_score TEXT, '
        'AlphaMissense_score TEXT, AlphaMissense_pred TEXT, gnomAD_genomes_AF TEXT, '
        'gnomAD_genomes_EUR_AF TEXT, gnomAD_genomes_AFR_AF TEXT, gnomAD_genomes_EAS_AF TEXT, '
        'PRIMARY KEY (rsid, chromosome, position, alt))',
        'CREATE INDEX idx_rsid ON rsid_index(rsid)',
        'CREATE INDEX idx_chr_pos ON rsid_index(chromosome, position)'])
    rows = []
    for v in variants:
        sig, review, (lo, hi) = v['clinical']
        cadd = rng.uniform(lo, hi)
        harm = min(0.99, max(0.01, cadd / 40 + rng.uniform(-0.1, 0.1)))
        am = 'P' if harm > 0.564 else 'A' if harm > 0.34 else 'B'
        ref_aa, alt_aa = rng.sample('ACDEFGHIKLMNPQRSTVWY', 2)
        af = [f"{v['maf'] * rng.uniform(0.7, 1.3):.6f}" for _ in range(4)]
        rows.append([
            v['rsid'], v['chrom'], v['pos'], v['ref'], v['alts'][0], f"{v['gene']};{v['gene']}",
            ref_aa, alt_aa, str(rng.randint(5, 600)), sig, f"DEMO{v['n']:05d}" if sig else None, review,
            rng.choice(CONDITIONS) if sig else None,
            f'{1 - harm:.3f}', 'D' if harm > 0.6 else 'T', f'{harm:.3f}', 'D' if harm > 0.6 else 'B',
            f'{cadd:.1f}', f'{harm:.3f};{harm * 0.9:.3f}', f'{harm:.4f};{harm * 0.95:.4f}', f'{am};{am}', *af])
    insert(con, 'rsid_index', rows)
    con.commit()
    con.close()


def write_gencode(path, genes):
    con = create(path, [
        'CREATE TABLE gene_index (transcript_id TEXT NOT NULL, gene_name TEXT, gene_type TEXT, '
        'transcript_type TEXT, chrom TEXT NOT NULL, strand TEXT, txStart INTEGER NOT NULL, '
        'txEnd INTEGER NOT NULL, cdsStart INTEGER, cdsEnd INTEGER, exonCount INTEGER, exonSizes TEXT, '
        'exonStarts TEXT, tier TEXT, PRIMARY KEY (transcript_id, chrom, txStart))',
        'CREATE INDEX idx_gene_chrom_pos ON gene_index(chrom, txStart, txEnd)',
        'CREATE INDEX idx_gene_name ON gene_index(gene_name)'])
    insert(con, 'gene_index', [
        (f'DEMOT{i:05d}', name, 'protein_coding', 'protein_coding', chrom, '+', start, end,
         start, end, 1, str(end - start), '0', 'canonical,basic,all')
        for i, (name, chrom, start, end) in enumerate(genes, 1)])
    con.commit()
    con.close()


def write_gene_evidence(path, variants, genes):
    con = create(path, [
        'CREATE TABLE variant_evidence(vkey TEXT, chrom TEXT, pos INTEGER, "ref" TEXT, alt TEXT, category TEXT, '
        'l2g_gene TEXT, l2g_score REAL, coloc_genes TEXT, genes_by_trait TEXT, max_pip REAL, '
        'n_credible_sets INTEGER, ot_traits TEXT, status_code TEXT)',
        'CREATE TABLE gwas_catalog_hits(rsid TEXT, min_p REAL, n_traits INTEGER, top_traits TEXT)',
        'CREATE TABLE protein_coding_tss(symbol TEXT, ensembl_gene_id TEXT, chrom TEXT, tss INTEGER)',
        'CREATE TABLE status_legend(code TEXT PRIMARY KEY, label TEXT, meaning TEXT)',
        'CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)',
        'CREATE UNIQUE INDEX ix_ve ON variant_evidence(vkey)',
        'CREATE UNIQUE INDEX ix_gw ON gwas_catalog_hits(rsid)'])
    names = [g[0] for g in genes]
    rows = []
    for n, items in EVIDENCE.items():
        v = variants[n - 1]
        chrom, gene = v['chrom'].removeprefix('chr'), v['gene']
        other = names[(names.index(gene) + 1) % len(names)]
        for alt_i, category, status, pip in items:
            alt = v['alts'][alt_i]
            l2g = gene if category in ('l2g_and_coloc_agree', 'l2g_only', 'conflict_l2g_vs_coloc', 'weak_low_pip') else None
            coloc = {'l2g_and_coloc_agree': gene, 'coloc_only_one_gene': gene, 'conflict_l2g_vs_coloc': other}.get(category)
            by_trait = f'{gene}: {TRAITS[0]} | {other}: {TRAITS[1]}' if status == 'C' else None
            rows.append((f"{chrom}_{v['pos']}_{v['ref']}_{alt}", chrom, v['pos'], v['ref'], alt, category,
                         l2g, 0.8 if l2g else None, coloc, by_trait, pip, 1, '; '.join(TRAITS[:2]), status))
    insert(con, 'variant_evidence', rows)
    insert(con, 'gwas_catalog_hits', [(variants[n - 1]['rsid'], 1e-12, 1, TRAITS[2]) for n in (1, *GWAS_ONLY)])
    insert(con, 'protein_coding_tss', [(name, f'DEMOG{i:05d}', chrom.removeprefix('chr'), start)
                                       for i, (name, chrom, start, _) in enumerate(genes, 1)])
    insert(con, 'status_legend', STATUS_LEGEND)
    insert(con, 'meta', [('built_on', 'n/a (made-up demo data)'), ('built_by', 'scripts/make_sample_data.py'),
                         ('sources', 'NONE: every value is invented for demonstration')])
    con.commit()
    con.close()


def build(out_dir) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(42)
    genes = make_genes()
    variants = make_variants(rng, genes)
    common = [v for v in variants if v['in_common']]
    write_dbsnp(out / 'dbsnp_common_index.db', common, rng, 'commonAll,')
    write_dbsnp(out / 'dbsnp_clinvar_index.db',
                [v for v in variants if v['clinical'][0] and v['n'] != NO_POSITION], rng, 'clinvar,')
    write_dbnsfp(out / 'dbnsfp_index_expanded.db', [v for v in variants if v['in_dbnsfp']], rng)
    write_gencode(out / 'gencode_index.db', genes)
    write_gene_evidence(out / 'gene_evidence_lookup.db', variants, genes)

    placed = [v for v in variants if v['n'] != NO_POSITION]
    (out / 'demo_rsids.csv').write_text('rsid\n' + ''.join(f"{v['rsid']}\n" for v in variants))
    (out / 'demo.vcf').write_text(
        '##fileformat=VCFv4.2\n##source=made-up demo data, not real variants\n'
        '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n' + ''.join(
            f"{v['chrom']}\t{v['pos']}\t{v['rsid']}\t{v['ref']}\t{v['alts'][0]}\t.\tPASS\t.\n" for v in placed))
    return out


if __name__ == '__main__':
    target = build(sys.argv[1] if len(sys.argv) > 1 else 'sample_data')
    print(f'Made-up demo data written to {target}/ ({N_VARIANTS} variants)')
