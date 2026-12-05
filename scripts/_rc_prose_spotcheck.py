#!/usr/bin/env python3
"""One-shot RC prose spot-check via RefreshService + AnswerService. Not part of product CI."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from time import perf_counter

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "backend"))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from app.db.session import SessionLocal, create_database_tables  # noqa: E402
from app.ingestion.lazy_vectors import count_vector_ready  # noqa: E402
from app.models.catalog import IndexGeneration, SourceRevision  # noqa: E402
from app.models.repository import Repository  # noqa: E402
from app.retrieval.answer import AnswerService  # noqa: E402
from app.services.refresh_service import RefreshService  # noqa: E402
from app.storage.identity import normalize_repository_url  # noqa: E402
from benchmark_suite import DEFAULT_CLIENT_ID, ensure_benchmark_repository_access  # noqa: E402

REPO = "https://github.com/LaibaFirdouse/Repona"
QUESTIONS = [
    {
        "id": "q1_exact_impl",
        "question": (
            "How does AnswerService.answer process a question, retrieve evidence, "
            "and produce the final answer?"
        ),
        "expect_paths": ["backend/app/retrieval/answer.py"],
        "expect_symbols": ["answer", "AnswerService.answer"],
    },
    {
        "id": "q2_multipart",
        "question": (
            "How does _answer_events handle its input and produce its output? "
            "Explain the important steps in execution order."
        ),
        "expect_paths": ["backend/app/retrieval/answer.py"],
        "expect_symbols": ["_answer_events", "AnswerService._answer_events"],
    },
    {
        "id": "q3_auth_readme_collision",
        "question": (
            "How does the Cursor bridge _authorized method validate a request, "
            "and what happens when authentication fails?"
        ),
        "substituted_from": "authenticate_user (absent in product code; only test fixtures)",
        "expect_paths": ["backend/app/services/llm/cursor_bridge.py"],
        "expect_symbols": ["_authorized"],
    },
    {
        "id": "q4_cross_file_ingest",
        "question": (
            "Trace how ingest_commit assembles a generation and writes the resulting "
            "graph relationships. Explain the sequence across the relevant functions."
        ),
        "expect_paths": [
            "backend/app/ingestion/pipeline.py",
            "backend/app/ingestion/assemble.py",
            "backend/app/ingestion/graph_store.py",
        ],
        "expect_symbols": ["ingest_commit", "assemble_generation", "write_graph"],
    },
    {
        "id": "q5_absent",
        "question": (
            "How is compute_orbit_tax_table implemented in this repository, "
            "including its input schema and error handling?"
        ),
        "expect_abstention": True,
        "verified_absent": "compute_orbit_tax_table not present under backend/",
    },
]


def main() -> int:
    force_new = "--force-index" in sys.argv
    create_database_tables()
    force_info: dict = {"skipped": True}
    if force_new:
        from benchmark_index_large import run_force_index

        print("Building fresh lazy generation…", flush=True)
        force_info = run_force_index(REPO, DEFAULT_CLIENT_ID)
        print(
            "force",
            {k: force_info.get(k) for k in ["generation_id", "commit_sha", "error", "ingestion_total_ms"]},
            flush=True,
        )
        if force_info.get("error"):
            print("FORCE_INDEX_FAILED", force_info.get("error"), flush=True)
            return 2

    db = SessionLocal()
    ensure_benchmark_repository_access(db, REPO, DEFAULT_CLIENT_ID)
    db.expire_all()
    repo = (
        db.query(Repository)
        .filter(Repository.normalized_url == normalize_repository_url(REPO))
        .one()
    )
    gid = repo.active_generation_id
    generation = db.get(IndexGeneration, gid)
    revision = db.get(SourceRevision, generation.source_revision_id)
    vectors = count_vector_ready(db, gid)
    print(
        json.dumps(
            {
                "generation_id": gid,
                "status": generation.status,
                "commit_sha": None if revision is None else revision.commit_sha,
                "vectors_ready": vectors,
                "force_new": force_new,
            },
            indent=2,
        ),
        flush=True,
    )
    if generation.status != "ready":
        print("generation not ready", generation.status, flush=True)
        return 3

    refresh = RefreshService()
    service = AnswerService()
    results = []
    for case in QUESTIONS:
        question = case["question"]
        print("\n===", case["id"], "===", flush=True)
        print(question, flush=True)
        outcome = refresh.ask(db, repo.id, DEFAULT_CLIENT_ID)
        if outcome.action != "serve":
            results.append({**case, "ok": False, "error": outcome.message or outcome.action})
            print("ASK FAIL", outcome.action, outcome.message, flush=True)
            continue
        trace: dict = {"record_steps": True, "evidence_debug": True}
        started = perf_counter()
        answered = None
        error = None
        try:
            # Prefer explicit ollama when OPENAI is configured but unavailable in this env.
            answered = service.answer(
                db,
                question,
                outcome,
                trace=trace,
                provider=os.getenv("SPOTCHECK_LLM_PROVIDER") or None,
                model=os.getenv("SPOTCHECK_LLM_MODEL") or None,
            )
        except Exception as exc:  # noqa: BLE001 — capture for report
            error = f"{type(exc).__name__}: {exc}"
        elapsed = round(perf_counter() - started, 2)
        pipeline = trace.get("evidence_pipeline") or {}
        kept = (pipeline.get("11_pack") or {}).get("kept") or trace.get("packet_spans") or []
        excluded = (pipeline.get("11_pack") or {}).get("excluded") or []
        row = {
            "id": case["id"],
            "question": question,
            "substituted_from": case.get("substituted_from"),
            "expect_paths": case.get("expect_paths"),
            "expect_symbols": case.get("expect_symbols"),
            "expect_abstention": case.get("expect_abstention"),
            "ok": answered is not None and error is None,
            "error": error,
            "elapsed_s": elapsed,
            "generation_id": outcome.generation_id,
            "message": None if answered is None else answered.message,
            "answer": None if answered is None else answered.answer,
            "citations": [] if answered is None else list(answered.citations or []),
            "citations_valid": None if answered is None else answered.citations_valid,
            "claims": [] if answered is None else list(getattr(answered, "claims", None) or []),
            "packet_spans": [
                {
                    "chunk_id": span.get("chunk_id"),
                    "relative_path": span.get("relative_path"),
                    "qualified_name": span.get("qualified_name"),
                    "chunk_kind": span.get("chunk_kind") or span.get("kind"),
                    "start_line": span.get("start_line"),
                    "end_line": span.get("end_line"),
                    "raw_bytes": span.get("raw_bytes"),
                    "text_preview": (span.get("text") or "")[:500],
                }
                for span in kept
                if isinstance(span, dict)
            ],
            "excluded_sample": excluded[:16],
            "vectors_ready": trace.get("vectors_ready"),
            "vectors_ready_after": count_vector_ready(db, outcome.generation_id),
            "intent": (
                (trace.get("retrieval_router") or {}).get("intent")
                if isinstance(trace.get("retrieval_router"), dict)
                else trace.get("retrieval_router")
            ),
        }
        results.append(row)
        print(
            "elapsed",
            elapsed,
            "citations",
            len(row["citations"]),
            "packet",
            len(row["packet_spans"]),
            "msg",
            (row["message"] or "")[:100],
            flush=True,
        )
        print("answer_preview:", (row["answer"] or "")[:600].replace("\n", " "), flush=True)

    payload = {
        "validated_sha": "0e4db559adebec971912fc97a4eb02b0ad4eecd6",
        "generation_id": gid,
        "generation_status": generation.status,
        "commit_sha": None if revision is None else revision.commit_sha,
        "vectors_at_start": vectors,
        "fresh_lazy_force": force_info,
        "cases": results,
    }
    out = PROJECT_ROOT / "evaluation" / "rc-prose-spotcheck-latest.json"
    out.write_text(json.dumps(payload, indent=2)[:2_000_000])
    print("wrote", out, "bytes", out.stat().st_size, flush=True)
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
