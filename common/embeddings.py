"""Embedding wrapper shared by ingestion (passages) and retrieval (queries).

Both sides must encode with the same model and the same prefix convention; the index manifest records the
model name and retrieval builds its encoder from that record, so a mismatch cannot happen silently.

The model name picks the backend:
  "openai:<model>[@<dims>]"   OpenAI embeddings API (e.g. "openai:text-embedding-3-large@1024"). Paid, so every
                              vector goes through a disk cache (common/emb_cache.py) and usage is counted in
                              `stats` for the index manifest.
  "gemini:<model>[@<dims>]"   same client and cache against Gemini's OpenAI-compatible endpoint (e.g.
                              "gemini:gemini-embedding-2@1536"). It reports no token usage, so tokens and cost are
                              estimated from the text length and `stats["tokens_estimated"]` is True.
  "local:<model>" or no prefix  fastembed (ONNX, CPU): no API key, deterministic, zero marginal cost. Configs
                              written before the prefix existed (EXP-001, EXP-002) have no prefix and keep
                              exactly their old behaviour.
All backends return float32, L2-normalised arrays of shape (n, dims).
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from common.emb_cache import EmbeddingCache, text_key
from common.settings import get_settings

# Asymmetric models expect different prefixes for queries and passages.
PREFIXES = {
    "intfloat/multilingual-e5-large": ("query: ", "passage: "),
    "BAAI/bge-small-en-v1.5": ("Represent this sentence for searching relevant passages: ", ""),
    "BAAI/bge-base-en-v1.5": ("Represent this sentence for searching relevant passages: ", ""),
    "nomic-ai/nomic-embed-text-v1.5": ("search_query: ", "search_document: "),
    "google/embeddinggemma-300m": ("task: search result | query: ", "title: none | text: "),
    # takes no task_type parameter: the task goes in the text (ai.google.dev/gemini-api/docs/embeddings)
    "gemini-embedding-2": ("task: search result | query: ", "title: none | text: "),
    "Qwen/Qwen3-Embedding-0.6B-Q": ("Instruct: Given a question about investments, retrieve passages that "
                                    "answer it\nQuery: ", ""),
}

# USD per 1M input tokens (list prices); a model missing here gets usd_estimate=None, not a guess.
PRICES_USD_PER_1M = {"text-embedding-3-small": 0.02, "text-embedding-3-large": 0.13, "gemini-embedding-2": 0.20}

OPENAI_BATCH = 128       # inputs per request, unless the provider allows fewer


@dataclass(frozen=True)
class ApiProvider:
    """A provider that speaks the OpenAI embeddings protocol."""
    label: str
    key_field: str           # field of common.settings.Settings
    max_batch: int           # most inputs the provider accepts per request
    base_url: str | None = None


API_PROVIDERS = {
    "openai": ApiProvider("OpenAI", "openai_api_key", max_batch=2048),
    "gemini": ApiProvider("Gemini", "gemini_api_key", max_batch=100,
                          base_url="https://generativelanguage.googleapis.com/v1beta/openai/"),
}
CHARS_PER_TOKEN = 4      # rough estimate, only for providers that do not report usage
MAX_ATTEMPTS = 5         # per request, first try included
TIMEOUT_S = 60.0
BACKOFF_BASE_S = 1.0     # waits 1, 2, 4, 8 s between the 5 attempts
BACKOFF_MAX_S = 30.0
_sleep = time.sleep      # module attribute so tests replace it and run without waiting


class EmbeddingError(RuntimeError):
    """The embedding backend failed or returned something unusable."""


def parse_model_name(name: str) -> tuple[str, str, int | None]:
    """Split a model name: 'openai:m@256' -> ('openai', 'm', 256); 'local:m' and 'm' -> ('local', 'm', None)."""
    provider, colon, rest = name.partition(":")
    if colon and provider in API_PROVIDERS:
        model, sep, dims = rest.partition("@")
        if not model or (sep and not (dims.isdigit() and int(dims) > 0)):
            raise ValueError(f"invalid embedding model {name!r}; expected '{provider}:<model>[@<dims>]'")
        return provider, model, int(dims) if sep else None
    return "local", name.removeprefix("local:"), None


def _new_stats(provider: str, model: str, dims: int | None) -> dict:
    return {"provider": provider, "model": model, "dims": dims, "tokens": 0, "api_calls": 0, "cache_hits": 0,
            "usd_estimate": 0.0 if provider == "local" else _usd(model, 0)}


def _usd(model: str, tokens: int) -> float | None:
    price = PRICES_USD_PER_1M.get(model)
    return None if price is None else round(tokens * price / 1_000_000, 6)


def _normalise(vecs: np.ndarray) -> np.ndarray:
    return vecs / np.clip(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-12, None)


@lru_cache(maxsize=4)
def _model(name: str):
    from fastembed import TextEmbedding
    threads = get_settings().embed_threads or os.cpu_count() or 4
    return TextEmbedding(model_name=name, threads=threads)


class LocalEmbedder:
    def __init__(self, model: str):
        self.model = model
        self.stats = _new_stats("local", model, None)

    def embed(self, texts: list[str], batch_size: int = 32) -> np.ndarray:
        vecs = np.array(list(_model(self.model).embed(texts, batch_size=batch_size)), dtype=np.float32)
        if vecs.ndim == 2:
            self.stats["dims"] = int(vecs.shape[1])
        return _normalise(vecs)


class OpenAIEmbedder:
    """Embeddings from OpenAI, or a provider with the same protocol (API_PROVIDERS), with batching, retries, output
    validation and a disk cache.

    The API key is read (via settings) only when a request is actually needed, so a fully cached rebuild or
    query works without one. The SDK's own retries are disabled: our loop below is the single, testable policy.
    """

    def __init__(self, model: str, dims: int | None = None, cache: EmbeddingCache | None = None,
                 provider: str = "openai"):
        self.model = model
        self.dims = dims
        self.provider = API_PROVIDERS[provider]
        self.stats = _new_stats(provider, model, dims)
        self._cache = cache
        self._client = None

    def _get_client(self):
        if self._client is None:
            import httpx
            import openai
            key = get_settings().require(self.provider.key_field)
            # A classic httpx client (supported by the SDK) instead of its bundled httpx2: `respx` patches httpx,
            # so unit tests intercept the very code path production runs.
            self._client = openai.OpenAI(api_key=key, base_url=self.provider.base_url, max_retries=0,
                                         timeout=TIMEOUT_S, http_client=httpx.Client(timeout=TIMEOUT_S))
        return self._client

    def _get_cache(self) -> EmbeddingCache:
        if self._cache is None:
            self._cache = EmbeddingCache()
        return self._cache

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dims or 0), dtype=np.float32)
        cache, cache_dims = self._get_cache(), self.dims or 0
        keys = [text_key(t) for t in texts]
        vectors = cache.get_many(self.model, cache_dims, keys)
        self.stats["cache_hits"] += sum(k in vectors for k in keys)

        missing = {k: t for k, t in zip(keys, texts, strict=True) if k not in vectors}  # dedupes repeated texts
        pending = list(missing.items())
        size = min(OPENAI_BATCH, self.provider.max_batch)
        for i in range(0, len(pending), size):
            batch = pending[i:i + size]
            fresh = dict(zip([k for k, _ in batch], self._request([t for _, t in batch]), strict=True))
            cache.put_many(self.model, cache_dims, fresh)   # per batch: a later failure keeps what was paid for
            vectors.update(fresh)

        out = [vectors[k] for k in keys]
        for v in out:
            self._check_dim(len(v))
        return np.stack(out).astype(np.float32, copy=False)

    def _check_dim(self, dim: int) -> None:
        expected = self.stats["dims"]
        if expected is None:
            self.stats["dims"] = dim
        elif dim != expected:
            raise EmbeddingError(f"{self.model}: got a {dim}-dim vector, expected {expected}")

    def _request(self, batch: list[str]) -> np.ndarray:
        import openai
        kwargs: dict = {"model": self.model, "input": batch, "encoding_format": "float"}
        if self.dims:
            kwargs["dimensions"] = self.dims
        client, label = self._get_client(), self.provider.label
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = client.embeddings.create(**kwargs)
                break
            except openai.AuthenticationError:
                # `from None`: the SDK error text may echo part of the key; it must not reach logs.
                raise EmbeddingError(f"{label} rejected the API key (401): check "
                                     f"{self.provider.key_field.upper()} in .env") from None
            except (openai.APIConnectionError, openai.APIStatusError) as err:   # timeouts are connection errors
                status = getattr(err, "status_code", None)
                retryable = status is None or status in (408, 429) or status >= 500
                if not retryable:
                    raise EmbeddingError(f"{label} embeddings request failed ({status}): {err.message}") from None
                if attempt == MAX_ATTEMPTS:
                    raise EmbeddingError(f"{label} embeddings failed after {MAX_ATTEMPTS} attempts "
                                         f"({type(err).__name__}, status={status})") from err
                _sleep(min(BACKOFF_BASE_S * 2 ** (attempt - 1), BACKOFF_MAX_S))

        self.stats["api_calls"] += 1
        if resp.usage:
            self.stats["tokens"] += resp.usage.prompt_tokens
        else:
            self.stats["tokens"] += sum(len(t) for t in batch) // CHARS_PER_TOKEN
            self.stats["tokens_estimated"] = True
        self.stats["usd_estimate"] = _usd(self.model, self.stats["tokens"])
        return self._validate(resp.data, len(batch))

    def _validate(self, data, n: int) -> np.ndarray:
        def index(d) -> int:
            return getattr(d, "index", None) or 0     # Gemini omits `index` when it is 0

        items = sorted(data, key=index)
        if len(items) != n or [index(d) for d in items] != list(range(n)):
            raise EmbeddingError(f"{self.model}: sent {n} inputs, got {len(items)} vectors")
        dims = {len(d.embedding) for d in items}
        if len(dims) != 1:
            raise EmbeddingError(f"{self.model}: vectors of mixed dimensions {sorted(dims)} in one response")
        if self.dims and dims != {self.dims}:
            raise EmbeddingError(f"{self.model}: asked for {self.dims} dimensions, got {dims.pop()}")
        vecs = np.array([d.embedding for d in items], dtype=np.float32)
        if not np.isfinite(vecs).all():
            raise EmbeddingError(f"{self.model}: response contains NaN or infinite values")
        return _normalise(vecs)


class Embedder:
    """Facade used by ingestion and retrieval; `model_name` is the string recorded in the index manifest."""

    def __init__(self, model_name: str, cache: EmbeddingCache | None = None):
        self.model_name = model_name
        provider, model, dims = parse_model_name(model_name)
        self.backend: LocalEmbedder | OpenAIEmbedder = (
            OpenAIEmbedder(model, dims, cache, provider) if provider in API_PROVIDERS else LocalEmbedder(model))
        self.q_prefix, self.p_prefix = PREFIXES.get(model, ("", ""))

    @property
    def stats(self) -> dict:
        """provider, model, dims, tokens, api_calls, cache_hits, usd_estimate (cumulative for this instance)."""
        return dict(self.backend.stats)

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        return self.backend.embed([self.p_prefix + t for t in texts])

    def embed_queries(self, texts: list[str]) -> np.ndarray:
        return self.backend.embed([self.q_prefix + t for t in texts])
