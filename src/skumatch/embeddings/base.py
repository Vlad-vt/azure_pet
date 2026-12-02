"""Embedding provider contract shared by the CPU ONNX model and Azure OpenAI."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

import numpy as np
import numpy.typing as npt


@runtime_checkable
class Embedder(Protocol):
    """Returns L2-normalised float32 vectors (cosine distance == 1 - dot product)."""

    dim: int

    @property
    def name(self) -> str: ...

    def embed(self, texts: list[str], batch_size: int = 64) -> npt.NDArray[np.float32]: ...

    def embed_one(self, text: str) -> npt.NDArray[np.float32]: ...
