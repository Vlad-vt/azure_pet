"""HNSW index tuning: recall vs exact kNN, latency, build time and size, tracked in MLflow.

For each build configuration (m, ef_construction) the production index is rebuilt, then every
ef_search value is measured on test-split invoice lines:

* recall@10 / recall@50 against exact (brute-force) cosine neighbours,
* SQL latency p50 / p95 of the production dense query (LIMIT = candidates per retriever),
* index build time and on-disk size.

The production index (m=16, ef_construction=64) is restored at the end.
Writes ``docs/index_tuning.md``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

import numpy as np
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from skumatch.config import get_settings
from skumatch.db.session import build_engine
from skumatch.embeddings import OnnxEmbedder
from skumatch.evaluation.metrics import percentile
from skumatch.normalize.text import normalize_for_embedding

BUILDS = [(8, 32), (16, 64), (32, 128)]
EF_SEARCH = [10, 20, 40, 80, 160, 320]
PRODUCTION = (16, 64)
LIMIT = 50


def _lit(v: np.ndarray) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v.tolist()) + "]"


async def rebuild(engine: AsyncEngine, m: int, efc: int) -> tuple[float, int]:
    async with engine.begin() as conn:
        await conn.execute(text("DROP INDEX IF EXISTS ix_skus_embedding_hnsw"))
        t0 = time.perf_counter()
        await conn.execute(
            text(
                "CREATE INDEX ix_skus_embedding_hnsw ON skus USING hnsw "
                f"(embedding vector_cosine_ops) WITH (m = {int(m)}, ef_construction = {int(efc)})"
            )
        )
        build_s = time.perf_counter() - t0
        size = (
            await conn.execute(text("SELECT pg_relation_size('ix_skus_embedding_hnsw')"))
        ).scalar_one()
    return build_s, int(size)


async def measure(
    engine: AsyncEngine, queries: np.ndarray, exact: list[list[int]], ef: int
) -> dict[str, float]:
    r10, r50, lat = [], [], []
    async with engine.connect() as conn:
        await conn.execute(text(f"SET hnsw.ef_search = {int(ef)}"))
        await conn.execute(text("SET enable_seqscan = off"))
        for q, truth in zip(queries, exact, strict=True):
            t0 = time.perf_counter()
            rows = await conn.execute(
                text("SELECT id FROM skus ORDER BY embedding <=> CAST(:v AS vector) LIMIT :k"),
                {"v": _lit(q), "k": LIMIT},
            )
            got = [int(r[0]) for r in rows]
            lat.append((time.perf_counter() - t0) * 1000)
            r10.append(len(set(got[:10]) & set(truth[:10])) / 10)
            r50.append(len(set(got) & set(truth[:LIMIT])) / LIMIT)
    return {
        "recall_at_10": float(np.mean(r10)),
        "recall_at_50": float(np.mean(r50)),
        "latency_p50_ms": percentile(lat, 50),
        "latency_p95_ms": percentile(lat, 95),
    }


async def run(args: argparse.Namespace) -> None:
    settings = get_settings()
    engine = build_engine(settings, url=settings.migration_url)
    embedder = OnnxEmbedder(settings.model_dir, threads=1)
    gold = [json.loads(x) for x in args.golden.read_text(encoding="utf-8").splitlines() if x]
    lines = [g["invoice_line"] for g in gold if g["split"] == "test"][: args.n]
    queries = embedder.embed([normalize_for_embedding(t) for t in lines])

    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT id, embedding::text FROM skus ORDER BY id"))).all()
    ids = np.asarray([int(r[0]) for r in rows])
    matrix = np.asarray([np.fromstring(r[1].strip("[]"), sep=",") for r in rows], np.float32)
    sims = queries @ matrix.T  # vectors are L2-normalised: cosine == dot
    exact = [ids[np.argsort(-s, kind="stable")[:LIMIT]].tolist() for s in sims]

    results: list[dict[str, float | int]] = []
    try:
        for m, efc in BUILDS:
            build_s, size = await rebuild(engine, m, efc)
            for ef in EF_SEARCH:
                res = await measure(engine, queries, exact, ef)
                results.append(
                    {
                        "m": m,
                        "ef_construction": efc,
                        "ef_search": ef,
                        "build_s": build_s,
                        "index_mb": size / 1e6,
                        **res,
                    }
                )
                print(results[-1])
    finally:
        await rebuild(engine, *PRODUCTION)
        await engine.dispose()

    if not args.no_mlflow:
        import mlflow

        mlruns = Path("mlruns").resolve()
        mlruns.mkdir(exist_ok=True)
        mlflow.set_tracking_uri(f"sqlite:///{mlruns / 'mlflow.db'}")
        if mlflow.get_experiment_by_name("skumatch-index-tuning") is None:
            mlflow.create_experiment(
                "skumatch-index-tuning", artifact_location=(mlruns / "artifacts").as_uri()
            )
        mlflow.set_experiment("skumatch-index-tuning")
        with mlflow.start_run(run_name=time.strftime("hnsw-%Y%m%d-%H%M%S")):
            mlflow.log_params({"queries": len(lines), "catalog": len(ids), "limit": LIMIT})
            for r in results:
                name = f"m{r['m']}-efc{r['ef_construction']}-ef{r['ef_search']}"
                with mlflow.start_run(run_name=name, nested=True):
                    mlflow.log_params(
                        {
                            "m": r["m"],
                            "ef_construction": r["ef_construction"],
                            "ef_search": r["ef_search"],
                        }
                    )
                    mlflow.log_metrics(
                        {
                            k: float(v)
                            for k, v in r.items()
                            if k not in ("m", "ef_construction", "ef_search")
                        }
                    )

    md = [
        "# HNSW index tuning",
        "",
        "Generated by `scripts/index_tuning.py` (MLflow experiment `skumatch-index-tuning`).",
        f"{len(lines)} test-split invoice lines, {len(ids):,} SKUs, 384-d INT8 "
        "`multilingual-e5-small` vectors, cosine distance. Recall is measured against exact "
        f"(brute-force) neighbours; the query uses the production `LIMIT {LIMIT}` "
        "(candidates per retriever). Local PostgreSQL 16 + pgvector, warm cache.",
        "",
        "| m | ef_construction | ef_search | recall@10 | recall@50 | p50 ms | p95 ms "
        "| build s | index MB |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        md.append(
            f"| {r['m']} | {r['ef_construction']} | {r['ef_search']} | {r['recall_at_10']:.3f} "
            f"| {r['recall_at_50']:.3f} | {r['latency_p50_ms']:.2f} | {r['latency_p95_ms']:.2f} "
            f"| {r['build_s']:.1f} | {r['index_mb']:.1f} |"
        )
    md += [
        "",
        "Notes",
        "",
        "- pgvector returns at most `ef_search` rows from an HNSW scan, so `ef_search < LIMIT` "
        "truncates the candidate list (recall@50 collapses) — the service therefore uses "
        "`hnsw.ef_search = max(ef_search, candidates)`.",
        "- Production keeps `m=16, ef_construction=64, ef_search=80` (see table for the "
        "recall/latency trade-off at this catalog size).",
        "",
    ]
    args.out.write_text("\n".join(md), encoding="utf-8")
    print(f"wrote {args.out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--golden", type=Path, default=Path("data/golden_eval.jsonl"))
    parser.add_argument("--out", type=Path, default=Path("docs/index_tuning.md"))
    parser.add_argument("-n", type=int, default=300)
    parser.add_argument("--no-mlflow", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
