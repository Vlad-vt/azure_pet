"""LLM-as-a-judge: validate the judge on ambiguous SKUs, then audit retrieval misses.

1. **Validation** (``hard_negatives`` test lines): each line is judged twice — against its
   ground-truth SKU (expected match) and against its near-identical sibling (expected no match).
   Reports judge accuracy, precision, recall and F1 per prompt version.
2. **Audit** (``mlruns/last_misses.jsonl`` from ``make eval``): judges Hybrid's wrong #1
   predictions; a "match" verdict flags label noise / duplicate SKUs.

Every prompt version is an MLflow run (params: version, sha, model; prompt text as artifact)
and, when ``LANGFUSE_PUBLIC_KEY``/``LANGFUSE_SECRET_KEY`` are set, a Langfuse session with one
trace per judgement plus a ``label_agreement`` score. Needs a chat model:
``SKUMATCH_AOAI_ENDPOINT`` (keyless Azure OpenAI) or ``OPENAI_API_KEY``.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from skumatch.evaluation.llm_judge import (
    PROMPT_NAME,
    LangfuseTracer,
    LLMJudge,
    chat_model_from_env,
    describe_sku,
    load_prompts,
)
from skumatch.evaluation.metrics import percentile

# USD per 1M tokens (gpt-4.1-mini, Azure Data Zone list price, Nov 2026).
PRICE_IN, PRICE_OUT = 0.44, 1.76


def binary_metrics(pairs: list[tuple[bool, bool]]) -> dict[str, float]:
    tp = sum(1 for exp, got in pairs if exp and got)
    tn = sum(1 for exp, got in pairs if not exp and not got)
    fp = sum(1 for exp, got in pairs if not exp and got)
    fn = sum(1 for exp, got in pairs if exp and not got)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "accuracy": (tp + tn) / len(pairs) if pairs else 0.0,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "false_positive_rate": fp / (fp + tn) if fp + tn else 0.0,
        "n": float(len(pairs)),
    }


def run_version(
    version: int, args: argparse.Namespace, catalog: dict[int, dict[str, Any]]
) -> dict[str, Any]:
    prompts = load_prompts()
    prompt = prompts[version]
    model = chat_model_from_env()
    if model is None:
        raise SystemExit("no judge model: set SKUMATCH_AOAI_ENDPOINT or OPENAI_API_KEY")
    session = f"judge-v{version}-{time.strftime('%Y%m%d-%H%M%S')}"
    tracer = LangfuseTracer.from_env(session_id=session)
    if tracer is not None:
        tracer.sync_prompts(prompts, production=max(prompts))
    judge = LLMJudge(model, prompt, tracer)

    gold = [json.loads(x) for x in args.golden.read_text(encoding="utf-8").splitlines() if x]
    hard = [g for g in gold if g["slice"] == "hard_negatives" and g["split"] == "test"]
    hard = hard[: args.limit]
    pairs: list[tuple[bool, bool]] = []
    for g in hard:
        for sku_id, expected in ((g["sku_id"], True), (g["hard_negative_sku_id"], False)):
            verdict = judge.judge(
                g["invoice_line"],
                describe_sku(catalog[sku_id]),
                expected=expected,
                metadata={"task": "validation", "golden_id": g["id"], "sku_id": sku_id},
            )
            pairs.append((expected, verdict.match))
    validation = binary_metrics(pairs)

    audit: dict[str, float] = {}
    if args.misses.exists():
        misses = [json.loads(x) for x in args.misses.read_text(encoding="utf-8").splitlines()]
        misses = [m for m in misses if m.get("pred") and m.get("truth")][: args.limit]
        accepted = 0
        for m in misses:
            verdict = judge.judge(
                m["line"],
                describe_sku(m["pred"]),
                metadata={"task": "miss_audit", "slice": m["slice"], "truth_id": m["truth_id"]},
            )
            accepted += int(verdict.match)
        audit = {
            "misses_judged": float(len(misses)),
            "misses_accepted_rate": accepted / len(misses) if misses else 0.0,
        }
    if tracer is not None:
        tracer.flush()

    cost = judge.input_tokens / 1e6 * PRICE_IN + judge.output_tokens / 1e6 * PRICE_OUT
    return {
        "version": version,
        "sha": prompt.sha,
        "model": f"{model.provider}/{model.model}",
        "validation": validation,
        "audit": audit,
        "latency_p50_ms": percentile(judge.latencies_ms, 50),
        "latency_p95_ms": percentile(judge.latencies_ms, 95),
        "input_tokens": judge.input_tokens,
        "output_tokens": judge.output_tokens,
        "cost_usd": round(cost, 4),
        "langfuse_session": session if tracer is not None else None,
        "prompt_text": prompt.template,
    }


def log_mlflow(results: list[dict[str, Any]]) -> None:
    import mlflow

    mlruns = Path("mlruns").resolve()
    mlruns.mkdir(exist_ok=True)
    mlflow.set_tracking_uri(f"sqlite:///{mlruns / 'mlflow.db'}")
    if mlflow.get_experiment_by_name("skumatch-llm-judge") is None:
        mlflow.create_experiment(
            "skumatch-llm-judge", artifact_location=(mlruns / "artifacts").as_uri()
        )
    mlflow.set_experiment("skumatch-llm-judge")
    for r in results:
        with mlflow.start_run(run_name=f"{PROMPT_NAME}-v{r['version']}"):
            mlflow.log_params(
                {
                    "prompt_version": r["version"],
                    "prompt_sha": r["sha"],
                    "model": r["model"],
                    "langfuse_session": r["langfuse_session"] or "-",
                }
            )
            mlflow.log_metrics({f"validation_{k}": v for k, v in r["validation"].items()})
            mlflow.log_metrics({f"audit_{k}": v for k, v in r["audit"].items()})
            mlflow.log_metrics(
                {
                    "latency_p50_ms": r["latency_p50_ms"],
                    "latency_p95_ms": r["latency_p95_ms"],
                    "cost_usd": r["cost_usd"],
                }
            )
            mlflow.log_text(r["prompt_text"], f"prompts/{PROMPT_NAME}-v{r['version']}.txt")


def write_report(results: list[dict[str, Any]], out: Path) -> None:
    md = [
        "# LLM-as-a-judge report",
        "",
        "Generated by `scripts/judge.py` (MLflow experiment `skumatch-llm-judge`; Langfuse "
        f"prompt `{PROMPT_NAME}`). Validation: `hard_negatives` test lines judged against their "
        "ground-truth SKU (expected match) and their near-identical sibling (expected no match).",
        "",
        "| Prompt | Model | Accuracy | Precision | Recall | F1 | FPR | Misses accepted | "
        "p50 ms | Cost $ |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        v, a = r["validation"], r["audit"]
        accepted = f"{a['misses_accepted_rate']:.0%} of {int(a['misses_judged'])}" if a else "—"
        md.append(
            f"| v{r['version']} (`{r['sha']}`) | `{r['model']}` | {v['accuracy']:.3f} | "
            f"{v['precision']:.3f} | {v['recall']:.3f} | {v['f1']:.3f} | "
            f"{v['false_positive_rate']:.3f} | {accepted} | {r['latency_p50_ms']:.0f} | "
            f"{r['cost_usd']:.4f} |"
        )
    md += [
        "",
        "Prompts: `prompts/judge/v*.txt`. *Misses accepted* = share of Hybrid's wrong #1 "
        "predictions the judge considers the same product (label noise / duplicate SKUs).",
        "",
    ]
    out.write_text("\n".join(md), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--versions", type=int, nargs="+", default=None)
    parser.add_argument("--golden", type=Path, default=Path("data/golden_eval.jsonl"))
    parser.add_argument("--catalog", type=Path, default=Path("data/catalog.parquet"))
    parser.add_argument("--misses", type=Path, default=Path("mlruns/last_misses.jsonl"))
    parser.add_argument("--limit", type=int, default=225)
    parser.add_argument("--out", type=Path, default=Path("docs/judge_report.md"))
    parser.add_argument("--no-mlflow", action="store_true")
    args = parser.parse_args()

    catalog = {int(r["sku_id"]): r for r in pq.read_table(args.catalog).to_pylist()}
    versions = args.versions or sorted(load_prompts())
    results = [run_version(v, args, catalog) for v in versions]
    if not args.no_mlflow:
        log_mlflow(results)
    write_report(results, args.out)
    for r in results:
        print(json.dumps({k: v for k, v in r.items() if k != "prompt_text"}))


if __name__ == "__main__":
    main()
