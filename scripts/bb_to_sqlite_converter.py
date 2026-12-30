"""
BigBed to SQLite Converter
Converts .bb files to cross-platform SQLite databases
Solves pyBigWig Windows compatibility issues

NOTE: "1000Genomes" is stored as "Genomes1000" because SQLite
      column names cannot start with numbers.
"""

import pyBigWig
import sqlite3
from pathlib import Path
from typing import Optional, Dict, List
import sys
try:
    from tqdm import tqdm
except ImportError:  # progress bars are optional
    def tqdm(it, **_):
        return it

# =============================================================================
# CONFIGURATION
# =============================================================================

BB_FILES = {
    'dbsnp_common': 'dbSnp155Common.bb',
    'dbsnp_clinvar': 'dbSnp155ClinVar.bb',
    'gencode': 'gencodeV47.bb'
}

OUTPUT_DBS = {
    'dbsnp_common': 'dbsnp_common_index.db',
    'dbsnp_clinvar': 'dbsnp_clinvar_index.db',
    'gencode': 'gencode_index.db'
}

# 31 Frequency Sources (from your original code)
# NOTE: Column names can't start with numbers in SQLite
FREQUENCY_SOURCES = [
    "Genomes1000", "dbGaP_PopFreq", "TOPMED", "KOREAN", "SGDP_PRJ",
    "Qatari", "NorthernSweden", "Siberian", "TWINSUK", "TOMMO",
    "ALSPAC", "GENOME_DK", "GnomAD", "GoNL", "Estonian",
    "Vietnamese", "Korea1K", "HapMap", "PRJEB36033", "HGDP_Stanford",
    "Daghestan", "PAGE_STUDY", "Chileans", "MGP", "PRJEB37584",
    "GoESP", "ExAC", "GnomAD_exomes", "FINRISK", "PharmGKB",
    "PRJEB37766"
]

# Mapping from original names to database-safe names
FREQUENCY_SOURCE_MAPPING = {
    0: "Genomes1000",  # Was "1000Genomes"
    1: "dbGaP_PopFreq",
    2: "TOPMED",
    3: "KOREAN",
    4: "SGDP_PRJ",
    5: "Qatari",
    6: "NorthernSweden",
    7: "Siberian",
    8: "TWINSUK",
    9: "TOMMO",
    10: "ALSPAC",
    11: "GENOME_DK",
    12: "GnomAD",
    13: "GoNL",
    14: "Estonian",
    15: "Vietnamese",
    16: "Korea1K",
    17: "HapMap",
    18: "PRJEB36033",
    19: "HGDP_Stanford",
    20: "Daghestan",
    21: "PAGE_STUDY",
    22: "Chileans",
    23: "MGP",
    24: "PRJEB37584",
    25: "GoESP",
    26: "ExAC",
    27: "GnomAD_exomes",
    28: "FINRISK",
    29: "PharmGKB",
    30: "PRJEB37766"
}

# =============================================================================
# SCHEMA DEFINITIONS
# =============================================================================

