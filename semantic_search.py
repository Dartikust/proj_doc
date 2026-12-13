
from functools import lru_cache
import sqlite3

import numpy as np

from db import DB_PATH

MODEL_NAME = "BAAI/bge-m3"
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 200


@lru_cache(maxsize=1)
def get_model():
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(MODEL_NAME)


def split_text(text: str) -> list[str]:
    if not text or not text.strip():
        return []

    text = " ".join(text.split())
    chunks = []
    start = 0

    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        chunk = text[start:end].strip()

        if chunk:
            chunks.append(chunk)

        if end == len(text):
            break

        start = end - CHUNK_OVERLAP

    return chunks


def init_semantic_db():
    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS contract_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contract_id INTEGER NOT NULL,
                chunk_index INTEGER NOT NULL,
                chunk_text TEXT NOT NULL,
                embedding BLOB NOT NULL,
                UNIQUE(contract_id, chunk_index)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_contract_chunks_contract_id
            ON contract_chunks(contract_id)
        """)


def index_contract(contract_id: int, text: str) -> int:
    init_semantic_db()
    chunks = split_text(text)

    if not chunks:
        delete_contract_index(contract_id)
        return 0

    model = get_model()
    vectors = model.encode(
        chunks,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    )

    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        conn.execute(
            "DELETE FROM contract_chunks WHERE contract_id = ?",
            (contract_id,),
        )
        conn.executemany("""
            INSERT INTO contract_chunks
                (contract_id, chunk_index, chunk_text, embedding)
            VALUES (?, ?, ?, ?)
        """, [
            (
                contract_id,
                i,
                chunk,
                np.asarray(vector, dtype=np.float32).tobytes(),
            )
            for i, (chunk, vector) in enumerate(zip(chunks, vectors))
        ])

    return len(chunks)


def delete_contract_index(contract_id: int):
    init_semantic_db()
    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        conn.execute(
            "DELETE FROM contract_chunks WHERE contract_id = ?",
            (contract_id,),
        )


def semantic_search(query: str, limit: int = 10, access_level=None) -> list[dict]:
    query = query.strip()
    if not query:
        return []

    init_semantic_db()

    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        rows = conn.execute("""
            SELECT chunks.contract_id, chunks.chunk_text, chunks.embedding
            FROM contract_chunks AS chunks
            JOIN contracts ON contracts.id = chunks.contract_id
        """ + (" WHERE contracts.access_level = ?" if access_level else ""),
            [access_level] if access_level else []).fetchall()

    if not rows:
        return []

    model = get_model()
    query_vector = model.encode(
        query,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    ).astype(np.float32)

    best_by_contract = {}

    for contract_id, chunk_text, blob in rows:
        vector = np.frombuffer(blob, dtype=np.float32)

        if vector.shape != query_vector.shape:
            continue

        score = float(np.dot(query_vector, vector))
        previous = best_by_contract.get(contract_id)
        if previous is not None and previous["score"] >= score:
            continue
        best_by_contract[contract_id] = {
            "contract_id": contract_id,
            "text": chunk_text,
            "score": score,
        }

    results = sorted(best_by_contract.values(), key=lambda item: (-item["score"], item["contract_id"]))
    return results[:max(1, limit)]
