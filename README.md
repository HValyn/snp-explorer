# SNP Explorer

Look up, filter and rank genetic variants on your own machine. SNP Explorer joins dbSNP, ClinVar, dbNSFP
and GENCODE annotations, scores each variant with a transparent 0–100 priority, and lets you ask questions
about the results through a **local** LLM (Ollama). No variant list leaves your computer.

> **Research use only.** Not a medical device, and not for diagnosis or treatment decisions.

![Overview page with made-up demo data](docs/overview.jpg)

Just want to look up a few variants? Use [SNP Search](https://hvalyn.github.io/snp-search/) in your browser, with nothing to install.

## What it does

- **Look up rsIDs** and see frequency, clinical significance, predicted effect and gene in one table.
- **Batch reports** for large lists (VCF, CSV or pasted rsIDs): preview, background job, ranked results, CSV export.
- **Explainable scores.** Every point comes from a stated rule, and missing data is flagged, never guessed.
- **Gene evidence:** which gene public GWAS evidence points to, graded A–F by how far to trust it.
- **Local LLM chat and plain-language filters.** The model's filter output is checked and repaired in code before use.
- **Accounts:** every API route needs a login unless it is explicitly public.

## Try it with made-up data

You need Python 3.13 and Node.js 22. The demo dataset is **entirely fictional**: invented rsIDs, genes and scores.

```bash
pip install -r requirements.txt
python scripts/make_sample_data.py        # writes sample_data/
python manage_users.py add demo           # choose a password
DATA_DIR=sample_data python app.py        # API on http://127.0.0.1:5000
```

In a second terminal:

```bash
cd frontend
npm install
npm run dev                               # open http://localhost:5173
```

Sign in, choose **Load demo IDs**, then **Analyze Variants**. For a batch report, upload
`sample_data/demo.vcf` or `sample_data/demo_rsids.csv`.

Batch reports use DuckDB's SQLite extension, which is downloaded once on first use.
Chat and plain-language filters also need [Ollama](https://ollama.com): `ollama pull gemma4:e4b`.
Everything else works without it.

## Use real data

The databases are not included, and you build them yourself from the original sources:

| Database | Source | Build with |
|---|---|---|
| `dbsnp_common_index.db`, `dbsnp_clinvar_index.db` | UCSC `dbSnp155Common.bb`, `dbSnp155ClinVar.bb` | `scripts/bb_to_sqlite_converter.py` (needs `pyBigWig`) |
| `gencode_index.db` | UCSC `gencodeV47.bb` | `scripts/bb_to_sqlite_converter.py gencode IN.bb OUT.db` |
| `dbnsfp_index_expanded.db` | [dbNSFP](https://sites.google.com/dbnsfp.org/home) 5.1a | `scripts/build_dbnsfp_index.py DBNSFP_DIR OUT.db` |
| `gene_evidence_lookup.db` | Open Targets, GWAS Catalog | No build script here yet; the demo data shows the table layout |

Put them in `data/`, or point `DATA_DIR` at their folder.

**Check each source's terms.** The dbNSFP academic release is CC BY-NC-ND 4.0: non-commercial, and modified
versions may not be shared, which includes the index built here. Some scores inside it, such as CADD and
PolyPhen-2, have their own terms.

## Tests

```bash
pip install -r requirements-dev.txt && python -m pytest tests
cd frontend && npm test
```

Tests that check the real databases are skipped when those are missing.

## How it works

Flask and DuckDB on the backend, Vue 3 on the frontend. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for
the scoring rules, design decisions and known limitations.

## License

Code: [MIT](LICENSE). The licence does not cover any third-party data you download.
