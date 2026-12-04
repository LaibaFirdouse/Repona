#!/usr/bin/env python3
"""Repona embedding-model benchmark. Run one model per process.

Usage:
  PYTHONPATH=backend python scripts/benchmark_embeddings.py --model minilm
  PYTHONPATH=backend python scripts/benchmark_embeddings.py --model bge-small
  PYTHONPATH=backend python scripts/benchmark_embeddings.py --model gte-small
  PYTHONPATH=backend python scripts/benchmark_embeddings.py --model e5-small
  PYTHONPATH=backend python scripts/benchmark_embeddings.py --model modernbert

No database, Qdrant, production configuration, or source files are modified.
"""
from __future__ import annotations

import argparse
import csv
import gc
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

# Keep CPU usage and transient memory bounded on small machines.
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("OMP_NUM_THREADS", "2")
os.environ.setdefault("MKL_NUM_THREADS", "2")

import numpy as np
import psutil
import torch
from sentence_transformers import SentenceTransformer

from app.evaluation.execution_trace_eval import assemble_fixture, load_scenarios

MODELS = {
    "modernbert": {
        "name": "Alibaba-NLP/gte-modernbert-base",
        "query_prefix": "",
        "passage_prefix": "",
        "dimensions": 768,
        "min_available_gb": 2.2,
    },
    "minilm": {
        "name": "sentence-transformers/all-MiniLM-L6-v2",
        "query_prefix": "",
        "passage_prefix": "",
        "dimensions": 384,
        "min_available_gb": 0.8,
    },
    "bge-small": {
        "name": "BAAI/bge-small-en-v1.5",
        "query_prefix": "Represent this sentence for searching relevant passages: ",
        "passage_prefix": "",
        "dimensions": 384,
        "min_available_gb": 0.8,
    },
    "gte-small": {
        "name": "thenlper/gte-small",
        "query_prefix": "",
        "passage_prefix": "",
        "dimensions": 384,
        "min_available_gb": 0.8,
    },
    "e5-small": {
        "name": "intfloat/e5-small-v2",
        "query_prefix": "query: ",
        "passage_prefix": "passage: ",
        "dimensions": 384,
        "min_available_gb": 0.8,
    },
}

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "benchmark_results"
OUT.mkdir(exist_ok=True)


def percentile(values, pct):
    return float(np.percentile(np.asarray(values, dtype=np.float64), pct)) if values else None


def model_cache_size(model_name: str) -> int | None:
    cache = Path.home() / ".cache" / "huggingface" / "hub"
    repo_dir = cache / ("models--" + model_name.replace("/", "--"))
    if not repo_dir.exists():
        return None
    # Count unique underlying files once; snapshot entries are often symlinks
    # into blobs/ and would otherwise be double-counted.
    seen = set()
    total = 0
    for item in repo_dir.rglob("*"):
        try:
            if item.is_file():
                resolved = item.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    total += resolved.stat().st_size
        except OSError:
            pass
    return total


class PeakRSS:
    def __init__(self):
        self.process = psutil.Process()
        self.peak = self.process.memory_info().rss
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._sample, daemon=True)

    def _sample(self):
        while not self.stop_event.is_set():
            try:
                self.peak = max(self.peak, self.process.memory_info().rss)
            except psutil.Error:
                pass
            self.stop_event.wait(0.10)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop_event.set()
        self.thread.join(timeout=1)
        self.peak = max(self.peak, self.process.memory_info().rss)


