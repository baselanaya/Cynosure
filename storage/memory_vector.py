"""
Vector Memory — Semantic search over past trading analyses.

Uses Qdrant (runs fully locally, no API key needed).
This is an OPTIONAL dependency. If qdrant-client is not installed,
all methods degrade gracefully to no-ops / empty results.

To enable:
    pip install qdrant-client[fastembed]
"""

import hashlib
import logging
from datetime import datetime
from typing import Optional

logger = logging.getLogger("cynosure.vector_memory")

_QDRANT_AVAILABLE = False
_client = None
_embed_model = None
_COLLECTION_NAME = "trading_reasoning"
_EMBEDDING_DIM = 384  # fastembed default model (BAAI/bge-small-en-v1.5)

try:
    from qdrant_client import QdrantClient
    from qdrant_client import models
    _QDRANT_AVAILABLE = True
except ImportError:
    logger.info("qdrant-client not installed — vector memory disabled. Run: pip install qdrant-client[fastembed]")


def _get_client() -> Optional["QdrantClient"]:
    global _client
    if not _QDRANT_AVAILABLE:
        return None
    if _client is None:
        _client = QdrantClient(path="memory/qdrant")
        # Ensure collection exists
        collections = [c.name for c in _client.get_collections().collections]
        if _COLLECTION_NAME not in collections:
            _client.create_collection(
                collection_name=_COLLECTION_NAME,
                vectors_config=models.VectorParams(
                    size=_EMBEDDING_DIM,
                    distance=models.Distance.COSINE,
                ),
            )
    return _client


def _embed(text: str) -> list[float]:
    """Generate a simple embedding for text using fastembed via qdrant-client."""
    global _embed_model
    client = _get_client()
    if client is None:
        return []
    try:
        # qdrant-client bundles fastembed; use its built-in embedding
        from fastembed import TextEmbedding
        if _embed_model is None:
            try:
                _embed_model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
            except Exception as e:
                logger.warning(f"Failed to load embedding model ({e}). Clearing cache and retrying...")
                import shutil
                import tempfile
                from pathlib import Path
                cache_dir = Path(tempfile.gettempdir()) / "fastembed_cache"
                if cache_dir.exists():
                    shutil.rmtree(cache_dir, ignore_errors=True)
                # Retry once
                _embed_model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
                
        embeddings = list(_embed_model.embed([text]))
        return embeddings[0].tolist()
    except Exception as e:
        logger.warning(f"Embedding generation failed: {e}")
        return []


def _text_to_id(text: str) -> int:
    """Generate a deterministic integer-safe point ID from text."""
    return int(hashlib.sha256(text.encode()).hexdigest()[:15], 16)


def store_analysis(
    ticker: str,
    reasoning: str,
    action: str,
    confidence: float,
    trade_id: Optional[int] = None,
):
    """Embed and store an analysis reasoning trace."""
    client = _get_client()
    if client is None:
        return

    vector = _embed(reasoning)
    if not vector:
        return

    doc_id_str = f"{ticker}_{datetime.now().isoformat()}"
    point_id = _text_to_id(doc_id_str)

    payload = {
        "ticker": ticker,
        "action": action,
        "confidence": confidence,
        "timestamp": str(datetime.now()),
        "outcome": "open",
        "reasoning": reasoning,
    }
    if trade_id is not None:
        payload["trade_id"] = trade_id

    try:
        client.upsert(
            collection_name=_COLLECTION_NAME,
            points=[
                models.PointStruct(
                    id=point_id,
                    vector=vector,
                    payload=payload,
                )
            ],
        )
    except Exception as e:
        logger.warning(f"Vector store failed: {e}")


def update_outcome(ticker: str, trade_id: int, pnl_pct: float):
    """Mark a stored analysis with its actual outcome."""
    client = _get_client()
    if client is None:
        return
    try:
        # Search for points matching ticker + trade_id
        results = client.scroll(
            collection_name=_COLLECTION_NAME,
            scroll_filter=models.Filter(
                must=[
                    models.FieldCondition(key="ticker", match=models.MatchValue(value=ticker)),
                    models.FieldCondition(key="trade_id", match=models.MatchValue(value=trade_id)),
                ]
            ),
            limit=10,
        )
        points, _ = results
        if points:
            for point in points:
                client.set_payload(
                    collection_name=_COLLECTION_NAME,
                    payload={
                        "pnl_pct": pnl_pct,
                        "outcome": "win" if pnl_pct > 0 else "loss",
                    },
                    points=[point.id],
                )
    except Exception as e:
        logger.warning(f"Vector outcome update failed: {e}")


def query_similar_analyses(
    ticker: str,
    current_context: str,
    n: int = 5,
    same_ticker_only: bool = True,
) -> list[dict]:
    """
    Find past analyses semantically similar to the current one.
    Returns a list of dicts with keys: reasoning, action, outcome, pnl_pct.
    """
    client = _get_client()
    if client is None:
        return []

    vector = _embed(current_context)
    if not vector:
        return []

    try:
        query_filter = None
        if same_ticker_only:
            query_filter = models.Filter(
                must=[
                    models.FieldCondition(key="ticker", match=models.MatchValue(value=ticker)),
                ]
            )

        results = client.query_points(
            collection_name=_COLLECTION_NAME,
            query=vector,
            query_filter=query_filter,
            limit=min(n, 10),
            with_payload=True,
        )

        return [
            {
                "reasoning": point.payload.get("reasoning", ""),
                "action": point.payload.get("action"),
                "outcome": point.payload.get("outcome"),
                "pnl_pct": point.payload.get("pnl_pct"),
                "confidence": point.payload.get("confidence"),
                "timestamp": point.payload.get("timestamp"),
            }
            for point in results.points
            if point.payload
        ]
    except Exception as e:
        logger.warning(f"Vector query failed: {e}")
        return []


def format_past_analyses_for_prompt(analyses: list[dict]) -> str:
    """Format past similar analyses into a compact string for the LLM context."""
    if not analyses:
        return ""
    lines = ["Relevant past analyses on this ticker:"]
    for a in analyses:
        outcome = a.get("outcome", "open")
        pnl = f" ({a['pnl_pct']:+.1f}%)" if a.get("pnl_pct") is not None else ""
        lines.append(
            f"  [{a.get('timestamp', '')[:10]}] {a.get('action')} — "
            f"confidence {float(a.get('confidence') or 0):.0%} — "
            f"outcome: {outcome}{pnl}"
        )
        if a.get("reasoning"):
            lines.append(f"  Reasoning: {a['reasoning'][:200]}...")
    return "\n".join(lines)
