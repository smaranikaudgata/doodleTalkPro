import re
import asyncio
from google import genai
from google.genai import types
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
import app.db.models as models
from app.utils.constants import DocumentStatus
from app.config import settings

# Initialize the Gemini client once at module level
client = genai.Client(api_key=settings.gemini_api_key.get_secret_value())

# Splits extracted text into overlapping chunks. Goal is to break at sentence/word boundaries instead of slicing words in half.
def chunk_text(text: str, chunk_size: int = 1000, overlap: int = 200) -> list[str]:
    if not text or not text.strip():
        return []

    if overlap >= chunk_size:
        raise ValueError("overlap must be smaller than chunk_size")

    # Normalize excessive whitespace/newlines from extracted text
    cleaned_text = re.sub(r"\s+", " ", text).strip()

    chunks: list[str] = []
    start = 0
    text_length = len(cleaned_text)

    while start < text_length:
        end = start + chunk_size

        # Break cleanly on a period or space
        if end < text_length:
            # Look backwards from `end` for a period followed by space
            last_period = cleaned_text.rfind(". ", start, end)
            if last_period != -1 and last_period > start + (chunk_size // 2):
                end = last_period + 1  # Include the period
            else:
                # Fallback: break on the last space, don't cut a word in half
                last_space = cleaned_text.rfind(" ", start, end)
                if last_space != -1 and last_space > start:
                    end = last_space

        chunk = cleaned_text[start:end].strip()
        if chunk:
            chunks.append(chunk)

        if end >= text_length:
            break

        # Next window
        start = end - overlap

    return chunks

# Generates one 768-dim normalized embedding per text chunk concurrently. Uses the async client (client.aio) so it never blocks FastAPI's event loop.
async def generate_embeddings(
    texts: list[str],
    task_type: str = "RETRIEVAL_DOCUMENT",
    max_concurrency: int = 5,
) -> list[list[float]]:
    if not texts:
        return []

    semaphore = asyncio.Semaphore(max_concurrency)

    async def _embed_one(text: str) -> list[float]:
        async with semaphore:
            response = await client.aio.models.embed_content(
                model="gemini-embedding-2",
                contents=text,
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=768,
                ),
            )
            return response.embeddings[0].values

    return await asyncio.gather(*(_embed_one(t) for t in texts))

# Embeds the user's query and retrieves the top-k most semantically similar document chunks via HNSW cosine distance
async def search_similar_chunks(
    db: AsyncSession,
    query: str,
    user_id: int,
    doc_id: int | None = None,
    top_k: int = 5,
    max_distance: float = 0.65, # Capping it at 0.65 drops irrelevant matches while still being forgiving enough for paraphrased questions.
) -> list[dict]:
    if not query.strip():
        return []

    # Embed the user's question as a RETRIEVAL_QUERY
    embeddings = await generate_embeddings([query], task_type="RETRIEVAL_QUERY")
    query_vector = embeddings[0]

    # Define cosine distance expression (uses your HNSW vector_cosine_ops index)
    distance_expr = models.DocumentChunk.embedding.cosine_distance(query_vector)

    # Build the query with ownership + completed-status guards
    stmt = (
        select(
            models.DocumentChunk.id,
            models.DocumentChunk.doc_id,
            models.Document.filename,
            models.DocumentChunk.text_content,
            distance_expr.label("distance"),
        )
        .join(models.Document, models.DocumentChunk.doc_id == models.Document.id)
        .where(
            models.Document.user_id == user_id,
            models.Document.status == DocumentStatus.completed,
            distance_expr <= max_distance,
        )
    )

    # Scope search to a single selected document
    if doc_id is not None:
        stmt = stmt.where(models.DocumentChunk.doc_id == doc_id)

    stmt = stmt.order_by(distance_expr.asc()).limit(top_k)

    result = await db.execute(stmt)
    rows = result.all()

    return [
        {
            "chunk_id": row.id,
            "doc_id": row.doc_id,
            "filename": row.filename,
            "text_content": row.text_content,
            "distance": round(float(row.distance), 4),
        }
        for row in rows
    ]