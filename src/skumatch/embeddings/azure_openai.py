"""Azure OpenAI embeddings (benchmark provider, see docs/adr/004-embedding-provider.md).

Keyless by default: an Entra ID token from ``azure-identity`` (Azure CLI login locally, managed
identity in Azure). ``AZURE_OPENAI_API_KEY`` is honoured only for resources with local auth on.
Token usage is accumulated so the benchmark can report cost per 1,000 invoice lines.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
import numpy as np
import numpy.typing as npt

API_VERSION = "2024-10-21"
_SCOPE = "https://cognitiveservices.azure.com/.default"
# USD per 1M input tokens (text-embedding-3-small, Azure list price, Nov 2026).
PRICE_PER_MTOK = {"text-embedding-3-small": 0.02, "text-embedding-3-large": 0.13}


@dataclass(slots=True)
class Usage:
    requests: int = 0
    tokens: int = 0
    latencies_ms: list[float] = field(default_factory=list)


def _entra_token_provider() -> Callable[[], str]:
    from azure.identity import DefaultAzureCredential

    credential = DefaultAzureCredential(exclude_interactive_browser_credential=True)
    cache: dict[str, tuple[str, float]] = {}

    def provider() -> str:
        token, expires = cache.get("t", ("", 0.0))
        if time.time() > expires - 300:
            access = credential.get_token(_SCOPE)
            token, expires = access.token, float(access.expires_on)
            cache["t"] = (token, expires)
        return token

    return provider


class AzureOpenAIEmbedder:
    def __init__(
        self,
        endpoint: str,
        deployment: str = "text-embedding-3-small",
        *,
        dim: int = 1536,
        api_key: str | None = None,
        token_provider: Callable[[], str] | None = None,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 5,
    ) -> None:
        self._url = (
            f"{endpoint.rstrip('/')}/openai/deployments/{deployment}/embeddings"
            f"?api-version={API_VERSION}"
        )
        self.deployment = deployment
        self.dim = dim
        self._api_key = api_key if api_key is not None else os.environ.get("AZURE_OPENAI_API_KEY")
        self._token_provider = token_provider
        if self._api_key is None and self._token_provider is None:
            self._token_provider = _entra_token_provider()
        self._client = httpx.Client(timeout=60, transport=transport)
        self._max_retries = max_retries
        self.usage = Usage()

    @property
    def name(self) -> str:
        return f"azure-openai/{self.deployment}"

    def cost_usd(self) -> float:
        return self.usage.tokens / 1_000_000 * PRICE_PER_MTOK.get(self.deployment, 0.02)

    def _headers(self) -> dict[str, str]:
        if self._api_key:
            return {"api-key": self._api_key}
        assert self._token_provider is not None
        return {"Authorization": f"Bearer {self._token_provider()}"}

    def _post(self, texts: list[str]) -> npt.NDArray[np.float32]:
        body: dict[str, object] = {"input": texts}
        if self.dim != 1536:
            body["dimensions"] = self.dim
        for attempt in range(self._max_retries):
            t0 = time.perf_counter()
            resp = self._client.post(self._url, json=body, headers=self._headers())
            if resp.status_code == 429 or resp.status_code >= 500:
                retry_after = float(resp.headers.get("retry-after", 2 ** (attempt + 1)))
                time.sleep(min(retry_after, 30))
                continue
            resp.raise_for_status()
            self.usage.latencies_ms.append((time.perf_counter() - t0) * 1000)
            payload = resp.json()
            self.usage.requests += 1
            self.usage.tokens += int(payload.get("usage", {}).get("prompt_tokens", 0))
            rows = sorted(payload["data"], key=lambda d: d["index"])
            matrix = np.asarray([r["embedding"] for r in rows], dtype=np.float32)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            normalised: npt.NDArray[np.float32] = matrix / np.clip(norms, 1e-12, None)
            return normalised
        raise RuntimeError(f"Azure OpenAI embeddings failed after {self._max_retries} retries")

    def embed(self, texts: list[str], batch_size: int = 256) -> npt.NDArray[np.float32]:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        prepared = [t or " " for t in texts]  # callers pass normalize_for_embedding() output
        parts = [
            self._post(prepared[i : i + batch_size]) for i in range(0, len(prepared), batch_size)
        ]
        return np.vstack(parts)

    def embed_one(self, text: str) -> npt.NDArray[np.float32]:
        row: npt.NDArray[np.float32] = self.embed([text])[0]
        return row
