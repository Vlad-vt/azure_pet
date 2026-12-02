"""Embedding-provider benchmark: CPU INT8 ONNX (multilingual-e5-small) vs Azure OpenAI.

Compares, on the test split and per slice:

* Dense (ONNX)              vs Dense (Azure OpenAI ``text-embedding-3-small``)
* Hybrid RRF with ONNX dense vs Hybrid RRF with Azure OpenAI dense (same FTS + trigram lists)

plus per-request embedding latency (sequential single-line calls) and cost per 1,000 invoice
lines. Prerequisites: ``SKUMATCH_AOAI_ENDPOINT`` (keyless, Azure CLI login) and
``make embed-external`` (catalog vectors in ``sku_embeddings``). Logs to MLflow experiment
``skumatch-embedding-providers`` and writes ``docs/embedding_benchmark.md``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import defaultdict
from pathlib import Path

from sqlalchemy import text

from skumatch.config import get_settings
from skumatch.db.session import build_engine, build_sessionmaker
from skumatch.embeddings import OnnxEmbedder
from skumatch.embeddings.azure_openai import AzureOpenAIEmbedder
from skumatch.evaluation.metrics import (
    METRICS,
    aggregate,
    paired_bootstrap,
    per_query_metrics,
    percentile,
    rank_of,
)
from skumatch.normalize.text import normalize_for_embedding
from skumatch.retrieval import MatchEngine
from skumatch.retrieval.engine import FusionConfig, RetrievalLists, fuse_retrievers

SLICES = ("abbreviations", "unit_swap", "ocr_typos", "hard_negatives")
# Container Apps Consumption list price (USD per vCPU-second), used for the ONNX compute cost.
ACA_VCPU_SECOND = 0.000024
ACA_VCPU = 0.5

SYSTEMS: dict[str, tuple[tuple[str, ...], bool]] = {
    "Dense · ONNX e5-small INT8": (("dense",), False),
    "Dense · Azure OpenAI 3-small": (("dense_ext",), False),
    "Hybrid RRF · ONNX dense": (("dense", "fts", "trgm"), True),
    "Hybrid RRF · Azure OpenAI dense": (("dense_ext", "fts", "trgm"), True),
}


async def run(args: argparse.Namespace) -> None:
    settings = get_settings()
    if not settings.aoai_endpoint:
        raise SystemExit("set SKUMATCH_AOAI_ENDPOINT (see infra/bicep/aoai.bicep)")
    model = settings.aoai_embedding_deployment
    db = build_engine(settings, url=settings.migration_url)
    async with db.connect() as conn:
        n_ext = (
            await conn.execute(
                text("SELECT count(*) FROM sku_embeddings WHERE model = :m"), {"m": model}
            )
        ).scalar_one()
    if not n_ext:
        raise SystemExit("no catalog vectors for the external model — run `make embed-external`")

    onnx = OnnxEmbedder(settings.model_dir, threads=1)
    aoai = AzureOpenAIEmbedder(settings.aoai_endpoint, model)
    engine = MatchEngine(build_sessionmaker(db), onnx)
    cfg = FusionConfig.from_settings(settings)

    gold = [json.loads(x) for x in args.golden.read_text(encoding="utf-8").splitlines() if x]
    test = [g for g in gold if g["split"] == "test"][: args.limit]
    texts = [normalize_for_embedding(g["invoice_line"]) for g in test]

    v_onnx = onnx.embed(texts)
    tokens_before = aoai.usage.tokens
    v_aoai = aoai.embed(texts)
    aoai_tokens = aoai.usage.tokens - tokens_before

    lists: list[RetrievalLists] = []
    for g, vo, va in zip(test, v_onnx, v_aoai, strict=True):
        lists.append(
            await engine.retrieve(
                g["invoice_line"],
                vo,
                retrievers=("dense", "dense_ext", "fts", "trgm"),
                fusion=cfg,
                vec_ext=va,
                ext_model=model,
            )
        )

    ranks: dict[str, list[int | None]] = {}
    results: dict[str, dict[str, dict[str, float]]] = {}
    for name, (retrievers, unit) in SYSTEMS.items():
        r = [
            rank_of(
                [i for i, _ in fuse_retrievers(lst, retrievers, cfg, 10, unit_list=unit)],
                g["sku_id"],
            )
            for lst, g in zip(lists, test, strict=True)
        ]
        ranks[name] = r
        by_slice: dict[str, list[int | None]] = defaultdict(list)
        for g, x in zip(test, r, strict=True):
            by_slice[g["slice"]].append(x)
        results[name] = {s: aggregate(by_slice[s]) for s in SLICES}
        results[name]["all"] = aggregate(r)

    sig = {}
    for a, b in (
        ("Dense · Azure OpenAI 3-small", "Dense · ONNX e5-small INT8"),
        ("Hybrid RRF · Azure OpenAI dense", "Hybrid RRF · ONNX dense"),
    ):
        xa = [per_query_metrics(x)["recall@1"] for x in ranks[a]]
        xb = [per_query_metrics(x)["recall@1"] for x in ranks[b]]
        sig[f"{a} vs {b}"] = paired_bootstrap(xa, xb, "recall@1")

    # Per-request embedding latency: sequential single-line calls (what one API request pays).
    sample = texts[: args.latency_n]
    lat_onnx, lat_aoai = [], []
    for t in sample:
        t0 = time.perf_counter()
        onnx.embed_one(t)
        lat_onnx.append((time.perf_counter() - t0) * 1000)
        t0 = time.perf_counter()
        aoai.embed_one(t)
        lat_aoai.append((time.perf_counter() - t0) * 1000)
    await db.dispose()

    onnx_cost_1k = percentile(lat_onnx, 50) / 1000 * ACA_VCPU * ACA_VCPU_SECOND * 1000
    aoai_cost_1k = aoai_tokens / len(test) * 1000 / 1e6 * 0.02
    cost = {
        "onnx_usd_per_1k_lines": onnx_cost_1k,
        "aoai_usd_per_1k_lines": aoai_cost_1k,
        "aoai_tokens_per_line": aoai_tokens / len(test),
        "onnx_embed_p50_ms": percentile(lat_onnx, 50),
        "onnx_embed_p95_ms": percentile(lat_onnx, 95),
        "aoai_embed_p50_ms": percentile(lat_aoai, 50),
        "aoai_embed_p95_ms": percentile(lat_aoai, 95),
    }

    if not args.no_mlflow:
        import mlflow

        mlruns = Path("mlruns").resolve()
        mlruns.mkdir(exist_ok=True)
        mlflow.set_tracking_uri(f"sqlite:///{mlruns / 'mlflow.db'}")
        if mlflow.get_experiment_by_name("skumatch-embedding-providers") is None:
            mlflow.create_experiment(
                "skumatch-embedding-providers", artifact_location=(mlruns / "artifacts").as_uri()
            )
        mlflow.set_experiment("skumatch-embedding-providers")
        with mlflow.start_run(run_name=time.strftime("providers-%Y%m%d-%H%M%S")):
            mlflow.log_params({"aoai_model": model, "onnx_model": onnx.name, "n_test": len(test)})
            mlflow.log_metrics(cost)
            for name, res in results.items():
                slug = name.lower().replace(" · ", "_").replace(" ", "_").replace("-", "_")
                mlflow.log_metrics(
                    {
                        f"{slug}.{s}.{m.replace('@', '_at_')}": v
                        for s, agg in res.items()
                        for m, v in agg.items()
                    }
                )

    md = [
        "# Embedding providers: CPU ONNX vs Azure OpenAI",
        "",
        "Generated by `scripts/eval_embeddings.py`. Test split, "
        f"{len(test)} lines; ONNX = INT8 `multilingual-e5-small` (384-d, CPU, in-process); "
        f"Azure OpenAI = `{model}` (1536-d, EU data zone). Hybrid uses the shipped fusion weights.",
        "",
        "| System | Slice | R@1 | R@5 | R@10 | MRR@10 | NDCG@10 |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in (*SLICES, "all"):
        for name in SYSTEMS:
            agg = results[name][s]
            md.append(f"| {name} | `{s}` | " + " | ".join(f"{agg[m]:.3f}" for m in METRICS) + " |")
    md += [
        "",
        "## Significance (R@1, paired bootstrap)",
        "",
        "| Comparison | Δ R@1 | 95% CI | p |",
        "|---|---|---|---|",
    ]
    for k, t in sig.items():
        md.append(
            f"| {k} | {t.delta:+.3f} | [{t.ci_low:+.3f}, {t.ci_high:+.3f}] | {t.p_bootstrap:.2g} |"
        )
    md += [
        "",
        "## Latency and cost",
        "",
        "| Provider | Embed p50 ms | Embed p95 ms | USD per 1,000 lines |",
        "|---|---|---|---|",
        f"| ONNX (0.5 vCPU, in-process) | {cost['onnx_embed_p50_ms']:.1f} | "
        f"{cost['onnx_embed_p95_ms']:.1f} | {cost['onnx_usd_per_1k_lines']:.6f} (compute) |",
        f"| Azure OpenAI `{model}` | {cost['aoai_embed_p50_ms']:.1f} | "
        f"{cost['aoai_embed_p95_ms']:.1f} | {cost['aoai_usd_per_1k_lines']:.6f} (tokens) |",
        "",
        "Azure OpenAI latency is measured from the benchmark host and includes the network "
        "round-trip to the endpoint; ONNX cost = p50 compute time × 0.5 vCPU × ACA vCPU-second "
        "price. See `docs/adr/004-embedding-provider.md`.",
        "",
    ]
    args.out.write_text("\n".join(md), encoding="utf-8")
    print(json.dumps({"cost": cost, "all": {k: v["all"] for k, v in results.items()}}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--golden", type=Path, default=Path("data/golden_eval.jsonl"))
    parser.add_argument("--out", type=Path, default=Path("docs/embedding_benchmark.md"))
    parser.add_argument("--limit", type=int, default=10_000)
    parser.add_argument("--latency-n", type=int, default=100)
    parser.add_argument("--no-mlflow", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
