"""Transactional and vector data live in the same rows / one database: prove they stay
consistent (atomic writes, generated FTS column, cascading external vectors)."""

from __future__ import annotations

import numpy as np
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from skumatch.embeddings import OnnxEmbedder
from skumatch.ingest import upsert_external_embeddings
from skumatch.retrieval import MatchEngine
from skumatch.retrieval.engine import FusionConfig, fuse_retrievers

pytestmark = [pytest.mark.integration, pytest.mark.model]

EXT_MODEL = "test-padded-e5"


def _pad(v: np.ndarray) -> np.ndarray:
    out = np.zeros((v.shape[0], 1536), dtype=np.float32)
    out[:, : v.shape[1]] = v
    return out


async def test_failed_transaction_leaves_row_and_vector_unchanged(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        before = (
            await conn.execute(
                text("SELECT name, embedding::text, search_text FROM skus WHERE id = 3")
            )
        ).one()
    with pytest.raises(RuntimeError):
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE skus SET name = 'BROKEN', search_text = 'broken' WHERE id = 3")
            )
            await conn.execute(
                text("UPDATE skus SET embedding = array_fill(0.5, ARRAY[384])::vector WHERE id = 3")
            )
            raise RuntimeError("embedding service failed mid-update")
    async with engine.connect() as conn:
        after = (
            await conn.execute(
                text("SELECT name, embedding::text, search_text FROM skus WHERE id = 3")
            )
        ).one()
    assert after == before


async def test_generated_tsvector_always_matches_search_text(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE skus SET search_text = 'zzqq testprodukt 500g' WHERE id = 4")
        )
        tsv = (
            await conn.execute(text("SELECT search_tsv::text FROM skus WHERE id = 4"))
        ).scalar_one()
        assert "zzqq" in tsv and "testprodukt" in tsv
        mismatches = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM skus "
                    "WHERE search_tsv <> to_tsvector('simple'::regconfig, search_text)"
                )
            )
        ).scalar_one()
        assert mismatches == 0
        await conn.rollback()


async def test_dense_ext_matches_dense_for_padded_vectors_and_cascades(
    engine: AsyncEngine, embedder: OnnxEmbedder, match_engine: MatchEngine
) -> None:
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT id, embedding::text FROM skus ORDER BY id"))).all()
    ids = [int(r[0]) for r in rows]
    vecs = np.asarray([np.fromstring(r[1].strip("[]"), sep=",") for r in rows], dtype=np.float32)
    await upsert_external_embeddings(engine, EXT_MODEL, ids, _pad(vecs))

    query = "FERRERO NUTELLA 0,4 KG"
    from skumatch.normalize.text import normalize_for_embedding

    q = embedder.embed_one(normalize_for_embedding(query))
    lists = await match_engine.retrieve(
        query,
        q,
        retrievers=("dense", "dense_ext", "fts", "trgm"),
        vec_ext=_pad(q[None, :])[0],
        ext_model=EXT_MODEL,
    )
    assert lists.ranked["dense_ext"][:10] == lists.ranked["dense"][:10]
    cfg = FusionConfig()
    a = fuse_retrievers(lists, ("dense", "fts", "trgm"), cfg, 5, unit_list=True)
    b = fuse_retrievers(lists, ("dense_ext", "fts", "trgm"), cfg, 5, unit_list=True)
    assert [i for i, _ in a] == [i for i, _ in b]

    # Deleting a SKU removes its external vectors in the same statement (FK ON DELETE CASCADE).
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM skus WHERE id = :i"), {"i": ids[-1]})
        left = (
            await conn.execute(
                text("SELECT count(*) FROM sku_embeddings WHERE sku_id = :i"), {"i": ids[-1]}
            )
        ).scalar_one()
        assert left == 0
        await conn.rollback()
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM sku_embeddings WHERE model = :m"), {"m": EXT_MODEL})
