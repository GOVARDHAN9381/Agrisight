import os
import re
import sys
from pathlib import Path

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from rag.config import (
    KNOWLEDGE_DIR,
    VECTOR_STORE_DIR,
    COLLECTION_NAME,
    EMBEDDING_MODEL,
)

def infer_category(file_path):
    normalized = str(file_path).replace("\\", "/").lower()
    categories = ["crops", "diseases", "soil", "fertilizers", "irrigation", "pests", "government"]
    for cat in categories:
        if f"/{cat}/" in normalized:
            return cat
    return "general"

def infer_crop(file_path, content):
    path_lower = str(file_path).lower()
    content_lower = content.lower()
    if "rice" in path_lower or "rice cultivation" in content_lower or "oryza sativa" in content_lower:
        return "rice"
    if "tomato" in path_lower or "tomato cultivation" in content_lower or "lycopersicum" in content_lower:
        return "tomato"
    return "general"

def chunk_document(file_path, content):
    category = infer_category(file_path)
    crop = infer_crop(file_path, content)
    chunks = []

    sections = re.split(r"(?=\n#{1,3}\s)", content)
    chunk_idx = 0

    rel_path = str(file_path).replace("\\", "/")
    if "knowledge/" in rel_path:
        clean_source = "knowledge/" + rel_path.split("knowledge/")[1]
    else:
        clean_source = os.path.basename(file_path)

    # Try to extract structured metadata from filename for better retrieval
    extra_meta = {}
    fname = os.path.basename(file_path)
    # market_kurnool_rice_2026-08-26.md
    m = re.match(r"market_([^_]+)_([^_]+)_(\d{4}-\d{2}-\d{2})", fname, re.I)
    if m:
        extra_meta['mandi'] = m.group(1)
        extra_meta['commodity'] = m.group(2)
        extra_meta['snapshot_date'] = m.group(3)
    # ndvi_field_001_44.md
    n = re.match(r"ndvi_field_([0-9A-Za-z_-]+)_(\d+)", fname, re.I)
    if n:
        extra_meta['field_id'] = f"FIELD-{n.group(1)}"
        extra_meta['ndvi_mean_pct'] = int(n.group(2))

    for section in sections:
        trimmed = section.strip()
        if not trimmed:
            continue

        topic = "General"
        header_match = re.search(r"^#{1,3}\s+(.+)$", trimmed, re.MULTILINE)
        if header_match:
            topic = header_match.group(1).strip()

        text = re.sub(r"^#{1,3}\s+.+$", "", trimmed, flags=re.MULTILINE).strip()
        if not text:
            text = trimmed

        if len(text) < 20:
            continue

        chunk_idx += 1
        chunk_id = f"{clean_source}#chunk_{chunk_idx}"

        chunk = {
            "id": chunk_id,
            "source": clean_source,
            "category": category,
            "crop": crop,
            "topic": topic,
            "text": f"{topic}: {text}" if topic != "General" else text,
        }

        # merge extra metadata if present
        if extra_meta:
            chunk.update(extra_meta)

        chunks.append(chunk)

    return chunks

def load_and_chunk_all_documents(knowledge_dir):
    all_chunks = []
    doc_count = 0

    knowledge_path = Path(knowledge_dir)
    if not knowledge_path.exists():
        print(f"Error: Knowledge directory does not exist at {knowledge_dir}")
        return doc_count, all_chunks

    for file_path in knowledge_path.glob("**/*"):
        if file_path.is_file() and file_path.suffix.lower() in [".md", ".txt"]:
            try:
                content = file_path.read_text(encoding="utf-8")
                if content.strip():
                    doc_count += 1
                    doc_chunks = chunk_document(file_path, content)
                    all_chunks.extend(doc_chunks)
            except Exception as e:
                print(f"Warning: Failed to read {file_path}: {e}")

    return doc_count, all_chunks

class _LocalSentenceTransformerEF:
    """
    Offline embedding function wrapper around the locally-cached
    sentence-transformers all-MiniLM-L6-v2 model.
    Avoids any network calls that DefaultEmbeddingFunction triggers.
    """
    def __init__(self, model_name=EMBEDDING_MODEL):
        from sentence_transformers import SentenceTransformer
        print(f"[Ingestor] Loading local embedding model: '{model_name}' ...")
        self._model = SentenceTransformer(model_name)
        print("[Ingestor] Embedding model ready")

    def __call__(self, input):  # noqa: A002
        embeddings = self._model.encode(
            list(input),
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return embeddings.tolist()


def ingest_to_chromadb(documents_count, chunks):
    import chromadb

    os.makedirs(VECTOR_STORE_DIR, exist_ok=True)
    print(f"Initializing ChromaDB persistent client at: {VECTOR_STORE_DIR}")

    client = chromadb.PersistentClient(path=VECTOR_STORE_DIR)

    # Use the locally cached sentence-transformers model (no download needed)
    local_ef = _LocalSentenceTransformerEF(EMBEDDING_MODEL)

    # Recreate collection cleanly on ingestion rebuild
    try:
        client.delete_collection(name=COLLECTION_NAME)
        print(f"Cleared existing collection: '{COLLECTION_NAME}'")
    except Exception:
        pass

    collection = client.create_collection(
        name=COLLECTION_NAME,
        embedding_function=local_ef,
        metadata={"hnsw:space": "cosine"},
    )

    if not chunks:
        print("No chunks found to ingest.")
        return 0

    ids = [c["id"] for c in chunks]
    documents = [c["text"] for c in chunks]
    # Include any additional metadata discovered during chunking (mandi, commodity, field_id, snapshot_date, ndvi_mean_pct)
    metadatas = []
    for c in chunks:
        md = {
            "source": c.get("source"),
            "category": c.get("category"),
            "crop": c.get("crop"),
            "topic": c.get("topic"),
        }
        # copy any extra keys
        for key in ['mandi', 'commodity', 'snapshot_date', 'field_id', 'ndvi_mean_pct']:
            if key in c:
                md[key] = c[key]
        metadatas.append(md)

    print(f"Generating embeddings and indexing {len(chunks)} chunks into ChromaDB...")
    collection.add(
        ids=ids,
        documents=documents,
        metadatas=metadatas,
    )

    stored_count = collection.count()

    print("\n==================================================")
    print("  AGRISIGHT VECTOR DB INGESTION SUCCESSFUL")
    print("==================================================")
    print(f"Knowledge directory:      {KNOWLEDGE_DIR}")
    print(f"Vector store path:        {VECTOR_STORE_DIR}")
    print(f"Collection name:          {COLLECTION_NAME}")
    print(f"Embedding model:          {EMBEDDING_MODEL} (Default ONNX MiniLM-L6-v2)")
    print("--------------------------------------------------")
    print(f"Documents processed:      {documents_count}")
    print(f"Chunks created:           {len(chunks)}")
    print(f"Embeddings generated:     {len(chunks)}")
    print(f"Vectors stored in Chroma: {stored_count}")
    print("==================================================\n")

    return stored_count

def main():
    print("Starting Agrisight Knowledge Ingestion Pipeline...")
    doc_count, chunks = load_and_chunk_all_documents(KNOWLEDGE_DIR)
    ingest_to_chromadb(doc_count, chunks)

if __name__ == "__main__":
    main()
