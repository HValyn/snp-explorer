# Architecture

```
Vue 3 frontend  ──HTTP──►  Flask API (app.py)
                             ├─ single lookups ──► SQLite, one rsID at a time, cached
                             ├─ batch jobs ──────► DuckDB joins over the same SQLite files
                             ├─ gene evidence ───► precomputed lookup database
                             └─ chat and filters ► local Ollama model
```

| File | Role |
|---|---|
| `app.py` | Lookups, filters, charts, chat, CSV export |
| `batch_api.py`, `jobs.py` | Batch upload and reports; background job queue kept in SQLite |
| `bulk_annotate.py` | DuckDB joins for large lists |
| `variant_scoring.py` | The only place scores are calculated |
| `gene_evidence_api.py` | SNP-to-gene evidence, graded A–F |
| `filter_plan.py` | Turns a request in plain language into a checked filter |
| `auth.py`, `manage_users.py` | Accounts and sessions |

## Priority score

```
priority = ClinVar tier (0–40) + review confidence (0–5) + CADD (0–30) + rarity (0–20) + agreement (10)
```

- **ClinVar tier:** pathogenic 40, likely pathogenic 30, uncertain or conflicting 15, no record 10, likely benign 5, benign 0.
- **CADD:** `min(CADD / 40 × 30, 30)`.
- **Rarity:** 20 below 0.1% frequency, 10 below 1%, 5 below 5%. Unknown frequency scores 0 and raises a warning.
- **Agreement:** CADD ≥ 20 together with REVEL ≥ 0.5 or a likely pathogenic AlphaMissense call.

The score is a sorting aid for researchers. Its weights are hand-chosen and have not been clinically validated.

## Decisions worth knowing

- **"No data" is not "rare" or "benign".** The common-variant database leaves out rare variants, so absence proves
  nothing. Missing values are shown as unknown.
- **`ucscNotes` is not clinical significance.** Classifications come from ClinVar fields in dbNSFP.
- **dbNSFP values can hold one score per transcript** (`12.3;.;28.9`). The worst case is used for scoring.
- **Batch input is previewed before a job runs**, so a wrong column order is caught before it produces results.
- **Bad rows are reported and skipped**; one bad line doesn't reject a large upload.
- **The LLM never scores variants.** It explains results and proposes filters, and code validates each filter.
- **Sessions live in the database**, so logging out or disabling an account takes effect at once.

## Known limitations

- Batch joins match on position, not allele. At sites with several alternate alleles, one input can produce
  several rows, so "variants processed" can exceed the number uploaded. Mismatches are flagged.
- Batch jobs run inside the API process and do not resume after a restart.
- The API uses Flask's built-in server. Put a production server and HTTPS in front before exposing it to a network.