def create_snp_schema(conn: sqlite3.Connection):
    """Create schema for dbSNP databases"""
    cursor = conn.cursor()
    
    # Build dynamic columns for 31 frequency sources
    freq_columns = []
    for source in FREQUENCY_SOURCES:
        freq_columns.append(f"{source}_MAF REAL")
        freq_columns.append(f"{source}_Major TEXT")
        freq_columns.append(f"{source}_Minor TEXT")
    
    freq_cols_sql = ",\n    ".join(freq_columns)
    
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS snp_index (
            rsid TEXT,
            chrom TEXT,
            chromStart INTEGER,
            chromEnd INTEGER,
            ref TEXT,
            altCount TEXT,
            alts TEXT,
            class TEXT,
            maxFuncImpact TEXT,
            ucscNotes TEXT,
            shiftBases TEXT,
            freqSourceCount TEXT,
            {freq_cols_sql},
            PRIMARY KEY (rsid, chrom, chromStart, alts)
        )
    """)
    
    # Create indexes for fast lookups
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rsid ON snp_index(rsid)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_chrom_pos ON snp_index(chrom, chromStart, chromEnd)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_class ON snp_index(class)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ucscNotes ON snp_index(ucscNotes)")
    
    conn.commit()
    print("✅ SNP schema created")


def create_gencode_schema(conn: sqlite3.Connection):
    """Create schema for GENCODE database (one row per transcript).

    Coordinates are 0-based half-open, like the dbSNP tracks' chromStart/chromEnd.
    """
    cursor = conn.cursor()
    cursor.execute("DROP TABLE IF EXISTS gene_index")
    cursor.execute("""
        CREATE TABLE gene_index (
            transcript_id   TEXT NOT NULL,   -- Ensembl transcript ID (ENST...)
            gene_name       TEXT,            -- gene symbol (e.g. APOE)
            gene_type       TEXT,            -- e.g. protein_coding, lncRNA
            transcript_type TEXT,            -- e.g. protein_coding, retained_intron
            chrom           TEXT NOT NULL,
            strand          TEXT,
            txStart         INTEGER NOT NULL,
            txEnd           INTEGER NOT NULL,
            cdsStart        INTEGER,         -- thickStart (== thickEnd when non-coding)
            cdsEnd          INTEGER,
            exonCount       INTEGER,
            exonSizes       TEXT,            -- comma-separated block sizes
            exonStarts      TEXT,            -- comma-separated, relative to txStart
            tier            TEXT,            -- e.g. canonical,basic,all
            PRIMARY KEY (transcript_id, chrom, txStart)
        )
    """)
    conn.commit()
    print("✅ GENCODE schema created")


# =============================================================================
# PARSING FUNCTIONS
# =============================================================================

def parse_snp_entry(entry_tuple, freq_sources: List[str]) -> Optional[Dict]:
    """
    Parse dbSNP BigBed entry into structured dictionary
    
    Args:
        entry_tuple: (chromStart, chromEnd, packed_string)
        freq_sources: List of frequency source names
    
    Returns:
        Dictionary with parsed SNP data
    """
    if not isinstance(entry_tuple, tuple) or len(entry_tuple) != 3:
        return None
    
    chromStart, chromEnd, packed_string = entry_tuple
    
    if not isinstance(packed_string, str):
        return None
    
    fields = packed_string.split('\t')
    
    if len(fields) < 14:
        print(f"⚠️ Warning: Expected 14+ fields, got {len(fields)}")
        return None
    
    # Base fields
    parsed = {
        'rsid': fields[0] if len(fields) > 0 else None,
        'chromStart': chromStart,
        'chromEnd': chromEnd,
        'ref': fields[1] if len(fields) > 1 else None,
        'altCount': fields[2] if len(fields) > 2 else None,
        'alts': fields[3] if len(fields) > 3 else None,
        'shiftBases': fields[4] if len(fields) > 4 else None,
        'freqSourceCount': fields[5] if len(fields) > 5 else None,
        'maxFuncImpact': fields[9] if len(fields) > 9 else None,
        'class': fields[10] if len(fields) > 10 else None,
        'ucscNotes': fields[11] if len(fields) > 11 else None,
    }
    
    # Parse frequency data (fields 6, 7, 8)
    num_sources = len(freq_sources)
    
    maf_str = fields[6] if len(fields) > 6 else ""
    major_str = fields[7] if len(fields) > 7 else ""
    minor_str = fields[8] if len(fields) > 8 else ""
    
    mafs = maf_str.strip(',').split(',')
    majors = major_str.strip(',').split(',')
    minors = minor_str.strip(',').split(',')
    
    # Pad to expected length
    mafs.extend([None] * (num_sources - len(mafs)))
    majors.extend([None] * (num_sources - len(majors)))
    minors.extend([None] * (num_sources - len(minors)))
    
    # Add frequency data
    for i, source in enumerate(freq_sources):
        try:
            maf_val = mafs[i]
            if maf_val and maf_val not in ['-inf', 'nan', '.']:
                parsed[f"{source}_MAF"] = float(maf_val)
            else:
                parsed[f"{source}_MAF"] = None
        except (ValueError, IndexError, TypeError):
            parsed[f"{source}_MAF"] = None
        
        try:
            parsed[f"{source}_Major"] = majors[i] if majors[i] and majors[i] != '.' else None
        except IndexError:
            parsed[f"{source}_Major"] = None
        
        try:
            parsed[f"{source}_Minor"] = minors[i] if minors[i] and minors[i] != '.' else None
        except IndexError:
            parsed[f"{source}_Minor"] = None
    
    return parsed


# Fields after (chromStart, chromEnd) in UCSC's gencodeV47.bb (autoSql table
# gencodeBGP, a bigGenePred). Check pyBigWig.open(bb).SQL() when the release
# changes: an earlier parser assumed a genePred layout and stored the score
# field as chrom ('0'), so every overlap query silently matched nothing.
GENCODE_FIELDS = [
    'name', 'score', 'strand', 'thickStart', 'thickEnd', 'reserved',
    'blockCount', 'blockSizes', 'chromStarts', 'name2', 'cdsStartStat',
    'cdsEndStat', 'exonFrames', 'type', 'geneName', 'geneName2', 'geneType',
    'transcriptClass', 'source', 'transcriptType', 'tag', 'level', 'tier', 'rank',
]


def _none(x: str) -> Optional[str]:
    return None if x in ('', 'none') else x


def parse_gencode_entry(chrom: str, entry_tuple) -> Dict:
    """Parse one GENCODE bigGenePred entry: (chromStart, chromEnd, rest)."""
    start, end, rest_string = entry_tuple
    fields = rest_string.split('\t')
    if len(fields) != len(GENCODE_FIELDS):
        raise ValueError(
            f"GENCODE entry has {len(fields)} fields, expected {len(GENCODE_FIELDS)}; "
            "check the file's autoSql schema")
    f = dict(zip(GENCODE_FIELDS, fields))
    return {
        'transcript_id': f['name'],
        'gene_name': _none(f['geneName']),
        'gene_type': _none(f['geneType']),
        'transcript_type': _none(f['transcriptType']),
        'chrom': chrom,
        'strand': f['strand'],
        'txStart': start,
        'txEnd': end,
        'cdsStart': int(f['thickStart']),
        'cdsEnd': int(f['thickEnd']),
        'exonCount': int(f['blockCount']),
        'exonSizes': f['blockSizes'],
        'exonStarts': f['chromStarts'],
        'tier': _none(f['tier']),
    }


# =============================================================================
# CONVERSION FUNCTIONS
# =============================================================================

def convert_snp_bigbed(bb_path: str, db_path: str, db_type: str):
    """
    Convert dbSNP BigBed file to SQLite
    
    Args:
        bb_path: Path to .bb file
        db_path: Output SQLite path
        db_type: 'dbsnp_common' or 'dbsnp_clinvar'
    """
    print(f"\n{'='*80}")
    print(f"Converting {db_type}: {bb_path}")
    print(f"Output: {db_path}")
    print(f"{'='*80}\n")
    
    if not Path(bb_path).exists():
        print(f"❌ Error: File not found: {bb_path}")
        return False
    
    # Open BigBed file
    try:
        bw = pyBigWig.open(bb_path)
    except Exception as e:
        print(f"❌ Error opening BigBed file: {e}")
        return False
    
    # Create SQLite database
    conn = sqlite3.connect(db_path)
    create_snp_schema(conn)
    cursor = conn.cursor()
    
    total_entries = 0
    batch = []
    batch_size = 5000
    
    # Get all chromosomes
    chroms = bw.chroms()
    print(f"📊 Found {len(chroms)} chromosomes")
    
    # Process each chromosome
    for chrom in tqdm(chroms, desc="Chromosomes"):
        chrom_len = chroms[chrom]
        
        try:
            entries = bw.entries(chrom, 0, chrom_len)
            
            if not entries:
                continue
            
            for entry in entries:
                parsed = parse_snp_entry(entry, FREQUENCY_SOURCES)
                
                if not parsed or not parsed.get('rsid'):
                    continue
                
                # Build insert tuple
                base_values = [
                    parsed['rsid'],
                    chrom,
                    parsed['chromStart'],
                    parsed['chromEnd'],
                    parsed['ref'],
                    parsed['altCount'],
                    parsed['alts'],
                    parsed['class'],
                    parsed['maxFuncImpact'],
                    parsed['ucscNotes'],
                    parsed['shiftBases'],
                    parsed['freqSourceCount']
                ]
                
                # Add frequency values
                freq_values = []
                for source in FREQUENCY_SOURCES:
                    freq_values.append(parsed.get(f"{source}_MAF"))
                    freq_values.append(parsed.get(f"{source}_Major"))
                    freq_values.append(parsed.get(f"{source}_Minor"))
                
                batch.append(tuple(base_values + freq_values))
                
                # Insert batch
                if len(batch) >= batch_size:
                    placeholders = ','.join(['?'] * (12 + len(FREQUENCY_SOURCES) * 3))
                    cursor.executemany(
                        f"INSERT OR IGNORE INTO snp_index VALUES ({placeholders})",
                        batch
                    )
                    conn.commit()
                    total_entries += len(batch)
                    batch = []
        
        except RuntimeError as e:
            print(f"⚠️ Warning: Error processing {chrom}: {e}")
            continue
    
    # Insert remaining batch
    if batch:
        placeholders = ','.join(['?'] * (12 + len(FREQUENCY_SOURCES) * 3))
        cursor.executemany(
            f"INSERT OR IGNORE INTO snp_index VALUES ({placeholders})",
            batch
        )
        conn.commit()
        total_entries += len(batch)
    
    bw.close()
    conn.close()
    
    # Report statistics
    print(f"\n✅ Conversion complete!")
    print(f"   Total entries: {total_entries:,}")
    print(f"   Database size: {Path(db_path).stat().st_size / (1024**2):.1f} MB")
    
    return True


INSERT_GENCODE = "INSERT INTO gene_index VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"


def convert_gencode_bigbed(bb_path: str, db_path: str):
    """
    Convert GENCODE BigBed file to SQLite (replaces any existing gene_index table)

    Args:
        bb_path: Path to .bb file
        db_path: Output SQLite path
    """
    print(f"\n{'='*80}")
    print(f"Converting GENCODE: {bb_path}")
    print(f"Output: {db_path}")
    print(f"{'='*80}\n")

    if not Path(bb_path).exists():
        print(f"❌ Error: File not found: {bb_path}")
        return False

    try:
        bw = pyBigWig.open(bb_path)
    except Exception as e:
        print(f"❌ Error opening BigBed file: {e}")
        return False

    conn = sqlite3.connect(db_path)
    create_gencode_schema(conn)
    cursor = conn.cursor()

    total = 0
    chroms = bw.chroms()
    print(f"📊 Found {len(chroms)} chromosomes")

    for chrom in tqdm(chroms, desc="Chromosomes"):
        entries = bw.entries(chrom, 0, chroms[chrom]) or []
        rows = [tuple(parse_gencode_entry(chrom, e).values()) for e in entries]
        cursor.executemany(INSERT_GENCODE, rows)
        total += len(rows)
    conn.commit()

    print("Creating indexes...")
    cursor.execute("CREATE INDEX idx_gene_chrom_pos ON gene_index(chrom, txStart, txEnd)")
    cursor.execute("CREATE INDEX idx_gene_name ON gene_index(gene_name)")
    conn.commit()

    bw.close()
    conn.close()

    print(f"\n✅ Conversion complete!")
    print(f"   Total transcripts: {total:,}")
    print(f"   Database size: {Path(db_path).stat().st_size / (1024**2):.1f} MB")

    return True


# =============================================================================
# MAIN EXECUTION
# =============================================================================

def main():
    print("=" * 80)
    print("BigBed to SQLite Converter")
    print("Converts .bb files to cross-platform SQLite indexes")
    print("=" * 80)
    
    results = {}
    
    # Convert dbSNP Common
    if Path(BB_FILES['dbsnp_common']).exists():
        results['dbsnp_common'] = convert_snp_bigbed(
            BB_FILES['dbsnp_common'],
            OUTPUT_DBS['dbsnp_common'],
            'dbsnp_common'
        )
    else:
        print(f"⚠️ Skipping dbSNP Common: {BB_FILES['dbsnp_common']} not found")
    
    # Convert dbSNP ClinVar
    if Path(BB_FILES['dbsnp_clinvar']).exists():
        results['dbsnp_clinvar'] = convert_snp_bigbed(
            BB_FILES['dbsnp_clinvar'],
            OUTPUT_DBS['dbsnp_clinvar'],
            'dbsnp_clinvar'
        )
    else:
        print(f"⚠️ Skipping dbSNP ClinVar: {BB_FILES['dbsnp_clinvar']} not found")
    
    # Convert GENCODE
    if Path(BB_FILES['gencode']).exists():
        results['gencode'] = convert_gencode_bigbed(
            BB_FILES['gencode'],
            OUTPUT_DBS['gencode']
        )
    else:
        print(f"⚠️ Skipping GENCODE: {BB_FILES['gencode']} not found")
    
    # Summary
    print("\n" + "=" * 80)
    print("CONVERSION SUMMARY")
    print("=" * 80)
    for db_name, success in results.items():
        status = "✅ SUCCESS" if success else "❌ FAILED"
        print(f"{status}: {db_name}")
    
    successful = sum(1 for s in results.values() if s)
    print(f"\nTotal: {successful}/{len(results)} databases converted successfully")


if __name__ == '__main__':
    # Build only the GENCODE index: python bb_to_sqlite_converter.py gencode IN.bb OUT.db
    if len(sys.argv) == 4 and sys.argv[1] == 'gencode':
        sys.exit(0 if convert_gencode_bigbed(sys.argv[2], sys.argv[3]) else 1)
    main()