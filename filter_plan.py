"""
The smart filter's prompt and the clean-up of what the model returns.

Small local models get the shape of the filter JSON wrong in predictable ways:
filter keys outside "filters", invented classes ("Likely pathogenic or
pathogenic"), lower-case names, family names instead of gene symbols
("BRCA"), percentages instead of fractions, and an unrequested
missing_databases=["ClinVar"] next to a ClinVar class (which empties the
result). normalize_filter_plan() repairs these; resolve_gene_names() expands a
family name against the genes actually present in the loaded variants.

Kept free of app.py's imports so scripts/llm_eval can use it too.
"""
import re

CLINICAL_CLASSES = ['Pathogenic', 'Likely pathogenic', 'Uncertain significance', 'Likely benign', 'Benign']
DATABASES = ['dbSNP', 'ClinVar', 'dbNSFP']
FILTER_KEYS = ['clinical_significance', 'missing_databases', 'present_databases',
               'maf_threshold', 'maf_min', 'min_cadd', 'genes']
DEFAULT_EXPORT_FIELDS = ['rsid', 'chrom', 'position', 'clinical_significance', 'genes', 'maf']
CHAT_FOCUS = {'all', 'pathogenic', 'missing', 'custom'}


def empty_filters() -> dict:
    return {'clinical_significance': [], 'missing_databases': [], 'present_databases': [],
            'maf_threshold': None, 'maf_min': None, 'min_cadd': None, 'genes': []}


def build_filter_prompt(natural_query: str, sample_info: str = '') -> str:
    return (
        f"Translate this request for filtering genetic variants into JSON.\n"
        f"Request: \"{natural_query}\"\n"
        f"{sample_info}\n"
        f"Filter keys. Set only what the request asks for; leave every other key empty ([] or null):\n"
        f"- clinical_significance: ClinVar classes to keep, each one of: {', '.join(CLINICAL_CLASSES)}. "
        f"\"pathogenic\" alone means [\"Pathogenic\"]; \"pathogenic or likely pathogenic\" means both.\n"
        f"- missing_databases: keep variants absent from these ({'/'.join(DATABASES)}). "
        f"Only for requests about variants missing from / not found in a database.\n"
        f"- present_databases: keep variants found in all of these.\n"
        f"- maf_threshold: keep variants whose minor allele frequency is BELOW this fraction.\n"
        f"- maf_min: keep variants whose minor allele frequency is AT OR ABOVE this fraction "
        f"(\"common\", \"MAF above 5%\" -> 0.05). Write percentages as fractions.\n"
        f"- min_cadd: keep variants with a CADD phred score at or above this (\"high CADD\" or \"damaging\" -> 20).\n"
        f"- genes: exact HGNC gene symbols. For a gene family list its members "
        f"(\"MSH genes\" -> [\"MSH2\",\"MSH6\"]), never the family prefix alone.\n"
        f"chat_focus: all|pathogenic|missing|custom\n"
        f"Output JSON ONLY:\n"
        f'{{"filters":{{"clinical_significance":[],"missing_databases":[],"present_databases":[],'
        f'"maf_threshold":null,"maf_min":null,"min_cadd":null,"genes":[]}},'
        f'"export_fields":["rsid","chrom","position","clinical_significance","genes","maf"],'
        f'"filter_description":"plain English sentence",'
        f'"chat_focus":"all"}}'
    )


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [v for v in value if isinstance(v, str)]
    return []


_CLASS_BY_KEY = {c.lower(): c for c in CLINICAL_CLASSES}
_DB_BY_KEY = {d.lower(): d for d in DATABASES}


def _clinical_classes(value) -> list:
    out = []
    for item in _as_list(value):
        # "Likely pathogenic or pathogenic", "Pathogenic/Likely_pathogenic", "benign, likely benign"
        for part in re.split(r'\s+or\s+|\s+and\s+|[/,;|]', item.replace('_', ' '), flags=re.I):
            cls = _CLASS_BY_KEY.get(' '.join(part.split()).lower())
            if cls and cls not in out:
                out.append(cls)
    return out


def _databases(value) -> list:
    out = []
    for item in _as_list(value):
        db = _DB_BY_KEY.get(item.strip().lower())
        if db and db not in out:
            out.append(db)
    return out


def _fraction(value):
    """MAF as a fraction in (0, 1]; percentages (1 < x <= 100) are divided by 100."""
    try:
        x = float(str(value).strip().rstrip('%'))
    except (TypeError, ValueError):
        return None
    if 1 < x <= 100:
        x /= 100
    return x if 0 < x <= 1 else None


def _cadd(value):
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if 0 < x <= 100 else None


def _genes(value) -> list:
    items = value.split(',') if isinstance(value, str) else _as_list(value)
    out = []
    for g in items:
        g = g.strip().upper()
        if g and g not in out:
            out.append(g)
    return out


def normalize_filters(raw: dict) -> dict:
    """Any dict the model wrote -> a filter dict with exactly FILTER_KEYS, valid values only."""
    raw = raw if isinstance(raw, dict) else {}
    f = {
        'clinical_significance': _clinical_classes(raw.get('clinical_significance')),
        'missing_databases':     _databases(raw.get('missing_databases')),
        'present_databases':     _databases(raw.get('present_databases')),
        'maf_threshold':         _fraction(raw.get('maf_threshold')),
        'maf_min':               _fraction(raw.get('maf_min')),
        'min_cadd':              _cadd(raw.get('min_cadd')),
        'genes':                 _genes(raw.get('genes')),
    }
    # A ClinVar class can only match variants that are in ClinVar, so asking for
    # both empties the result; models add the ClinVar one unprompted.
    if f['clinical_significance'] and 'ClinVar' in f['missing_databases']:
        f['missing_databases'].remove('ClinVar')
    return f


def normalize_filter_plan(result, natural_query: str) -> dict:
    """The model's whole reply -> the plan get_filter_plan returns."""
    result = result if isinstance(result, dict) else {}
    filters = result.get('filters') if isinstance(result.get('filters'), dict) else {}
    # Filter keys the model put next to "filters" instead of inside it.
    merged = {k: result[k] for k in FILTER_KEYS if k in result}
    merged.update({k: v for k, v in filters.items() if v not in (None, [], '')})
    fields = result.get('export_fields')
    focus = result.get('chat_focus')
    desc = result.get('filter_description')
    return {
        'filters': normalize_filters(merged),
        'export_fields': [x for x in fields if isinstance(x, str)] if isinstance(fields, list) and fields
                         else list(DEFAULT_EXPORT_FIELDS),
        'filter_description': desc.strip() if isinstance(desc, str) and desc.strip() else natural_query,
        'chat_focus': focus if focus in CHAT_FOCUS else 'custom',
    }


def resolve_gene_names(genes: list, present_symbols: set) -> list:
    """
    Keeps symbols that occur in the data. A name that matches no symbol (a family
    name like "BRCA") becomes the present symbols that start with it; with no such
    symbol it is kept as written, so the filter shows what was asked for.
    """
    present = {s.upper() for s in present_symbols if s}
    out = []
    for g in genes:
        expanded = [g] if g in present else (sorted(s for s in present if s.startswith(g)) if len(g) >= 3 else [])
        for s in expanded or [g]:
            if s not in out:
                out.append(s)
    return out

