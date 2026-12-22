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
from dataclasses import dataclass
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
# The 20 questions with a reviewed answer key (Phase 3 Stage B, 2026-12-19). The questions are
# unchanged; gold_questions.json stays as it is, because the frozen v1 0.550 belongs to it.
GOLD_QUESTIONS_REVIEWED20_FILE = EVAL_DIR / "gold_questions_reviewed20.json"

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

# --- Embeddings ----------------------------------------------------------------
EMBED_MODEL = "BAAI/bge-large-en-v1.5"
# The exact model revision the v2 index is built with (plan 2.1). The tokenizer ships in
# the same Hugging Face repository, so this one commit pins both.
EMBED_MODEL_REVISION = "d4aa6901d3a41ba39fb536a557fa166f842b0e09"
EMBED_MAX_SEQ_LENGTH = 512  # tokens; BGE truncates anything longer
EMBED_DIM = 1024
EMBED_BATCH_SIZE = 64
# The text put before a query when it is embedded (plan 3.1). It belongs to an index version
# (IndexLayout.query_prefix), not to the whole program: v2 uses BGE's documented instruction,
# v1 keeps the prefix its frozen baseline was measured with, so that baseline stays reproducible.
BGE_QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "
V1_QUERY_PREFIX = "BGE query: "


def get_device() -> str:
    """Return "cuda" when a GPU is available, else "cpu" (imports torch lazily)."""
    import torch
    return "cuda" if torch.cuda.is_available() else "cpu"


# --- Vector store ----------------------------------------------------------------
PINECONE_API_KEY = os.getenv("PINECONE_API_KEY")
PINECONE_INDEX = os.getenv("PINECONE_INDEX_NAME", "paperpilot")
# The frozen v1 index, as pinned in data/manifests/paperpilot-v1-artifacts.json. Nothing
# may write to it (plan 2.0), whatever PINECONE_INDEX_NAME says.
V1_PINECONE_INDEX = "paperpilot"
# v1's index settings; the v2 index is created with the same ones (plan 2.2). Its dimension
# is the embeddings' (EMBED_DIM).
PINECONE_METRIC = "cosine"
PINECONE_CLOUD = "aws"
PINECONE_REGION = "us-east-1"


# --- Index versions (plan 2.0) -----------------------------------------------------------
@dataclass(frozen=True)
class IndexLayout:
    """
    Where one index version lives: its Pinecone index and its local files. `root` is the
    one folder every build output goes in; v1 has none, because it is frozen (plan 0.6)
    and only ever restored from its bundle, never built.

    v1's files are at the paths below. A built layout (v2) writes each run of a stage into
    a new version folder inside the stage's folder (`embeddings_dir`, `bm25_dir`, and
    `db_path.parent` for the database), and build.json names the version that counts
    (src/retrieval/index_build.py); there, `bm25_index`, `bm25_ids` and `db_path` give the
    folders and the file names, not the files themselves.
    """
    name: str
    pinecone_index: str
    root: Path | None
    db_path: Path
    bm25_dir: Path
    embeddings_dir: Path
    query_prefix: str = BGE_QUERY_INSTRUCTION  # plan 3.1; v1 passes V1_QUERY_PREFIX

    @property
    def bm25_index(self) -> Path:
        return self.bm25_dir / "bm25_index.pkl"

    @property
    def bm25_ids(self) -> Path:
        return self.bm25_dir / "bm25_chunk_ids.json"

    @property
    def bm25_parent_dir(self) -> Path | None:
        """BM25 over the parent chunks (plan 3.9): its own stage, beside the child BM25."""
        return self.root / "bm25_parent" if self.root else None

    @property
    def build_manifest(self) -> Path | None:
        """What the build read and wrote, stage by stage (src/retrieval/index_build.py)."""
        return self.root / "build.json" if self.root else None

    @property
    def upload_log(self) -> Path | None:
        """The Pinecone upload log, kept apart from the database so a rebuild never erases it."""
        return self.root / "upload_log.sqlite" if self.root else None

    @property
    def pinecone_dir(self) -> Path | None:
        """The verified upload's report, in a version folder like the other stages (plan 2.2)."""
        return self.root / "pinecone" if self.root else None


