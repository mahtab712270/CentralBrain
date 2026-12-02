"""Local embedding service (Ollama / fastembed / injectable providers)."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from array import array
from collections import OrderedDict
from typing import Protocol

import httpx

from central_brain.settings import (
    DEFAULT_EMBEDDING_DIMENSION,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_EMBEDDING_PROVIDER,
    DEFAULT_EMBEDDING_VERSION,
    load_settings,
)

logger = logging.getLogger(__name__)

DEFAULT_MODEL = DEFAULT_EMBEDDING_MODEL
DEFAULT_DIMENSION = DEFAULT_EMBEDDING_DIMENSION
DEFAULT_VERSION = DEFAULT_EMBEDDING_VERSION
DEFAULT_PROVIDER = DEFAULT_EMBEDDING_PROVIDER


class EmbeddingProvider(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...


class FastEmbedProvider:
    """ONNX/CPU embeddings via fastembed."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self._model = None

    def _ensure(self):
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self.model_name)
        return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        model = self._ensure()
        out: list[list[float]] = []
        for vec in model.embed(texts):
            out.append([float(x) for x in vec])
        return out


class OllamaEmbeddingProvider:
    """OpenAI-compatible embeddings via Ollama (`/v1/embeddings`)."""

    def __init__(
        self,
        *,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        from central_brain.intelligence.llm_judge import llm_api_key, llm_base_url

        self.model_name = model_name
        self.base_url = (base_url or llm_base_url()).rstrip("/")
        self.api_key = api_key if api_key is not None else (llm_api_key() or "ollama")
        self.timeout = timeout

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        url = f"{self.base_url}/embeddings"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        body = {"model": self.model_name, "input": texts if len(texts) > 1 else texts[0]}
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(url, headers=headers, json=body)
            resp.raise_for_status()
            data = resp.json()
        items = data.get("data") or []
        items = sorted(items, key=lambda x: int(x.get("index", 0)))
        out: list[list[float]] = []
        for item in items:
            emb = item.get("embedding")
            if not isinstance(emb, list):
                raise RuntimeError("Ollama embeddings response missing embedding vector")
            out.append([float(x) for x in emb])
        if len(out) != len(texts):
            if len(out) == 1 and len(texts) == 1:
                return out
            raise RuntimeError(
                f"Ollama embeddings returned {len(out)} vectors for {len(texts)} texts"
            )
        return out


class FakeEmbeddingProvider:
    """Deterministic unit-test embeddings (no model download).

    Token-overlap aware so similar phrases score high cosine similarity
    (needed for Phase 3 analyze/conflict tests without a real model).
    """

    def __init__(self, dimension: int = DEFAULT_DIMENSION) -> None:
        self.dimension = dimension

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        result: list[list[float]] = []
        for text in texts:
            vals = [0.0] * self.dimension
            tokens = [
                t
                for t in "".join(
                    ch.lower() if ch.isalnum() else " " for ch in (text or "")
                ).split()
                if t
            ]
            if not tokens:
                tokens = ["empty"]
            for token in tokens:
                digest = hashlib.sha256(token.encode("utf-8")).digest()
                for i in range(0, min(len(digest), self.dimension)):
                    vals[i % self.dimension] += (digest[i] / 127.5) - 1.0
            full = hashlib.sha256((text or "").encode("utf-8")).digest()
            for i in range(self.dimension):
                vals[i] += 0.05 * ((full[i % len(full)] / 127.5) - 1.0)
            norm = sum(v * v for v in vals) ** 0.5 or 1.0
            result.append([v / norm for v in vals])
        return result


_lock = threading.Lock()
_singleton: "EmbeddingService | None" = None


def embedding_model_name() -> str:
    return load_settings().embedding_model


def embedding_dimension() -> int:
    return load_settings().embedding_dimension


def embedding_version() -> str:
    return load_settings().embedding_version


def embedding_provider_name() -> str:
    """Return the configured embedding provider (fastembed default)."""
    return load_settings().embedding_provider


def embed_cache_size() -> int:
    """MEMORY_EMBED_CACHE_SIZE (default 2048 vectors, ~12 MB at 768 dims; 0 disables)."""
    raw = (os.environ.get("MEMORY_EMBED_CACHE_SIZE") or "").strip()
    if not raw:
        return 2048
    try:
        return max(0, int(raw))
    except ValueError:
        return 2048


def content_hash(text: str) -> str:
    normalized = " ".join((text or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class EmbeddingService:
    def __init__(
        self,
        *,
        model_name: str | None = None,
        dimension: int | None = None,
        version: str | None = None,
        provider: EmbeddingProvider | None = None,
    ) -> None:
        self.model_name = model_name or embedding_model_name()
        self.dimension = dimension if dimension is not None else embedding_dimension()
        self.version = version or embedding_version()
        self._provider = provider
        self._provider_lock = threading.Lock()
        # Phase 11.0: bounded in-process vector cache (query + document texts).
        # Keyed by the exact text (sha256), so results are identical to a fresh embed.
        self._cache: "OrderedDict[str, array]" = OrderedDict()
        self._cache_lock = threading.Lock()
        self._cache_size = embed_cache_size()
        self.cache_hits = 0
        self.cache_misses = 0

    def _get_provider(self) -> EmbeddingProvider:
        if self._provider is not None:
            return self._provider
        with self._provider_lock:
            if self._provider is None:
                kind = embedding_provider_name()
                if kind == "ollama":
                    self._provider = OllamaEmbeddingProvider(model_name=self.model_name)
                else:
                    self._provider = FastEmbedProvider(self.model_name)
            return self._provider

    def embed(self, text: str) -> list[float]:
        vectors = self.embed_batch([text])
        return vectors[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        texts = list(texts)
        if self._cache_size <= 0:
            return self._embed_uncached(texts)
        keys = [self._cache_key(t) for t in texts]
        result: list[list[float] | None] = [None] * len(texts)
        missing: list[int] = []
        with self._cache_lock:
            for i, key in enumerate(keys):
                hit = self._cache.get(key)
                if hit is not None:
                    self._cache.move_to_end(key)
                    result[i] = hit.tolist()
                    self.cache_hits += 1
                else:
                    missing.append(i)
                    self.cache_misses += 1
        if missing:
            # De-duplicate identical texts inside one batch.
            uniq: dict[str, int] = {}
            order: list[int] = []
            for i in missing:
                if keys[i] not in uniq:
                    uniq[keys[i]] = len(order)
                    order.append(i)
            fresh = self._embed_uncached([texts[i] for i in order])
            with self._cache_lock:
                for j, i in enumerate(order):
                    self._cache[keys[i]] = array("d", fresh[j])
                    self._cache.move_to_end(keys[i])
                while len(self._cache) > self._cache_size:
                    self._cache.popitem(last=False)
            for i in missing:
                result[i] = list(fresh[uniq[keys[i]]])
        return [r for r in result if r is not None]

    def _cache_key(self, text: str) -> str:
        return hashlib.sha256((text or "").encode("utf-8")).hexdigest()

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def cache_stats(self) -> dict[str, int]:
        with self._cache_lock:
            return {
                "size": len(self._cache),
                "max": self._cache_size,
                "hits": self.cache_hits,
                "misses": self.cache_misses,
            }

    def warm_up(self) -> bool:
        """Load the model once (Phase 11.0 pre-warm). Fail-open; never caches the probe."""
        try:
            self._embed_uncached(["centralbrain warm-up"])
            return True
        except Exception as exc:  # noqa: BLE001 - warm-up must never break startup
            logger.warning("embedding warm-up failed: %s", type(exc).__name__)
            return False

    def _embed_uncached(self, texts: list[str]) -> list[list[float]]:
        provider = self._get_provider()
        vectors = provider.embed_documents(list(texts))
        if len(vectors) != len(texts):
            raise RuntimeError(
                f"Embedding provider returned {len(vectors)} vectors for {len(texts)} texts"
            )
        for i, vec in enumerate(vectors):
            if len(vec) != self.dimension:
                raise ValueError(
                    f"Embedding dimension mismatch: model produced {len(vec)}, "
                    f"expected MEMORY_EMBEDDING_DIMENSION={self.dimension} "
                    f"(text index {i}, model={self.model_name!r})"
                )
        return vectors

    def hash_content(self, text: str) -> str:
        return content_hash(text)


def warm_embedding_service() -> None:
    """Load the configured embedding model so the first search is not cold."""
    get_embedding_service().embed("warmup")


def get_embedding_service() -> EmbeddingService:
    """Process-wide singleton (loads model once)."""
    global _singleton
    with _lock:
        if _singleton is None:
            _singleton = EmbeddingService()
        return _singleton


def set_embedding_service(service: EmbeddingService | None) -> None:
    """Override singleton (tests). Pass None to clear."""
    global _singleton
    with _lock:
        _singleton = service


def hybrid_weights() -> dict[str, float]:
    def _f(name: str, default: float) -> float:
        raw = os.environ.get(name)
        if raw is None or raw.strip() == "":
            return default
        return float(raw)

    return {
        "keyword": _f("MEMORY_KEYWORD_WEIGHT", 0.35),
        "semantic": _f("MEMORY_SEMANTIC_WEIGHT", 0.40),
        "importance": _f("MEMORY_IMPORTANCE_WEIGHT", 0.10),
        "confidence": _f("MEMORY_CONFIDENCE_WEIGHT", 0.05),
        "recency": _f("MEMORY_RECENCY_WEIGHT", 0.10),
    }
