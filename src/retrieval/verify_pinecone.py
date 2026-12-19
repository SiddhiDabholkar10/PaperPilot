# verify_pinecone.py
from pinecone import Pinecone
from src.config import PINECONE_API_KEY, PINECONE_INDEX, EMBED_MODEL, V1_INDEX, get_device

# PINECONE_INDEX is v1's index, so the query uses v1's prefix (plan 3.1)
QUERY_PREFIX = V1_INDEX.query_prefix

pc = Pinecone(api_key=PINECONE_API_KEY)
index = pc.Index(PINECONE_INDEX)

stats = index.describe_index_stats()
print(f"Total vectors: {stats.total_vector_count}")
print(f"Dimension: {stats.dimension}")
print(f"Index fullness: {stats.index_fullness}")

# Test a sample query
from sentence_transformers import SentenceTransformer

model = SentenceTransformer(EMBED_MODEL, device=get_device())

query = f"{QUERY_PREFIX}what is the attention mechanism in transformers?"
query_emb = model.encode(query, normalize_embeddings=True).tolist()

results = index.query(
    vector=query_emb,
    top_k=5,
    include_metadata=True
)

print(f"\nTest query: '{query[:60]}'")
print(f"Top 5 results:")
for match in results.matches:
    print(f"  [{match.score:.4f}] {match.metadata.get('title', '')[:50]}")
    print(f"           section: {match.metadata.get('section', '')[:50]}")
    print(f"           year: {match.metadata.get('year')}")
    print(f"           citations: {match.metadata.get('citation_count')}")