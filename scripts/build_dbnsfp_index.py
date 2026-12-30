"""
Build dbnsfp_index_expanded.db from a dbNSFP academic ("a") download.

  python scripts/build_dbnsfp_index.py DBNSFP_DIR data/dbnsfp_index_expanded.db

DBNSFP_DIR holds the per-chromosome dbNSFP*_variant.chr*.gz files. dbNSFP is licensed
CC BY-NC-ND 4.0: do not redistribute the database this creates.
"""
import gzip
import sqlite3
import sys
from pathlib import Path

CHROMOSOMES = [f'chr{c}' for c in (*range(1, 23), 'X', 'Y', 'M')]

# Columns to include in expanded index
CORE_INDEX_COLUMNS = [
    'genename', 'aaref', 'aaalt', 'aapos',
    'clinvar_clnsig', 'clinvar_id', 'clinvar_review', 'clinvar_trait',
    'SIFT_score', 'SIFT_pred', 
    'Polyphen2_HDIV_score', 'Polyphen2_HDIV_pred',
    'CADD_phred', 'REVEL_score', 
    'AlphaMissense_score', 'AlphaMissense_pred',
    'gnomAD_genomes_AF', 'gnomAD_genomes_EUR_AF', 
    'gnomAD_genomes_AFR_AF', 'gnomAD_genomes_EAS_AF'
]

# =============================================================================
# EXPANDED INDEX BUILDING
# =============================================================================

def build_expanded_index(dbnsfp_dir, index_db, force_rebuild=False):
    """Build expanded SQLite index with core annotations"""
    index_path = Path(index_db)
    
    if index_path.exists() and not force_rebuild:
        print(f"✅ Expanded index already exists: {index_db}")
        return
    
    print("🔨 Building EXPANDED rsID index with core annotations...")
    print(f"   This includes: {', '.join(CORE_INDEX_COLUMNS[:5])}...")
    
    conn = sqlite3.connect(index_db)
    cursor = conn.cursor()
    
    # Create table with expanded columns
    columns_sql = ", ".join([f"{col} TEXT" for col in CORE_INDEX_COLUMNS])
    
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS rsid_index (
            rsid TEXT,
            chromosome TEXT,
            position INTEGER,
            ref TEXT,
            alt TEXT,
            {columns_sql},
            PRIMARY KEY (rsid, chromosome, position, alt)
        )
    """)
    
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rsid ON rsid_index(rsid)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_chr_pos ON rsid_index(chromosome, position)")
    
    total_variants = 0
    
    for chrom in CHROMOSOMES:
        file_path = next(iter(sorted(Path(dbnsfp_dir).glob(f"dbNSFP*_variant.{chrom}.gz"))), Path(dbnsfp_dir) / f"dbNSFP_variant.{chrom}.gz")
        
        if not file_path.exists():
            print(f"Skipping {chrom}: file not found")
            continue
        
        print(f"Indexing {chrom}...")
        
        with gzip.open(file_path, 'rt') as f:
            header = f.readline().strip().split('\t')
            header = [col.lstrip('#') for col in header]
            
            try:
                rsid_idx = header.index('rs_dbSNP')
                chr_idx = header.index('chr')
                pos_idx = header.index('pos(1-based)')
                ref_idx = header.index('ref')
                alt_idx = header.index('alt')
                
                # Get indices for core columns
                core_indices = {}
                for col in CORE_INDEX_COLUMNS:
                    try:
                        core_indices[col] = header.index(col)
                    except ValueError:
                        core_indices[col] = None
                        
            except ValueError as e:
                print(f"Missing required columns in {chrom}: {e}")
                continue
            
            batch = []
            batch_size = 5000  # Smaller batches for expanded data
            
            for line in f:
                fields = line.strip().split('\t')
                
                if len(fields) < len(header):
                    continue
                
                rsids = fields[rsid_idx]
                if not rsids or rsids == '.':
                    continue
                
                stored_chr = fields[chr_idx] if fields[chr_idx].startswith('chr') else f"chr{fields[chr_idx]}"
                
                # Extract core annotation values
                core_values = []
                for col in CORE_INDEX_COLUMNS:
                    idx = core_indices.get(col)
                    if idx is not None and idx < len(fields):
                        val = fields[idx]
                        core_values.append(val if val != '.' else None)
                    else:
                        core_values.append(None)
                
                for rsid in rsids.split(';'):
                    rsid = rsid.strip()
                    if rsid and rsid != '.':
                        batch.append((
                            rsid,
                            stored_chr,
                            int(fields[pos_idx]),
                            fields[ref_idx],
                            fields[alt_idx],
                            *core_values
                        ))
                
                if len(batch) >= batch_size:
                    placeholders = ','.join(['?'] * (5 + len(CORE_INDEX_COLUMNS)))
                    cursor.executemany(
                        f"INSERT OR IGNORE INTO rsid_index VALUES ({placeholders})",
                        batch
                    )
                    conn.commit()
                    total_variants += len(batch)
                    print(f"  {chrom}: {total_variants:,} variants indexed...", end='\r')
                    batch = []
            
            if batch:
                placeholders = ','.join(['?'] * (5 + len(CORE_INDEX_COLUMNS)))
                cursor.executemany(
                    f"INSERT OR IGNORE INTO rsid_index VALUES ({placeholders})",
                    batch
                )
                conn.commit()
                total_variants += len(batch)
            
            print(f"  {chrom}: ✅ Complete                    ")
    
    conn.close()
    print(f"\nExpanded index complete! {total_variants:,} total variants indexed")
    print(f"Index size: {index_path.stat().st_size / (1024**2):.1f} MB")


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    build_expanded_index(sys.argv[1], sys.argv[2])
