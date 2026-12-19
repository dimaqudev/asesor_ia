"""Embedder: backend selection by model name, and the OpenAI backend against a mocked API (no network, no key)."""
from __future__ import annotations

import json
import zlib

import httpx
import numpy as np
import pytest
import respx

from common import embeddings
from common import settings as settings_mod
from common.emb_cache import EmbeddingCache
from common.embeddings import Embedder, EmbeddingError, LocalEmbedder, OpenAIEmbedder, parse_model_name

URL = "https://api.openai.com/v1/embeddings"
FAKE_KEY = "sk-test-not-a-real-key-123456"


@pytest.fixture(autouse=True)
def _fake_key_and_no_sleep(tmp_path, monkeypatch):
    env = tmp_path / "test.env"
    env.write_text(f"OPENAI_API_KEY={FAKE_KEY}\n", encoding="utf-8")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ASESORIA_ENV_FILE", str(env))
    settings_mod.get_settings.cache_clear()
    sleeps: list[float] = []
    monkeypatch.setattr(embeddings, "_sleep", sleeps.append)
    yield sleeps
    settings_mod.get_settings.cache_clear()


@pytest.fixture
def cache(tmp_path):
    c = EmbeddingCache(tmp_path / "emb_cache.sqlite")
    yield c
    c.close()


@pytest.fixture
def api():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router.post(URL)


def _vec(text: str, dims: int) -> list[float]:
    """Deterministic, text-dependent, non-normalised vector, so order mix-ups are detectable."""
    rng = np.random.default_rng(zlib.crc32(text.encode()))
    return (rng.normal(size=dims) * 3).tolist()


def _reply(request: httpx.Request, dims: int = 8, tokens_per_input: int = 2, nan: bool = False,
           shuffle: bool = True) -> httpx.Response:
    body = json.loads(request.content)
    data = [{"object": "embedding", "index": i, "embedding": _vec(t, body.get("dimensions", dims))}
            for i, t in enumerate(body["input"])]
    if nan:
        data[0]["embedding"][0] = float("nan")
    if shuffle:
        data.reverse()          # the API may return items in any order; `index` is authoritative
    n_tok = tokens_per_input * len(body["input"])
    payload = {"object": "list", "model": body["model"], "data": data,
               "usage": {"prompt_tokens": n_tok, "total_tokens": n_tok}}
    return httpx.Response(200, headers={"content-type": "application/json"}, content=json.dumps(payload))