def build_cases():
    scenarios = load_scenarios()
    cases = []
    total_chunks = 0
    unmatched = []
    for scenario in scenarios:
        draft = assemble_fixture(scenario["fixture"], scenario.get("generation"))
        file_by_id = {f.id: f.relative_path for f in draft.files}
        symbol_by_id = {s.id: s for s in draft.symbols}

        texts = []
        relevant_indices = set()
        for chunk in draft.chunks:
            text = (chunk.lexical_text or "").strip()
            if not text:
                continue
            idx = len(texts)
            texts.append(text)
            path = file_by_id.get(chunk.file_id, "")
            symbol = symbol_by_id.get(chunk.symbol_id) if chunk.symbol_id else None
            if symbol:
                for expected in scenario.get("expected_path", []):
                    expected_path = expected.get("path", "").replace("\\", "/")
                    expected_symbol = expected.get("symbol", "")
                    actual_name = (symbol.name or "").split(".")[-1]
                    qualified = symbol.qualified_name or ""
                    if (
                        path == expected_path
                        and (
                            actual_name == expected_symbol
                            or qualified == expected_symbol
                            or qualified.endswith("." + expected_symbol)
                        )
                    ):
                        relevant_indices.add(idx)

        if not relevant_indices:
            unmatched.append(scenario.get("id", scenario.get("fixture", "unknown")))
        else:
            cases.append({
                "id": scenario.get("id", scenario["fixture"]),
                "question": scenario["question"],
                "texts": texts,
                "relevant": sorted(relevant_indices),
            })
            total_chunks += len(texts)

    if not cases:
        raise RuntimeError(
            "No exact expected path/symbol chunks matched. "
            "Do not report retrieval metrics; inspect symbol naming and fixture labels."
        )
    return cases, len(scenarios), total_chunks, unmatched


