import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from rag.config import (
    VECTOR_STORE_DIR,
    COLLECTION_NAME,
    DEFAULT_TOP_K,
    SIMILARITY_THRESHOLD,
    DISTANCE_THRESHOLD,
    EMBEDDING_MODEL,
)

# ── Lazy-loaded local embedding model (shared across all retriever instances) ─
_embedding_model = None

def _get_embedding_model():
    """Load the sentence-transformers model once and reuse it."""
    global _embedding_model
    if _embedding_model is None:
        from sentence_transformers import SentenceTransformer
        print(f"[VectorRetriever] Loading embedding model '{EMBEDDING_MODEL}' ...")
        _embedding_model = SentenceTransformer(EMBEDDING_MODEL)
        print("[VectorRetriever] Embedding model ready")
    return _embedding_model


class VectorRetriever:
    def __init__(self, vector_store_dir=VECTOR_STORE_DIR, collection_name=COLLECTION_NAME):
        self.vector_store_dir = vector_store_dir
        self.collection_name = collection_name
        self.client = None
        self.collection = None
        self._initialize()

    def _initialize(self):
        try:
            import chromadb
            if not os.path.exists(self.vector_store_dir):
                print(f"[VectorRetriever] Store directory does not exist yet: {self.vector_store_dir}")
                return

            self.client = chromadb.PersistentClient(path=self.vector_store_dir)
            self.collection = self.client.get_collection(name=self.collection_name)
            count = self.collection.count()
            print(f"[VectorRetriever] Connected to ChromaDB collection '{self.collection_name}' ({count} vectors)")
        except Exception as e:
            print(f"[VectorRetriever] Initialization note: {e}")
            self.collection = None

    # ──────────────────────────────────────────────────────────────────────────
    # PRIMARY: Semantic vector search via ChromaDB
    # ──────────────────────────────────────────────────────────────────────────

    def search(self, query, top_k=None, threshold=None):
        """
        Retrieve the most semantically relevant chunks for *query*.

        1. Uses ChromaDB's built-in embedding + HNSW cosine search when the
           collection is available (proper RAG).
        2. Falls back to a lightweight SQLite keyword scan only when the
           collection has not been initialised yet (e.g. before first ingest).
        """
        top_k = top_k or DEFAULT_TOP_K
        threshold = threshold if threshold is not None else SIMILARITY_THRESHOLD

        if not query or not query.strip():
            return []

        # ── Primary path: real semantic search ──────────────────────────────
        if self.collection is not None:
            return self._chromadb_semantic_search(query, top_k, threshold)

        # ── Fallback: SQLite keyword scan (pre-ingest only) ──────────────────
        print("[VectorRetriever] Collection not ready — using SQLite keyword fallback")
        return self._sqlite_keyword_fallback(query, top_k)

    def _chromadb_semantic_search(self, query, top_k, similarity_threshold):
        """
        Use ChromaDB's .query() for genuine cosine-similarity retrieval.
        We embed the query locally (same model as ingestion) and pass
        pre-computed embeddings via query_embeddings= so ChromaDB never
        triggers its own ONNX model downloader.

        ChromaDB returns distances in [0, 2] for cosine space;
        distance = 0 means identical, distance = 2 means opposite.
        We convert: similarity = 1 - (distance / 2)  → range [0, 1].
        """
        try:
            model = _get_embedding_model()
            query_embedding = model.encode(
                [query],
                normalize_embeddings=True,
                show_progress_bar=False,
            ).tolist()

            results = self.collection.query(
                query_embeddings=query_embedding,
                n_results=min(top_k, self.collection.count() or top_k),
                include=["documents", "metadatas", "distances"],
            )

            retrieved = []
            documents  = results.get("documents",  [[]])[0]
            metadatas  = results.get("metadatas",  [[]])[0]
            distances  = results.get("distances",  [[]])[0]
            ids        = results.get("ids",        [[]])[0]

            for doc, meta, dist, cid in zip(documents, metadatas, distances, ids):
                # Convert ChromaDB cosine distance → similarity score [0, 1]
                similarity = max(0.0, 1.0 - dist / 2.0)

                if similarity < similarity_threshold:
                    continue  # below quality threshold

                retrieved.append({
                    "id":       str(cid),
                    "source":   meta.get("source",   "knowledge_base"),
                    "category": meta.get("category", "general"),
                    "crop":     meta.get("crop",      "general"),
                    "topic":    meta.get("topic",     "General"),
                    "text":     doc,
                    "score":    round(similarity, 4),
                    "distance": round(dist, 4),
                })

            print(f"[VectorRetriever] Semantic search returned {len(retrieved)} results "
                  f"(threshold={similarity_threshold})")
            return retrieved

        except Exception as e:
            print(f"[VectorRetriever] Semantic search error: {e}")
            return []

    # ──────────────────────────────────────────────────────────────────────────
    # FALLBACK: Raw SQLite keyword scan (used only when collection is absent)
    # ──────────────────────────────────────────────────────────────────────────

    def _sqlite_keyword_fallback(self, query, top_k=3):
        """
        Last-resort keyword search against ChromaDB's SQLite backing store.
        Only triggered when the ChromaDB collection object is unavailable
        (i.e. the vector store has never been ingested).
        """
        import sqlite3
        db_path = os.path.join(self.vector_store_dir, "chroma.sqlite3")
        if not os.path.exists(db_path):
            return []
        try:
            conn = sqlite3.connect(db_path)
            cur  = conn.cursor()
            keywords = [w.lower() for w in query.split() if len(w) > 2]
            if not keywords:
                conn.close()
                return []

            like_clauses = " OR ".join(["lower(string_value) LIKE ?" for _ in keywords])
            params       = [f"%{k}%" for k in keywords]
            cur.execute(
                f"SELECT DISTINCT id, string_value "
                f"FROM embedding_metadata "
                f"WHERE key IN ('topic', 'crop', 'category') "
                f"AND ({like_clauses}) LIMIT ?",
                (*params, top_k),
            )
            rows = cur.fetchall()

            retrieved = []
            for cid, topic in rows:
                cur.execute(
                    "SELECT string_value FROM embedding_metadata WHERE id = ? AND key = 'source'",
                    (cid,),
                )
                src    = cur.fetchone()
                source = src[0] if src else "knowledge_base"
                full_text = self._extract_knowledge_text(source, topic, keywords)
                retrieved.append({
                    "id":       str(cid),
                    "source":   source,
                    "category": "general",
                    "crop":     "general",
                    "topic":    topic,
                    "text":     full_text,
                    "score":    0.50,   # arbitrary low score — not a real similarity
                    "distance": 1.00,
                })
            conn.close()
            return retrieved

        except Exception as e:
            print(f"[VectorRetriever] SQLite keyword fallback error: {e}")
            return []

    def _extract_knowledge_text(self, source, topic, keywords):
        """Read the source file and pull the most relevant section."""
        try:
            file_path = BASE_DIR / source
            if not file_path.exists():
                alt = BASE_DIR / "knowledge" / source
                if alt.exists():
                    file_path = alt
                else:
                    return f"Topic: {topic} (Source: {source})"

            content  = file_path.read_text(encoding="utf-8")
            sections = content.split("##")
            for sec in sections:
                if topic.lower() in sec.lower() or any(k in sec.lower() for k in keywords):
                    clean = sec.strip()
                    if len(clean) > 40:
                        return clean

            return content[:500].strip()
        except Exception:
            return f"Topic: {topic} (Source: {source})"


# ──────────────────────────────────────────────────────────────────────────────
# CLI entry point for quick testing
# ──────────────────────────────────────────────────────────────────────────────

def main():
    if len(sys.argv) > 1:
        query = " ".join(sys.argv[1:])
    else:
        query = "Why are my rice leaves turning yellow?"

    print(f"\nQuerying ChromaDB for: '{query}'")
    retriever = VectorRetriever()
    results   = retriever.search(query, top_k=3)

    print(f"\nRetrieved {len(results)} relevant chunks:\n")
    for r in results:
        print(f"  [Score: {r['score']} | Dist: {r['distance']:.4f}] "
              f"{r['source']} ({r['crop']}) -> \"{r['topic']}\"")
        print(f"  Text: {r['text'][:120]}...\n")


if __name__ == "__main__":
    main()
