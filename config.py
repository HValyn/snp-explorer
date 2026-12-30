"""
Shared configuration for the backend.

DATA_DIR holds the reference SQLite DBs. It defaults to ./data next to this file.
Override it with the DATA_DIR environment variable: DATA_DIR=sample_data for the made-up
demo data (scripts/make_sample_data.py).
"""
import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent / "data"))

DB_PATHS = {
    'common':  str(DATA_DIR / 'dbsnp_common_index.db'),
    'clinvar': str(DATA_DIR / 'dbsnp_clinvar_index.db'),
    'gencode': str(DATA_DIR / 'gencode_index.db'),
    'dbnsfp':  str(DATA_DIR / 'dbnsfp_index_expanded.db'),
    'gene_evidence': str(DATA_DIR / 'gene_evidence_lookup.db'),
}

# Local LLM (Ollama). gemma4:e4b since 2026-12-02. Override with environment variables.
OLLAMA_HOST  = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "gemma4:e4b")
# Context window sent with every request. Ollama's default (4096) silently cuts the
# start of the largest chat prompt, instructions included; 8192 costs ~0.2 GB VRAM.
OLLAMA_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "8192"))
# Reasoning before answering. gemma4 thinks by default, and its reasoning used up the
# app's output limits (empty answers), so it is off unless asked for. When on, each
# request may spend OLLAMA_THINK_BUDGET extra tokens on it. Models without thinking
# accept false but reject true.
OLLAMA_THINK = os.environ.get("OLLAMA_THINK", "false").strip().lower() in ("1", "true", "yes", "on")
OLLAMA_THINK_BUDGET = int(os.environ.get("OLLAMA_THINK_BUDGET", "2048"))

# Accounts and login sessions (auth.py, manage_users.py). In Docker, put this on a volume.
USERS_DB_PATH = os.environ.get("USERS_DB", str(Path(__file__).resolve().parent / "users.db"))
# Set to true when the site is served over HTTPS: browsers then never send the login cookie
# over plain HTTP. With plain HTTP it must stay false or nobody can log in.
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").strip().lower() in ("1", "true", "yes", "on")
