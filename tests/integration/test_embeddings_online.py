"""Contract with the real OpenAI embeddings API (paid, a few cents at most). Run by hand: pytest -m online.

Uses a throwaway cache so the API is really called; skipped when OPENAI_API_KEY is not configured.
"""
from __future__ import annotations

import numpy as np
import pytest

from common.emb_cache import EmbeddingCache
from common.embeddings import Embedder
from common.settings import get_settings

pytestmark = [
    pytest.mark.online,
    pytest.mark.skipif(not get_settings().openai_api_key, reason="OPENAI_API_KEY is not configured"),
]


@pytest.fixture
def embedder(tmp_path):
    cache = EmbeddingCache(tmp_path / "emb_cache.sqlite")
    yield Embedder("openai:text-embedding-3-small", cache=cache)
    cache.close()


def test_contract_dimension_norm_and_stability(embedder):
    out = embedder.embed_passages(["riesgo cambiario", "riesgo cambiario"])
    assert out.shape == (2, 1536) and out.dtype == np.float32
    assert np.allclose(np.linalg.norm(out, axis=1), 1, atol=1e-3)
    assert float(out[0] @ out[1]) >= 0.999
    assert embedder.stats["api_calls"] == 1 and embedder.stats["tokens"] > 0


def test_multilingual_sanity(embedder):
    q, fx, iphone = embedder.embed_queries(["riesgo cambiario", "foreign exchange risk", "iPhone sales"])
    assert float(q @ fx) > float(q @ iphone)