def _expected(texts: list[str], dims: int = 8) -> np.ndarray:
    v = np.array([_vec(t, dims) for t in texts], dtype=np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


# --- backend selection -------------------------------------------------------------------------------------

@pytest.mark.parametrize("name, expected", [
    ("openai:text-embedding-3-small", ("openai", "text-embedding-3-small", None)),
    ("openai:text-embedding-3-large@1024", ("openai", "text-embedding-3-large", 1024)),
    ("local:intfloat/multilingual-e5-large", ("local", "intfloat/multilingual-e5-large", None)),
    ("intfloat/multilingual-e5-large", ("local", "intfloat/multilingual-e5-large", None)),
])
def test_parse_model_name(name, expected):
    assert parse_model_name(name) == expected


@pytest.mark.parametrize("bad", ["openai:", "openai:m@", "openai:m@abc", "openai:m@0"])
def test_parse_model_name_rejects_malformed(bad):
    with pytest.raises(ValueError):
        parse_model_name(bad)


class _FakeFastembed:
    def __init__(self):
        self.seen: list[str] = []

    def embed(self, texts, batch_size=32):
        self.seen.extend(texts)
        for t in texts:
            yield np.array([len(t), 1.0, 2.0], dtype=np.float32)


@pytest.mark.parametrize("name", ["intfloat/multilingual-e5-large", "local:intfloat/multilingual-e5-large"])
def test_unprefixed_and_local_names_use_fastembed_with_prefixes(name, monkeypatch):
    fake = _FakeFastembed()
    loaded: list[str] = []
    monkeypatch.setattr(embeddings, "_model", lambda m: loaded.append(m) or fake)
    emb = Embedder(name)
    assert isinstance(emb.backend, LocalEmbedder) and emb.model_name == name
    assert (emb.q_prefix, emb.p_prefix) == ("query: ", "passage: ")
    assert loaded == []                                  # selecting the backend loads no model
    out = emb.embed_passages(["hola"])
    emb.embed_queries(["chau"])
    assert loaded == ["intfloat/multilingual-e5-large"] * 2
    assert fake.seen == ["passage: hola", "query: chau"]
    assert out.dtype == np.float32 and np.allclose(np.linalg.norm(out, axis=1), 1)
    assert emb.stats == {"provider": "local", "model": "intfloat/multilingual-e5-large", "dims": 3, "tokens": 0,
                         "api_calls": 0, "cache_hits": 0, "usd_estimate": 0.0}


def test_openai_name_selects_openai_backend_without_network(cache, api):
    emb = Embedder("openai:text-embedding-3-small", cache=cache)
    assert isinstance(emb.backend, OpenAIEmbedder)
    assert (emb.q_prefix, emb.p_prefix) == ("", "")
    assert api.call_count == 0


# --- OpenAI backend ----------------------------------------------------------------------------------------

def test_batches_of_128_preserve_order_and_normalise(cache, api):
    api.side_effect = _reply
    texts = [f"texto {i}" for i in range(300)]
    out = Embedder("openai:text-embedding-3-small", cache=cache).embed_passages(texts)
    sizes = [len(json.loads(c.request.content)["input"]) for c in api.calls]
    assert sizes == [128, 128, 44]
    assert out.shape == (300, 8) and out.dtype == np.float32
    assert np.allclose(np.linalg.norm(out, axis=1), 1, atol=1e-6)
    assert np.allclose(out, _expected(texts), atol=1e-6)
    body = json.loads(api.calls[0].request.content)
    assert body["model"] == "text-embedding-3-small" and "dimensions" not in body
    assert api.calls[0].request.headers["authorization"] == f"Bearer {FAKE_KEY}"


def test_dims_suffix_is_sent_as_dimensions(cache, api):
    api.side_effect = _reply
    out = Embedder("openai:text-embedding-3-large@16", cache=cache).embed_queries(["a", "b"])
    body = json.loads(api.calls.last.request.content)
    assert body["model"] == "text-embedding-3-large" and body["dimensions"] == 16
    assert out.shape == (2, 16)


def test_429_then_ok_retries_with_backoff(cache, api, _fake_key_and_no_sleep):
    api.side_effect = [httpx.Response(429, json={"error": {"message": "slow down"}}),
                       httpx.Response(503, json={"error": {"message": "busy"}}),
                       httpx.TimeoutException("timed out"),
                       _reply]
    emb = Embedder("openai:text-embedding-3-small", cache=cache)
    out = emb.embed_passages(["x", "y"])
    assert api.call_count == 4
    assert _fake_key_and_no_sleep == [1.0, 2.0, 4.0]
    assert np.allclose(out, _expected(["x", "y"]), atol=1e-6)
    assert emb.stats["api_calls"] == 1


def test_gives_up_after_5_attempts(cache, api, _fake_key_and_no_sleep):
    api.side_effect = [httpx.Response(500, json={"error": {"message": "boom"}})] * 10
    with pytest.raises(EmbeddingError, match="after 5 attempts"):
        Embedder("openai:text-embedding-3-small", cache=cache).embed_passages(["x"])
    assert api.call_count == 5
    assert _fake_key_and_no_sleep == [1.0, 2.0, 4.0, 8.0]


def test_401_raises_clear_error_without_leaking_key(cache, api):
    api.return_value = httpx.Response(401, json={"error": {
        "message": f"Incorrect API key provided: {FAKE_KEY}", "type": "invalid_request_error",
        "code": "invalid_api_key"}})
    with pytest.raises(EmbeddingError) as exc:
        Embedder("openai:text-embedding-3-small", cache=cache).embed_passages(["x"])
    assert "OPENAI_API_KEY" in str(exc.value)
    assert FAKE_KEY not in str(exc.value) and exc.value.__cause__ is None and exc.value.__suppress_context__
    assert api.call_count == 1                            # auth errors are not retried


def test_other_4xx_is_not_retried(cache, api):
    api.return_value = httpx.Response(400, json={"error": {"message": "input too long"}})
    with pytest.raises(EmbeddingError, match="400"):
        Embedder("openai:text-embedding-3-small", cache=cache).embed_passages(["x"])
    assert api.call_count == 1


def test_missing_key_names_the_variable(tmp_path, monkeypatch, cache, api):
    monkeypatch.setenv("ASESORIA_ENV_FILE", str(tmp_path / "none.env"))
    settings_mod.get_settings.cache_clear()
    with pytest.raises(settings_mod.MissingSetting, match="OPENAI_API_KEY"):
        Embedder("openai:text-embedding-3-small", cache=cache).embed_passages(["x"])
    assert api.call_count == 0


def test_cache_hit_makes_no_http_call_and_survives_reopen(tmp_path, api):
    api.side_effect = _reply
    path = tmp_path / "c.sqlite"
    first_cache = EmbeddingCache(path)
    first = Embedder("openai:text-embedding-3-small", cache=first_cache).embed_passages(["a", "b"])
    first_cache.close()
    assert api.call_count == 1

    reopened = EmbeddingCache(path)
    emb = Embedder("openai:text-embedding-3-small", cache=reopened)
    again = emb.embed_passages(["b", "a"])
    reopened.close()
    assert api.call_count == 1                            # zero new HTTP calls
    assert np.array_equal(again, first[::-1])
    assert emb.stats["cache_hits"] == 2 and emb.stats["api_calls"] == 0 and emb.stats["tokens"] == 0


def test_only_missing_texts_are_sent_and_order_is_kept(cache, api):
    api.side_effect = _reply
    emb = Embedder("openai:text-embedding-3-small", cache=cache)
    emb.embed_passages(["a", "c"])
    out = emb.embed_passages(["a", "b", "c", "b"])
    assert json.loads(api.calls.last.request.content)["input"] == ["b"]   # duplicates are paid once
    assert np.allclose(out, _expected(["a", "b", "c", "b"]), atol=1e-6)
    assert emb.stats["cache_hits"] == 2


def test_cache_key_includes_model_and_dims(cache, api):
    api.side_effect = _reply
    Embedder("openai:text-embedding-3-large@16", cache=cache).embed_passages(["a"])
    Embedder("openai:text-embedding-3-large@32", cache=cache).embed_passages(["a"])
    Embedder("openai:text-embedding-3-small", cache=cache).embed_passages(["a"])
    assert api.call_count == 3 and len(cache) == 3


def test_nan_in_response_raises_and_is_not_cached(cache, api):
    api.side_effect = lambda req: _reply(req, nan=True)
    with pytest.raises(EmbeddingError, match="NaN"):
        Embedder("openai:text-embedding-3-small", cache=cache).embed_passages(["a", "b"])
    assert len(cache) == 0


def test_wrong_vector_count_raises(cache, api):
    def short(req):
        resp = json.loads(_reply(req).content)
        resp["data"] = resp["data"][:1]
        return httpx.Response(200, json=resp)
    api.side_effect = short
    with pytest.raises(EmbeddingError, match="sent 2 inputs, got 1"):
        Embedder("openai:text-embedding-3-small", cache=cache).embed_passages(["a", "b"])


def test_dimension_change_between_batches_raises(cache, api):
    dims = iter([8, 9])
    api.side_effect = lambda req: _reply(req, dims=next(dims))
    with pytest.raises(EmbeddingError, match="expected 8"):
        Embedder("openai:text-embedding-3-small", cache=cache).embed_passages([str(i) for i in range(200)])


def test_stats_count_tokens_calls_and_cost(cache, api):
    api.side_effect = lambda req: _reply(req, tokens_per_input=5000)
    emb = Embedder("openai:text-embedding-3-small", cache=cache)
    emb.embed_passages([f"t{i}" for i in range(130)])       # 2 calls, 650_000 tokens
    emb.embed_queries(["t0"])                                # cache hit
    assert emb.stats == {"provider": "openai", "model": "text-embedding-3-small", "dims": 8, "tokens": 650_000,
                         "api_calls": 2, "cache_hits": 1, "usd_estimate": pytest.approx(0.013)}
    large = Embedder("openai:text-embedding-3-large", cache=cache)
    large.embed_passages(["only one"])
    assert large.stats["usd_estimate"] == pytest.approx(5000 * 0.13 / 1e6)


def test_empty_input_makes_no_call(cache, api):
    out = Embedder("openai:text-embedding-3-large@16", cache=cache).embed_passages([])
    assert out.shape == (0, 16) and api.call_count == 0


# ------------------------------------------------------------------ Gemini (OpenAI-compatible endpoint)
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/embeddings"


@pytest.fixture
def gemini_api(tmp_path, monkeypatch):
    env = tmp_path / "gemini.env"
    env.write_text(f"LLM_GEMINI_API_KEY={FAKE_KEY}\n", encoding="utf-8")     # alternative name of GEMINI_API_KEY
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("ASESORIA_ENV_FILE", str(env))
    settings_mod.get_settings.cache_clear()
    with respx.mock(assert_all_mocked=True) as router:
        yield router.post(GEMINI_URL)


def _gemini_reply(request: httpx.Request) -> httpx.Response:
    """As the real endpoint answers: no `usage`, and `index` missing on the first item."""
    body = json.loads(_reply(request, shuffle=False).content)
    del body["usage"], body["data"][0]["index"]
    return httpx.Response(200, headers={"content-type": "application/json"}, content=json.dumps(body))


def test_gemini_uses_prefixes_and_estimates_cost(gemini_api, cache):
    gemini_api.mock(side_effect=_gemini_reply)
    emb = Embedder("gemini:gemini-embedding-2@16", cache=cache)
    out = emb.embed_passages(["a" * 400, "b" * 400])
    sent = json.loads(gemini_api.calls[0].request.content)
    assert sent["input"] == ["title: none | text: " + "a" * 400, "title: none | text: " + "b" * 400]
    assert sent["dimensions"] == 16 and sent["model"] == "gemini-embedding-2"
    assert np.allclose(out, _expected(sent["input"], 16), atol=1e-5)           # order kept without the first index
    assert emb.stats["provider"] == "gemini" and emb.stats["tokens_estimated"] is True
    assert emb.stats["tokens"] == 210 and emb.stats["usd_estimate"] == pytest.approx(210 * 0.20 / 1e6)

    emb.embed_queries(["riesgo"])
    assert json.loads(gemini_api.calls[1].request.content)["input"] == ["task: search result | query: riesgo"]


def test_gemini_401_names_its_own_variable_without_the_key(gemini_api, cache):
    gemini_api.mock(return_value=httpx.Response(401, json={"error": {"message": f"bad key {FAKE_KEY}"}}))
    with pytest.raises(EmbeddingError, match="GEMINI_API_KEY") as err:
        Embedder("gemini:gemini-embedding-2", cache=cache).embed_passages(["x"])
    assert FAKE_KEY not in str(err.value)
