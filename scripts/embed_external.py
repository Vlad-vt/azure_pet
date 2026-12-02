"""Embed the catalog with Azure OpenAI and store the vectors in ``sku_embeddings``.

Keyless (Entra ID via Azure CLI login). Requires ``SKUMATCH_AOAI_ENDPOINT``. Vectors are cached
in ``data/raw/`` (git-ignored) so re-runs cost nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import numpy as np

from skumatch.config import get_settings
from skumatch.db.session import build_engine
from skumatch.embeddings.azure_openai import AzureOpenAIEmbedder
from skumatch.ingest import load_catalog_rows, sku_embedding_text, upsert_external_embeddings


async def run(catalog: Path, cache_dir: Path) -> None:
    settings = get_settings()
    if not settings.aoai_endpoint:
        raise SystemExit("set SKUMATCH_AOAI_ENDPOINT")
    model = settings.aoai_embedding_deployment
    rows = load_catalog_rows(catalog)
    ids = [int(r["sku_id"]) for r in rows]
    cache = cache_dir / f"catalog_{model}.npy"
    stats: dict[str, float] = {}
    if cache.exists():
        vectors = np.load(cache)
    else:
        embedder = AzureOpenAIEmbedder(settings.aoai_endpoint, model)
        texts = [sku_embedding_text(r["brand"], r["name"], r["quantity_raw"]) for r in rows]
        vectors = embedder.embed(texts)
        cache_dir.mkdir(parents=True, exist_ok=True)
        np.save(cache, vectors)
        stats = {
            "tokens": embedder.usage.tokens,
            "requests": embedder.usage.requests,
            "cost_usd": round(embedder.cost_usd(), 5),
        }
    engine = build_engine(settings, url=settings.migration_url)
    try:
        written = await upsert_external_embeddings(engine, model, ids, vectors)
    finally:
        await engine.dispose()
    print(json.dumps({"model": model, "rows": written, "dim": int(vectors.shape[1]), **stats}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=Path("data/catalog.parquet"))
    parser.add_argument("--cache-dir", type=Path, default=Path("data/raw"))
    args = parser.parse_args()
    asyncio.run(run(args.catalog, args.cache_dir))


if __name__ == "__main__":
    main()
