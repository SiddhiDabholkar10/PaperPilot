"""
Dependency sanity check: imports every runtime package in requirements.txt and
reports the torch / CUDA setup. Run from the repo root:

    python check_install.py
"""
import importlib

PACKAGES = [
    ("arxiv", "arxiv"),
    ("fitz", "PyMuPDF"),
    ("requests", "requests"),
    ("tqdm", "tqdm"),
    ("dotenv", "python-dotenv"),
    ("numpy", "numpy"),
    ("torch", "torch"),
    ("sentence_transformers", "sentence-transformers"),
    ("transformers", "transformers"),
    ("rank_bm25", "rank-bm25"),
    ("pinecone", "pinecone-client"),
    ("langchain_core", "langchain-core"),
    ("langchain_openai", "langchain-openai"),
    ("langgraph", "langgraph"),
    ("pydantic", "pydantic"),
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("opentelemetry.sdk.trace", "opentelemetry-sdk"),
    ("opentelemetry.exporter.otlp.proto.http.trace_exporter", "opentelemetry-exporter-otlp-proto-http"),
]

failed = []
for module, package in PACKAGES:
    try:
        importlib.import_module(module)
        print(f"  [OK]   {package}")
    except Exception as e:  # noqa: BLE001 - report every failure, don't stop
        failed.append(package)
        print(f"  [FAIL] {package}: {e}")

import torch  # noqa: E402

print(f"\ntorch: {torch.__version__}")
print(f"CUDA available: {torch.cuda.is_available()}")
print(f"GPU: {torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'None'}")

if failed:
    raise SystemExit(f"\n{len(failed)} package(s) failed to import: {', '.join(failed)}")
print("\nAll runtime packages import correctly.")
