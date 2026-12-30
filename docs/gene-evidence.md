# How to read the gene evidence page

**What this shows.** For each SNP, the gene that public GWAS evidence points to, and how much to trust it.
Sources: Open Targets Platform 26.09 (fine-mapped GWAS credible sets, locus-to-gene scores,
eQTL/sQTL/pQTL colocalisation) and the GWAS Catalog (2026-11-19). Coordinates GRCh38.

**Status A–F**: see the legend. Only A is a reasonably confident gene assignment, and even A is not proof.

## Things to keep in mind

- Most array SNPs have no GWAS gene evidence. Arrays are built to tag variation, not to sit on causal variants.
- Being in a credible set means little on its own, because many common SNPs are in one. We therefore require a posterior probability (PIP) ≥ 0.1 before naming a gene (A–C).
- L2G's gene is the nearest gene about three-quarters of the time, and in a 2026 drug-outcome benchmark neither L2G nor eQTL colocalisation beat the nearest gene. Treat B as a lead.
- "Conflict" often means different traits act through different genes at the same locus. That is not an error. See the gene → traits column.
- Absence of evidence is not evidence of no effect.

## Columns

- **L2G gene**: the Open Targets locus-to-gene prediction, shown only when its score is ≥ 0.5.
- **Coloc genes**: genes whose eQTL, sQTL or pQTL colocalises with the GWAS signal.
- **Nearest gene**: the closest protein-coding transcription start site (within 2 Mb). A useful baseline to compare L2G against.
- **Max PIP**: the highest posterior probability, across credible sets, that this SNP is the causal variant.
- **Multi-allelic** rows: the rsID has evidence for more than one allele, and the status can differ by allele. Check which allele your array assays.

## Privacy

Uploaded files are read in memory for their rsIDs only. Genotypes and sample IDs are never stored.