INDEX_V2_DIR = DATA_DIR / "index_v2"  # git-ignored, like the rest of data/
V1_INDEX = IndexLayout("v1", PINECONE_INDEX, None, DB_PATH, INDEX_DIR, EMBEDDINGS_DIR,
                       query_prefix=V1_QUERY_PREFIX)
V2_INDEX = IndexLayout("v2", "paperpilot-v2", INDEX_V2_DIR, INDEX_V2_DIR / "database" / "paperpilot_v2.db",
                       INDEX_V2_DIR / "bm25", INDEX_V2_DIR / "embeddings", query_prefix=BGE_QUERY_INSTRUCTION)
INDEX_LAYOUTS = {layout.name: layout for layout in (V1_INDEX, V2_INDEX)}
# The version the app (agent and API) reads unless told otherwise: v2 since Phase 3 (Checkpoint 3
# passed with 3.10; switched after the agent and API rollout). PAPERPILOT_INDEX=v1 (or an explicit
# layout) selects v1, which stays runnable.
# Prerequisite: the active index's local files must be present. v2's are not in git: on a fresh
# clone, restore the pinned snapshot first (RESTORE_COMMANDS["v2"]), then
#     python -m scripts.artifacts verify --version v2.1
# Without them the API answers 503 and names the command; the bundle itself is local (plan 7.5).
DEFAULT_INDEX = "v2"
RESTORE_COMMANDS = {
    "v1": "python -m scripts.artifacts restore --bundle data/snapshots/paperpilot-v1-artifacts.zip",
    "v2": "python -m scripts.artifacts restore --bundle data/snapshots/paperpilot-v2.1-artifacts.zip",
}


def index_layout(name: str | None = None) -> IndexLayout:
    """The layout named `name`, else PAPERPILOT_INDEX, else DEFAULT_INDEX."""
    name = name or os.getenv("PAPERPILOT_INDEX", "").strip() or DEFAULT_INDEX
    if name not in INDEX_LAYOUTS:
        raise ValueError(f"unknown index version {name!r}; choose one of {sorted(INDEX_LAYOUTS)}")
    return INDEX_LAYOUTS[name]

# --- Retrieval ---------------------------------------------------------------------
# HybridRetriever defaults
TOP_K_DENSE = 15
TOP_K_BM25 = 10
TOP_K_FINAL = 12
RRF_K = 60
# RRF weights (dense, BM25): v1's 2:1, the default in every mode. Plan 3.10: other weights are
# opt-in and only with parent-level fusion (bm25_level="parent"); the candidate measured for
# Checkpoint 3 is 1:1 over 30 dense chunks and 10 BM25 parents. v1 stays the default index until
# a live v2 configuration passes the checkpoint.
RRF_WEIGHTS = (2.0, 1.0)
# At most this many results per paper (plan 3.2). The old comment said 2 while the code
# allowed 1; the Stage B replay found 2 lower in every setting tried, so 1 stays.
MAX_CHUNKS_PER_PAPER = 1
BM25_LEVELS = ("child", "parent")   # plan 3.9: which chunks the keyword search covers

# Agent retriever node (plan 3.10 rollout): the retrieval configuration per index version. The agent
# builds its retriever from "retriever", asks for "first" on its first pass and "retry" after a
# reformulation (top_k = results, top_k_dense / top_k_bm25 = candidate chunk budgets). v1 keeps its
# old agent settings. v2 uses the configuration that passed Checkpoint 3 (parent BM25, RRF 1:1,
# 30 dense / 10 BM25 parents, 10 results); its retry keeps those budgets and returns 15 results.
# A retry never asks for fewer candidates than the first pass (review of 3.10; agent_retrieval checks).
AGENT_INCLUDE_ABSTRACTS = True
AGENT_RETRIEVAL = {
    "v1": {
        "retriever": {"bm25_level": "child"},
        "first": {"top_k_dense": 10, "top_k_bm25": 10, "top_k": 10},
        "retry": {"top_k_dense": 20, "top_k_bm25": 20, "top_k": 15},
    },
    "v2": {
        "retriever": {"bm25_level": "parent", "rrf_weights": (1.0, 1.0)},
        "first": {"top_k_dense": 30, "top_k_bm25": 10, "top_k": 10},
        "retry": {"top_k_dense": 30, "top_k_bm25": 10, "top_k": 15},
    },
}


