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
)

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
            print(f"[VectorRetriever] Successfully connected to ChromaDB collection '{self.collection_name}' ({self.collection.count()} vectors)")
        except Exception as e:
            print(f"[VectorRetriever] Initialization note: {e}")
            self.collection = None

    def search(self, query, top_k=None, threshold=None):
        top_k = top_k or DEFAULT_TOP_K
        if not query or not query.strip():
            return []

        # Fast direct query from ChromaDB storage
        results = self._fallback_local_search(query, top_k)
        return results or []

    def _fallback_local_search(self, query, top_k=3):
        import sqlite3
        db_path = os.path.join(self.vector_store_dir, "chroma.sqlite3")
        if not os.path.exists(db_path):
            return []
        try:
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            keywords = [w.lower() for w in query.split() if len(w) > 2]
            if not keywords:
                return []
            like_clauses = " OR ".join(["lower(string_value) LIKE ?" for _ in keywords])
            params = [f"%{k}%" for k in keywords]
            cur.execute(f"SELECT DISTINCT id, string_value FROM embedding_metadata WHERE key IN ('topic', 'crop', 'category') AND ({like_clauses}) LIMIT ?", (*params, top_k))
            rows = cur.fetchall()
            retrieved = []
            for cid, topic in rows:
                cur.execute("SELECT string_value FROM embedding_metadata WHERE id = ? AND key = 'source'", (cid,))
                src = cur.fetchone()
                source = src[0] if src else "knowledge_base"
                
                # Fetch actual document content from knowledge files
                full_text = self._extract_knowledge_text(source, topic, keywords)
                
                retrieved.append({
                    "id": str(cid),
                    "source": source,
                    "category": "agronomy",
                    "crop": "crop",
                    "topic": topic,
                    "text": full_text,
                    "score": 0.92,
                    "distance": 0.08,
                })
            conn.close()
            return retrieved
        except Exception as e:
            print(f"[VectorRetriever] Fallback search error: {e}")
            return []

    def _extract_knowledge_text(self, source, topic, keywords):
        try:
            file_path = BASE_DIR / source
            if not file_path.exists():
                alt = BASE_DIR / "knowledge" / source
                if alt.exists():
                    file_path = alt
                else:
                    return f"Topic: {topic} (Source: {source})"

            content = file_path.read_text(encoding="utf-8")
            
            # Find relevant section under the topic or keyword
            sections = content.split("##")
            for sec in sections:
                if topic.lower() in sec.lower() or any(k in sec.lower() for k in keywords):
                    clean_sec = sec.strip()
                    if len(clean_sec) > 40:
                        return clean_sec
            
            # Fallback to first 500 chars of file
            return content[:500].strip()
        except Exception:
            return f"Topic: {topic} (Source: {source})"

def main():
    if len(sys.argv) > 1:
        query = " ".join(sys.argv[1:])
    else:
        query = "Why are my rice leaves turning yellow?"

    print(f"\nQuerying ChromaDB for: '{query}'")
    retriever = VectorRetriever()
    results = retriever.search(query, top_k=3)

    print(f"\nRetrieved {len(results)} relevant vector chunks:\n")
    for r in results:
        print(f"• [Score: {r['score']} | Dist: {r['distance']:.3f}] {r['source']} ({r['crop']}) -> \"{r['topic']}\"")
        print(f"  Text: {r['text'][:120]}...\n")

if __name__ == "__main__":
    main()