def retrieval_metrics(scores: np.ndarray, relevant: set[int]):
    order = np.argsort(-scores)
    ranks = [rank + 1 for rank, idx in enumerate(order) if int(idx) in relevant]
    return {
        "recall_at_5": len(set(order[:5].tolist()) & relevant) / len(relevant),
        "recall_at_10": len(set(order[:10].tolist()) & relevant) / len(relevant),
        "mrr": 1.0 / min(ranks) if ranks else 0.0,
        "relevant_count": len(relevant),
        "first_relevant_rank": min(ranks) if ranks else None,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", choices=MODELS, required=True)
    args = parser.parse_args()
    cfg = MODELS[args.model]
    available_gb = psutil.virtual_memory().available / (1024 ** 3)

    print(f"Model: {cfg['name']}", flush=True)
    print(f"Available RAM before load: {available_gb:.2f} GiB", flush=True)
    if available_gb < cfg["min_available_gb"]:
        raise SystemExit(
            f"STOP: need at least {cfg['min_available_gb']:.1f} GiB available RAM "
            f"for this model; currently {available_gb:.2f} GiB. "
            "Close memory-heavy applications and retry later."
        )

    print("Building Repona fixture corpora...", flush=True)
    cases, scenario_count, total_chunks, unmatched = build_cases()
    print(
        f"Scenarios: {scenario_count}; benchmarked: {len(cases)}; "
        f"chunks across cases: {total_chunks}; unmatched scenarios: {unmatched}",
        flush=True,
    )

    torch.set_num_threads(2)
    process = psutil.Process()
    cpu_start = process.cpu_times()
    rss_start = process.memory_info().rss

    print("Loading model...", flush=True)
    load_start = time.perf_counter()
    with PeakRSS() as peak:
        model_kwargs = {"dtype": torch.float32} if args.model == "gte-small" else {}
        model = SentenceTransformer(cfg["name"], device="cpu", model_kwargs=model_kwargs)
        model.max_seq_length = min(int(model.max_seq_length), 512)
    load_seconds = time.perf_counter() - load_start
    print(f"Cold load: {load_seconds:.2f}s", flush=True)

    all_case_results = []
    chunk_rates = []
    query_latencies_ms = []
    batch_latencies_ms = []
    embedding_seconds_total = 0.0
    embedding_count_total = 0

    for case in cases:
        passage_texts = [cfg["passage_prefix"] + t for t in case["texts"]]

        # Warm-up once, then measure the real corpus embedding pass.
        model.encode(
            passage_texts[: min(4, len(passage_texts))],
            batch_size=4,
            convert_to_numpy=True,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        t0 = time.perf_counter()
        vectors = model.encode(
            passage_texts,
            batch_size=8,
            convert_to_numpy=True,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        elapsed = time.perf_counter() - t0
        embedding_seconds_total += elapsed
        embedding_count_total += len(passage_texts)
        chunk_rates.append(len(passage_texts) / max(elapsed, 1e-9))
        batch_latencies_ms.append(elapsed * 1000)

        q = cfg["query_prefix"] + case["question"]
        # Warm query, then five measured single-query encodes.
        model.encode(
            q,
            convert_to_numpy=True,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        q_vectors = []
        for _ in range(5):
            qt = time.perf_counter()
            qv = model.encode(
                q,
                convert_to_numpy=True,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
            query_latencies_ms.append((time.perf_counter() - qt) * 1000)
            q_vectors.append(qv)

        # Score using the final measured query vector; vectors are normalized.
        scores = np.asarray(vectors) @ np.asarray(q_vectors[-1])
        metrics = retrieval_metrics(scores, set(case["relevant"]))
        metrics["scenario"] = case["id"]
        all_case_results.append(metrics)

        print(
            f"{case['id']}: chunks={len(passage_texts)}, "
            f"relevant={metrics['relevant_count']}, "
            f"R@5={metrics['recall_at_5']:.3f}, "
            f"R@10={metrics['recall_at_10']:.3f}, "
            f"MRR={metrics['mrr']:.3f}",
            flush=True,
        )
        del vectors, q_vectors
        gc.collect()

    cpu_end = process.cpu_times()
    rss_end = process.memory_info().rss
    dims = int(model.get_sentence_embedding_dimension())
    if dims != cfg["dimensions"]:
        print(
            f"WARNING: expected {cfg['dimensions']} dimensions but model returned {dims}",
            flush=True,
        )

    def mean_metric(key):
        return float(statistics.mean(row[key] for row in all_case_results))

    result = {
        "model_key": args.model,
        "model": cfg["name"],
        "dimensions": dims,
        "scenario_count_total": scenario_count,
        "scenario_count_scored": len(all_case_results),
        "unmatched_scenarios": unmatched,
        "chunks_embedded": embedding_count_total,
        "cold_load_seconds": load_seconds,
        "warm_chunks_per_second_mean_per_case": float(statistics.mean(chunk_rates)),
        "warm_chunks_per_second_overall": embedding_count_total / max(embedding_seconds_total, 1e-9),
        "query_latency_ms_mean": float(statistics.mean(query_latencies_ms)),
        "query_latency_ms_p50": percentile(query_latencies_ms, 50),
        "query_latency_ms_p95": percentile(query_latencies_ms, 95),
        "batch_corpus_embedding_ms_mean": float(statistics.mean(batch_latencies_ms)),
        "peak_process_rss_mb": peak.peak / (1024 ** 2),
        "process_rss_before_model_mb": rss_start / (1024 ** 2),
        "process_rss_after_benchmark_mb": rss_end / (1024 ** 2),
        "process_cpu_seconds": (
            (cpu_end.user + cpu_end.system) - (cpu_start.user + cpu_start.system)
        ),
        "model_cache_size_mb": (
            model_cache_size(cfg["name"]) / (1024 ** 2)
            if model_cache_size(cfg["name"]) is not None else None
        ),
        "recall_at_5_macro": mean_metric("recall_at_5"),
        "recall_at_10_macro": mean_metric("recall_at_10"),
        "mrr_macro": mean_metric("mrr"),
        "per_scenario": all_case_results,
        "benchmark_note": (
            "Proxy retrieval labels: chunks are relevant only when their exact "
            "path and symbol match a hand-authored expected execution-path step. "
            "These fixtures are not independently annotated vector-retrieval judgments."
        ),
    }

    out_json = OUT / f"{args.model}.json"
    out_csv = OUT / "summary.csv"
    out_json.write_text(json.dumps(result, indent=2), encoding="utf-8")

    fields = [k for k, v in result.items() if not isinstance(v, (dict, list))]
    existing = out_csv.exists()
    with out_csv.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if not existing:
            writer.writeheader()
        writer.writerow({k: result.get(k) for k in fields})

    print("\n===== SUMMARY =====")
    for key in (
        "dimensions", "cold_load_seconds", "warm_chunks_per_second_overall",
        "query_latency_ms_mean", "query_latency_ms_p95", "peak_process_rss_mb",
        "model_cache_size_mb", "recall_at_5_macro", "recall_at_10_macro", "mrr_macro",
    ):
        print(f"{key}: {result.get(key)}")
    print(f"Saved: {out_json}")
    print(f"Summary CSV: {out_csv}")


if __name__ == "__main__":
    main()