def agent_retrieval(index_name: str) -> dict:
    """The agent's retrieval configuration for an index version (plan 3.10 rollout). Refuses an
    unknown version, and a retry that asks for fewer candidates or results than the first pass."""
    if index_name not in AGENT_RETRIEVAL:
        raise ValueError(f"no agent retrieval configuration for index {index_name!r}; "
                         f"configured: {sorted(AGENT_RETRIEVAL)}")
    cfg = AGENT_RETRIEVAL[index_name]
    for name in ("top_k_dense", "top_k_bm25", "top_k"):
        if cfg["retry"][name] < cfg["first"][name]:
            raise ValueError(f"index {index_name}: the retry's {name} ({cfg['retry'][name]}) is below the first "
                             f"pass's ({cfg['first'][name]}); a retry must not shrink the search")
    return cfg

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

# Plan 4.3: the synthesizer's output budget and reasoning. deepseek-v4-flash's hidden reasoning
# counts against max_tokens (Experiment 2: 800 left empty or cut answers). OpenRouter lists the
# efforts xhigh, high (its default) and none for this model, and no reasoning budget. "default"
# sends no reasoning setting (variant A); "none" turns reasoning off (variant B). Plan 4.3 chose
# "none" (2026-12-20): in two dev10 runs each, B passed the writer gate both times (every reply
# "stop" first try, 0 reasoning tokens, max completion tokens 792); A failed it both times (3 replies
# cut off at 4,000 by 3,491-3,950 reasoning tokens per truncated attempt). PAPERPILOT_SYNTH_REASONING
# overrides it (the
# agent eval's --synth-reasoning). A reply cut off (finish_reason length) or blank gets one retry with
# SYNTHESIZER_RETRY_MAX_TOKENS.
SYNTHESIZER_MAX_TOKENS = 4000
SYNTHESIZER_RETRY_MAX_TOKENS = 8000
SYNTHESIZER_REASONING_CHOICES = ("default", "none", "high", "xhigh")
SYNTHESIZER_REASONING = "none"


def synthesizer_reasoning() -> str:
    """The synthesizer's reasoning effort: PAPERPILOT_SYNTH_REASONING, else SYNTHESIZER_REASONING."""
    value = os.getenv("PAPERPILOT_SYNTH_REASONING", "").strip().lower() or SYNTHESIZER_REASONING
    if value not in SYNTHESIZER_REASONING_CHOICES:
        raise ValueError(f"PAPERPILOT_SYNTH_REASONING={value!r}; choose one of {SYNTHESIZER_REASONING_CHOICES}")
    return value


# Plan 4.7 step 2c: whether the verifier also removes citations it judges irrelevant to the
# question ("support+relevance") or only unsupported ones ("support"). Off until measured and reviewed.
VERIFIER_DROP_IRRELEVANT = False
VERIFIER_POLICIES = ("support", "support+relevance")


def verifier_policy() -> str:
    """The verifier's edit policy: PAPERPILOT_VERIFIER_DROP_IRRELEVANT (1/0), else VERIFIER_DROP_IRRELEVANT."""
    raw = os.getenv("PAPERPILOT_VERIFIER_DROP_IRRELEVANT", "").strip().lower()
    if raw and raw not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
        raise ValueError(f"PAPERPILOT_VERIFIER_DROP_IRRELEVANT={raw!r}; use 1 or 0")
    on = raw in {"1", "true", "yes", "on"} if raw else VERIFIER_DROP_IRRELEVANT
    return VERIFIER_POLICIES[1] if on else VERIFIER_POLICIES[0]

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
