"""
Central configuration for PaperPilot.

Every path, model name, API setting and shared tuning value lives here, so
it is defined exactly once. Modules import what they need:

    from src.config import CHUNKS_DIR, EMBED_MODEL

Values that are only used inside a single module (for example how much text
the critic shows per chunk) stay in that module.

Phase 0 rule: every value below is copied unchanged from v1. Changing a value
is a behaviour change and belongs to the plan item that owns it.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

# --- Project root and environment -------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# --- Data paths --------------------------------------------------------------
DATA_DIR = BASE_DIR / "data"
RAW_DIR = DATA_DIR / "raw"
PDF_DIR = RAW_DIR / "pdfs"
METADATA_FILE = RAW_DIR / "papers_metadata.json"
ENRICHED_FILE = RAW_DIR / "papers_enriched.json"
REFERENCES_FILE = RAW_DIR / "paper_references.json"
# One-time copies taken before a v2 step changes a raw file. Never overwritten.
RAW_BACKUP_DIR = RAW_DIR / "backups"
PROCESSED_DIR = DATA_DIR / "processed"
GROBID_DIR = PROCESSED_DIR / "grobid"
CHUNKS_DIR = DATA_DIR / "chunks"  # the v1 chunk files (frozen, plan 0.6). v2 runs never write here
# v2 corpus (plan 1.5): every run builds in STAGING_DIR/<run_id>/; a validated full run is
# published to CORPUS_DIR/<generation>/ and CORPUS_DIR/CURRENT names the current generation.
STAGING_DIR = DATA_DIR / "staging"
CORPUS_DIR = DATA_DIR / "corpus"
CORPUS_EXCLUSIONS_FILE = DATA_DIR / "corpus_exclusions.json"  # committed and reviewed like code
EMBEDDINGS_DIR = DATA_DIR / "embeddings"
INDEX_DIR = DATA_DIR / "index"
DB_PATH = DATA_DIR / "paperpilot.db"
MANIFEST_FILE = DATA_DIR / "manifest.json"

EVAL_DIR = BASE_DIR / "eval"
GOLD_QUESTIONS_FILE = EVAL_DIR / "gold_questions.json"
GOLD_QUESTIONS_EXPANDED_FILE = EVAL_DIR / "gold_questions_expanded.json"

# --- Ingestion ---------------------------------------------------------------
ARXIV_CATEGORIES = ["cs.LG", "cs.CL"]
ARXIV_DELAY_SECONDS = 5
GROBID_URL = "http://localhost:8070"

# Sampling bands for diverse_fetcher. A non-seed paper's year_band is the band whose
# years contain its publication year (plan 1.2; src/ingestion/year_bands.py).
YEAR_BANDS = [
    {"start": "2019", "end": "2020", "target": 120, "label": "2019-2020-foundational"},
    {"start": "2021", "end": "2022", "target": 180, "label": "2021-2022-improvements"},
    {"start": "2023", "end": "2024", "target": 380, "label": "2023-2024-llm-rag"},
    {"start": "2025", "end": "2026", "target": 250, "label": "2025-2026-latest"},
]
# The curated seed papers (fetch_seed_papers.py) carry this label plus is_seed: true.
# It is deliberately not one of YEAR_BANDS: seeds are hand-picked, not sampled.
SEED_YEAR_BAND = "foundational"

# Parent chunks give the synthesizer context; child chunks are matched at retrieval time.
# Targets and limits from plan 1.6 (src/ingestion/chunker.py builds, validator.py enforces).
PARENT_CHUNK_SIZE = 1500  # chars: target parent size
CHILD_CHUNK_SIZE = 400    # chars: target new text per child
CHUNK_OVERLAP = 50        # chars: the most a child repeats from the previous child (counts toward its size)
PARENT_MAX_CHARS = 2000   # hard maximum per parent
CHILD_MAX_CHARS = 600     # hard maximum per child
CHILD_P90_MAX_CHARS = 500  # the 90th percentile of child sizes across the whole corpus

# --- Enrichment ----------------------------------------------------------------
SEMANTIC_SCHOLAR_API_KEY = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "")
S2_BASE_URL = "https://api.semanticscholar.org/graph/v1/paper"
OPENALEX_BASE_URL = "https://api.openalex.org/works"
# OpenAlex "polite pool" contact address. Set it in .env; never hardcode it.
OPENALEX_MAILTO = os.getenv("OPENALEX_MAILTO", "")

# --- Embeddings ----------------------------------------------------------------
EMBED_MODEL = "BAAI/bge-large-en-v1.5"
EMBED_DIM = 1024
EMBED_BATCH_SIZE = 64
# v1 value, kept unchanged in Phase 0. Plan item 3.1 switches it to the official
# BGE instruction: "Represent this sentence for searching relevant passages: "
BGE_QUERY_PREFIX = "BGE query: "


def get_device() -> str:
    """Return "cuda" when a GPU is available, else "cpu" (imports torch lazily)."""
    import torch
    return "cuda" if torch.cuda.is_available() else "cpu"


# --- Vector store ----------------------------------------------------------------
PINECONE_API_KEY = os.getenv("PINECONE_API_KEY")
PINECONE_INDEX = os.getenv("PINECONE_INDEX_NAME", "paperpilot")

# --- Retrieval ---------------------------------------------------------------------
# HybridRetriever defaults
TOP_K_DENSE = 15
TOP_K_BM25 = 10
TOP_K_FINAL = 12
RRF_K = 60

# Agent retriever node: first pass, then wider search on reformulation retries
AGENT_INCLUDE_ABSTRACTS = True
AGENT_TOP_K_DENSE_BASE = 10
AGENT_TOP_K_BM25_BASE = 10
AGENT_TOP_K_FINAL_BASE = 10
AGENT_TOP_K_DENSE_RETRY = 20
AGENT_TOP_K_BM25_RETRY = 20
AGENT_TOP_K_FINAL_RETRY = 15

# --- LLMs (OpenRouter) ---------------------------------------------------------------
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Model per agent node. Changing these is decided at the model-switch gate (plan 5.0).
LLM_MODELS = {
    "decomposer":   "deepseek/deepseek-chat",
    "critic":       "deepseek/deepseek-chat",
    "reformulator": "deepseek/deepseek-chat",
    "synthesizer":  "deepseek/deepseek-v4-flash",
    "verifier":     "deepseek/deepseek-chat",
}
DEFAULT_LLM_MODEL = "deepseek/deepseek-v4-flash"

# Evaluation-only models
EVAL_JUDGE_MODEL = "deepseek/deepseek-chat"          # RAGAS judge (eval/ragas_eval.py)
GOLD_GENERATOR_MODEL = "deepseek/deepseek-v4-flash"  # eval/generate_gold_questions.py

# --- Tracing (OpenTelemetry) ------------------------------------------------------------
# Off by default so nothing breaks when no trace viewer is running.
TRACING_ENABLED = os.getenv("PAPERPILOT_TRACING", "0").strip().lower() in {"1", "true", "yes", "on"}
# "otlp" sends spans to a trace viewer; "console" prints them (useful without Docker).
TRACING_EXPORTER = os.getenv("PAPERPILOT_TRACING_EXPORTER", "otlp").strip().lower()
# Default is the local Arize Phoenix collector (OTLP over HTTP).
OTLP_TRACES_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://localhost:6006/v1/traces")
# Whether spans may contain prompt and answer text. Explicit opt-in: off unless set to 1.
# Turning tracing on does NOT turn this on.
TRACE_CAPTURE_CONTENT = os.getenv("PAPERPILOT_TRACE_CONTENT", "0").strip().lower() in {"1", "true", "yes", "on"}
SERVICE_NAME = "paperpilot"
