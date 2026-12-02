"""Formal embedding provider interface.

Implementations live in `central_brain.embeddings.service` and are re-exported
here so callers can depend on a stable provider contract.
"""

from __future__ import annotations

from central_brain.embeddings.service import (
    EmbeddingProvider as EmbeddingProvider,
)
from central_brain.embeddings.service import (
    FakeEmbeddingProvider as FakeEmbeddingProvider,
)
from central_brain.embeddings.service import (
    FastEmbedProvider as FastEmbedProvider,
)
from central_brain.embeddings.service import (
    OllamaEmbeddingProvider as OllamaEmbeddingProvider,
)

__all__ = [
    "EmbeddingProvider",
    "FakeEmbeddingProvider",
    "FastEmbedProvider",
    "OllamaEmbeddingProvider",
]
