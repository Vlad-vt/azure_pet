from __future__ import annotations

import json

import httpx
import numpy as np
import pytest

from skumatch.embeddings import Embedder
from skumatch.embeddings.azure_openai import AzureOpenAIEmbedder


def _handler(calls: list[httpx.Request], fail_first: int = 0) -> httpx.MockTransport:
    state = {"n": 0}

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        state["n"] += 1
        if state["n"] <= fail_first:
            return httpx.Response(429, headers={"retry-after": "0"})
        texts = json.loads(request.content)["input"]
        data = [
            {"index": i, "embedding": [float(len(t)), 1.0] + [0.0] * 1534}
            for i, t in enumerate(texts)
        ]
        return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 3 * len(texts)}})

    return httpx.MockTransport(handle)


def test_batches_normalises_and_tracks_usage() -> None:
    calls: list[httpx.Request] = []
    emb = AzureOpenAIEmbedder(
        "https://x.openai.azure.com/", token_provider=lambda: "tok", transport=_handler(calls)
    )
    vecs = emb.embed(["a", "bbb", "cc"], batch_size=2)
    assert vecs.shape == (3, 1536)
    assert np.allclose(np.linalg.norm(vecs, axis=1), 1.0)
    assert len(calls) == 2
    assert calls[0].headers["authorization"] == "Bearer tok"
    assert "/openai/deployments/text-embedding-3-small/embeddings" in str(calls[0].url)
    assert emb.usage.tokens == 9 and emb.usage.requests == 2
    assert emb.cost_usd() == pytest.approx(9 / 1_000_000 * 0.02)
    assert isinstance(emb, Embedder)


def test_retries_on_429_and_api_key_header() -> None:
    calls: list[httpx.Request] = []
    emb = AzureOpenAIEmbedder(
        "https://x.openai.azure.com", api_key="k", transport=_handler(calls, fail_first=2)
    )
    assert emb.embed_one("milch").shape == (1536,)
    assert len(calls) == 3
    assert calls[-1].headers["api-key"] == "k"


def test_gives_up_after_retries() -> None:
    emb = AzureOpenAIEmbedder(
        "https://x", api_key="k", transport=_handler([], fail_first=99), max_retries=2
    )
    with pytest.raises(RuntimeError):
        emb.embed(["x"])


def test_empty_input() -> None:
    emb = AzureOpenAIEmbedder("https://x", api_key="k", transport=_handler([]))
    assert emb.embed([]).shape == (0, 1536)
