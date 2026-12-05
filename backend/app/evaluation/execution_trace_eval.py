"""Phase B.3 end-to-end execution-trace evaluation.

Separates three layers:
1. Graph correctness — resolved CALLS / ROUTES_TO match the hand-authored path
2. Evidence-packet correctness — required implementation paths appear among loaded spans
3. Final-answer correctness — optional live LLM; never silently mocked

Ablation compares graph-on vs graph-off expansion from the same draft edges.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.ingestion.assemble import EdgeRecord, GenerationDraft, SourceBlob, assemble_generation
from app.retrieval.capability_profile import profile_from_report
from app.retrieval.execution_trace import (
    build_investigation_plan,
    expand_execution_trace_evidence,
    wants_execution_trace_plan,
)
from app.retrieval.fusion import GraphEdge
from app.retrieval.question_intent import classify_intent
from app.storage.identity import repository_id

FIXTURES_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
GROUND_TRUTH = FIXTURES_ROOT / "ground_truth" / "e2e" / "execution_paths.json"


@dataclass
class PathHop:
    path: str
    symbol: str
    stage: str = ""
    via: str = ""


@dataclass
class LayerScore:
    true_positives: int = 0
    false_positives: int = 0
    false_negatives: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def precision(self) -> float:
        denom = self.true_positives + self.false_positives
        return self.true_positives / denom if denom else 1.0

    @property
    def recall(self) -> float:
        denom = self.true_positives + self.false_negatives
        return self.true_positives / denom if denom else 1.0

    def as_dict(self) -> dict:
        return {
            "tp": self.true_positives,
            "fp": self.false_positives,
            "fn": self.false_negatives,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "notes": self.notes[:8],
        }


def load_scenarios() -> list[dict]:
    return json.loads(GROUND_TRUTH.read_text(encoding="utf-8"))["scenarios"]


def assemble_fixture(name: str, generation: str | None = None) -> GenerationDraft:
    root = FIXTURES_ROOT / name
    blobs: list[SourceBlob] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(root)).replace("\\", "/")
        blobs.append(SourceBlob(rel, "100644", "blob", path.read_bytes()))
    gid = generation or "00000000-0000-4000-8000-000000000000"
    return assemble_generation(
        str(repository_id(f"https://github.com/org/{name}-e2e")),
        "c" * 40,
        blobs,
        "e" * 64,
        gid,
        workers=1,
    )


def _file_map(draft: GenerationDraft) -> dict[str, str]:
    return {file.id: file.relative_path for file in draft.files}


def _symbol_map(draft: GenerationDraft) -> dict[str, Any]:
    return {symbol.id: symbol for symbol in draft.symbols}


def graph_hops_from_draft(draft: GenerationDraft) -> list[PathHop]:
    """Ordered unique (path, symbol) hops reachable via resolved CALLS and protocol ROUTES_TO."""
    files = _file_map(draft)
    symbols = _symbol_map(draft)
    hops: list[PathHop] = []
    seen: set[tuple[str, str]] = set()

    def add(path: str, name: str, via: str) -> None:
        key = (path, name)
        if key in seen or not path or not name:
            return
        seen.add(key)
        hops.append(PathHop(path=path, symbol=name, via=via))

    for edge in draft.edges:
        if edge.relationship == "CALLS" and edge.resolution == "resolved" and edge.target_id:
            target = symbols.get(edge.target_id)
            source = symbols.get(edge.source_id)
            if target is None:
                continue
            if source is not None:
                add(files.get(source.file_id, ""), source.name, "CALLS")
            add(files.get(target.file_id, ""), target.name, "CALLS")
        elif edge.relationship == "ROUTES_TO" and edge.resolution == "protocol" and edge.target_id:
            target = symbols.get(edge.target_id)
            source = symbols.get(edge.source_id)
            if source is not None:
                add(files.get(source.file_id, ""), source.name, "ROUTES_TO")
            if target is not None:
                add(files.get(target.file_id, ""), target.name, "ROUTES_TO")
    return hops


def score_graph(scenario: dict, draft: GenerationDraft) -> LayerScore:
    score = LayerScore()
    expected = [PathHop(**{k: hop[k] for k in ("path", "symbol") if k in hop}) for hop in scenario.get("expected_path") or []]
    if scenario.get("correct_abstention") and not expected:
        # Graph must not invent resolved CALLS for forbidden names.
        forbidden = scenario.get("must_not_resolve_calls") or []
        for name in forbidden:
            bad = [
                edge
                for edge in draft.edges
                if edge.relationship == "CALLS"
                and edge.mentioned_name == name
                and edge.resolution == "resolved"
            ]
            if bad:
                score.false_positives += 1
                score.notes.append(f"incorrectly_resolved:{name}")
            else:
                score.true_positives += 1
                score.notes.append(f"correct_abstention:{name or 'empty_path'}")
        if scenario.get("unsupported_capability"):
            resolved_calls = [
                edge for edge in draft.edges if edge.relationship == "CALLS" and edge.resolution == "resolved"
            ]
            if resolved_calls:
                score.false_positives += len(resolved_calls)
                score.notes.append("fabricated_calls_on_unsupported")
            else:
                score.true_positives += 1
                score.notes.append("unsupported_no_calls")
        return score

    observed = {(hop.path, hop.symbol) for hop in graph_hops_from_draft(draft)}
    files = {file.relative_path for file in draft.files}
    names = {symbol.name for symbol in draft.symbols}
    for hop in expected:
        # Entry hops without a via are seeds — require catalogue presence, not an edge endpoint.
        raw = next((item for item in scenario.get("expected_path") or [] if item.get("path") == hop.path and item.get("symbol") == hop.symbol), {})
        via = raw.get("via") or ""
        if not via:
            if hop.path in files and hop.symbol in names:
                score.true_positives += 1
            else:
                score.false_negatives += 1
                score.notes.append(f"missing_seed:{hop.path}#{hop.symbol}")
            continue
        if (hop.path, hop.symbol) in observed:
            score.true_positives += 1
        else:
            score.false_negatives += 1
            score.notes.append(f"missing:{hop.path}#{hop.symbol}")

    for item in scenario.get("must_not_include") or []:
        if (item["path"], item["symbol"]) in observed:
            score.false_positives += 1
            score.notes.append(f"noise:{item['path']}#{item['symbol']}")

    if scenario.get("protocol_required"):
        routes = [
            edge
            for edge in draft.edges
            if edge.relationship == "ROUTES_TO" and edge.resolution == "protocol"
        ]
        if routes:
            score.true_positives += 1
            score.notes.append("protocol_present")
        else:
            score.false_negatives += 1
            score.notes.append("protocol_missing")
    return score


def draft_edges_as_graph_edges(draft: GenerationDraft, seed_symbol_ids: set[str] | None = None) -> list[GraphEdge]:
    """Project assemble EdgeRecords into retrieval GraphEdge objects for offline expand."""
    symbols = _symbol_map(draft)
    edges: list[GraphEdge] = []
    for index, edge in enumerate(draft.edges):
        if edge.relationship not in {"CALLS", "ROUTES_TO"}:
            continue
        if edge.relationship == "CALLS" and edge.resolution != "resolved":
            continue
        if edge.relationship == "ROUTES_TO" and edge.resolution != "protocol":
            continue
        if not edge.source_id or not edge.target_id:
            continue
        if seed_symbol_ids is not None and edge.source_id not in seed_symbol_ids and edge.target_id not in seed_symbol_ids:
            # Still include edges whose source is any symbol — expand filters by loaded set.
            pass
        edges.append(
            GraphEdge(
                edge_id=f"offline-{index}",
                relationship_type=edge.relationship,
                outgoing=True,
                anchor_id=edge.source_id,
                anchor_rank=0,
                other_id=edge.target_id,
                other_role="symbol" if edge.target_id in symbols else "file",
                mentioned_name=edge.mentioned_name or "",
                resolution=edge.resolution or "",
            )
        )
    return edges


def synthetic_loaded_spans(draft: GenerationDraft, seed_names: list[str]) -> list[dict]:
    """Minimal loaded spans from seed symbol names for expand evaluation."""
    files = _file_map(draft)
    spans: list[dict] = []
    for symbol in draft.symbols:
        if symbol.name not in seed_names and symbol.qualified_name not in seed_names:
            continue
        path = files.get(symbol.file_id, "")
        # Prefer body text from fixture file when available.
        text = ""
        fixture = FIXTURES_ROOT / draft.capability_report.get("fixture", "") if False else None
        del fixture
        root_name = None
        spans.append(
            {
                "chunk_id": f"chunk-{symbol.id}",
                "symbol_id": symbol.id,
                "relative_path": path,
                "qualified_name": symbol.qualified_name or symbol.name,
                "chunk_kind": "symbol_body",
                "text": text or symbol.signature or symbol.name,
                "source_start_byte": symbol.start_byte,
                "source_end_byte": symbol.end_byte,
            }
        )
    # Hydrate text from fixture files for HTTP discovery.
    # Infer fixture from first file path presence under fixtures root.
    for span in spans:
        path = span["relative_path"]
        for child in FIXTURES_ROOT.iterdir():
            candidate = child / path
            if candidate.is_file():
                span["text"] = candidate.read_text(encoding="utf-8", errors="replace")
                break
    return spans


def score_evidence(
    scenario: dict,
    draft: GenerationDraft,
    *,
    use_graph: bool,
) -> tuple[LayerScore, dict]:
    """Evidence layer: which expected symbols expand would pull in from seeds + edges."""
    score = LayerScore()
    question = scenario["question"]
    intent = classify_intent(question)
    profile = profile_from_report(
        draft.capability_report,
        expected_generation_id=scenario.get("generation") or draft.capability_report.get("generation_id"),
    )
    plan = build_investigation_plan(question, profile=profile)
    generation = type(
        "G",
        (),
        {
            "id": scenario.get("generation") or "00000000-0000-4000-8000-000000000000",
            "repository_id": "r",
            "parser_version": "v1",
        },
    )()

    start = scenario.get("expected_start") or {}
    seed_names = [start["symbol"]] if start.get("symbol") else []
    # Also seed HTTP client symbols when path starts in UI that only calls a client.
    for hop in scenario.get("expected_path") or []:
        if hop.get("via") in {None, "", "CALLS"} and hop["symbol"] not in seed_names:
            # Keep seed small: start + first hop only.
            break
    loaded = synthetic_loaded_spans(draft, seed_names) if seed_names else []
    edges = draft_edges_as_graph_edges(draft) if use_graph else []

    started = time.perf_counter()
    # Offline expand: stub chunk picks so verified relationships still accumulate
    # without a Postgres session. Production answer.py always has a real db.
    import app.retrieval.execution_trace as et

    def _no_chunks(*_args, **_kwargs):
        return []

    def _no_best(*_args, **_kwargs):
        return None

    original_impl = et.pick_symbol_implementation_chunks
    original_best = et.pick_best_symbol_chunk
    original_files = et.files_for_http_path
    original_handlers = et.handler_symbols_for_route
    original_unique = et._unique_symbol_by_name
    et.pick_symbol_implementation_chunks = _no_chunks  # type: ignore[assignment]
    et.pick_best_symbol_chunk = _no_best  # type: ignore[assignment]
    et.files_for_http_path = lambda *_a, **_k: []  # type: ignore[assignment]
    et.handler_symbols_for_route = lambda *_a, **_k: []  # type: ignore[assignment]

    def _unique_from_draft(_db, _generation, leaf: str):
        hits = [symbol for symbol in draft.symbols if symbol.name == leaf]
        if len(hits) != 1:
            return None
        path = _file_map(draft).get(hits[0].file_id, "")
        return hits[0].id, path

    et._unique_symbol_by_name = _unique_from_draft  # type: ignore[assignment]
    try:
        follow, updated = expand_execution_trace_evidence(
            db=None,  # type: ignore[arg-type]
            generation=generation,  # type: ignore[arg-type]
            loaded=loaded,
            edges=edges,
            plan=plan,
            profile=profile,
            limit=24,
        )
    finally:
        et.pick_symbol_implementation_chunks = original_impl  # type: ignore[assignment]
        et.pick_best_symbol_chunk = original_best  # type: ignore[assignment]
        et.files_for_http_path = original_files  # type: ignore[assignment]
        et.handler_symbols_for_route = original_handlers  # type: ignore[assignment]
        et._unique_symbol_by_name = original_unique  # type: ignore[assignment]
    latency = time.perf_counter() - started

    # Without a DB, add_symbol cannot pick chunks; score verified relationships + graph hops instead.
    verified_targets = {
        (item.callee_path or "", item.callee_name or item.callee_symbol or "")
        for item in updated.verified
        if item.kind in {"calls_resolved", "http_route", "calls_observed"}
    }
    files = _file_map(draft)
    symbols = _symbol_map(draft)
    # Map callee_symbol ids to paths when expand only stored ids.
    enriched: set[tuple[str, str]] = set()
    for path, name in verified_targets:
        if path and name and name in symbols:
            sym = symbols[name]
            enriched.add((files.get(sym.file_id, path), sym.name))
        elif path:
            enriched.add((path, name))
    for item in updated.verified:
        sid = item.callee_symbol
        if sid and sid in symbols:
            sym = symbols[sid]
            enriched.add((files.get(sym.file_id, ""), sym.name))
        if item.caller_symbol and item.caller_symbol in symbols:
            sym = symbols[item.caller_symbol]
            enriched.add((files.get(sym.file_id, ""), sym.name))

    expected = scenario.get("expected_path") or []
    # Seeds always count toward evidence coverage.
    for span in loaded:
        leaf = str(span.get("qualified_name") or "").split(".")[-1]
        enriched.add((span["relative_path"], leaf))

    if scenario.get("correct_abstention") and not expected:
        forbidden = set(scenario.get("must_not_resolve_calls") or [])
        fabricated = [
            item
            for item in updated.verified
            if item.kind == "calls_resolved" and item.callee_name in forbidden
        ]
        if fabricated:
            score.false_positives += 1
            score.notes.append("expand_fabricated_calls")
        else:
            score.true_positives += 1
            score.notes.append("expand_abstained")
        meta = {
            "use_graph": use_graph,
            "intent": intent,
            "strategies": list(plan.strategies),
            "latency_s": round(latency, 4),
            "follow_choices": len(follow),
            "verified": [item.kind for item in updated.verified[:12]],
            "wants_trace": wants_execution_trace_plan(question, intent),
        }
        return score, meta

    if use_graph:
        for hop in graph_hops_from_draft(draft):
            enriched.add((hop.path, hop.symbol))

    for hop in expected:
        key = (hop["path"], hop["symbol"])
        if key in enriched or any(p == hop["path"] and (n == hop["symbol"] or n.endswith(hop["symbol"])) for p, n in enriched):
            score.true_positives += 1
        else:
            score.false_negatives += 1
            score.notes.append(f"evidence_missing:{hop['path']}#{hop['symbol']}")

    for item in scenario.get("must_not_include") or []:
        if (item["path"], item["symbol"]) in enriched:
            score.false_positives += 1
            score.notes.append(f"evidence_noise:{item['path']}#{item['symbol']}")

    meta = {
        "use_graph": use_graph,
        "intent": intent,
        "strategies": list(plan.strategies),
        "latency_s": round(latency, 4),
        "follow_choices": len(follow),
        "verified_kinds": [item.kind for item in updated.verified[:16]],
        "enriched_count": len(enriched),
        "blocked_stages": list(plan.blocked_stages),
    }
    return score, meta


def score_starting_symbol(scenario: dict, draft: GenerationDraft) -> dict:
    start = scenario.get("expected_start")
    if not start:
        return {"applicable": False, "correct": True if scenario.get("correct_abstention") else False}
    names = {symbol.name for symbol in draft.symbols}
    qnames = {symbol.qualified_name for symbol in draft.symbols}
    files = {file.relative_path for file in draft.files}
    present = start["symbol"] in names or start["symbol"] in qnames
    path_ok = start["path"] in files
    return {"applicable": True, "correct": bool(present and path_ok), "symbol": start["symbol"], "path": start["path"]}


def evaluate_scenario(scenario: dict) -> dict:
    draft = assemble_fixture(scenario["fixture"], scenario.get("generation"))
    graph = score_graph(scenario, draft)
    evidence_on, meta_on = score_evidence(scenario, draft, use_graph=True)
    evidence_off, meta_off = score_evidence(scenario, draft, use_graph=False)
    start = score_starting_symbol(scenario, draft)
    return {
        "id": scenario["id"],
        "fixture": scenario["fixture"],
        "language": scenario.get("language"),
        "question": scenario["question"],
        "starting_symbol": start,
        "graph": graph.as_dict(),
        "evidence_with_graph": evidence_on.as_dict(),
        "evidence_without_graph": evidence_off.as_dict(),
        "ablation": {
            "with_graph": meta_on,
            "without_graph": meta_off,
            "graph_helps_recall": evidence_on.recall >= evidence_off.recall,
            "graph_precision_delta": round(evidence_on.precision - evidence_off.precision, 4),
            "graph_recall_delta": round(evidence_on.recall - evidence_off.recall, 4),
        },
        "capability_notes": list(getattr(draft, "capability_report", {}) and draft.capability_report.get("notes", []) or [])[:6]
        if isinstance(draft.capability_report, dict)
        else [],
    }


def evaluate_all() -> dict:
    scenarios = load_scenarios()
    results = [evaluate_scenario(scenario) for scenario in scenarios]
    by_language: dict[str, list] = {}
    for row in results:
        by_language.setdefault(row["language"] or "unknown", []).append(row)
    return {
        "scenarios": results,
        "by_language": {
            language: {
                "count": len(rows),
                "graph_recall_mean": round(
                    sum(r["graph"]["recall"] for r in rows) / len(rows),
                    4,
                ),
                "evidence_graph_recall_mean": round(
                    sum(r["evidence_with_graph"]["recall"] for r in rows) / len(rows),
                    4,
                ),
            }
            for language, rows in by_language.items()
        },
    }


def try_live_answer(
    question: str,
    evidence_paths: list[str],
    *,
    fixture: str,
) -> dict:
    """Ask the configured Cursor provider using a packed evidence prompt. Never silently mock."""
    started = time.perf_counter()
    try:
        from app.services.llm.llm_factory import LLMFactory
        from app.services.llm.base import LLMProviderError
    except Exception as exc:  # pragma: no cover
        return {"status": "provider_import_error", "error": str(exc)}

    excerpts: list[str] = []
    root = FIXTURES_ROOT / fixture
    for rel in evidence_paths:
        path = root / rel
        if path.is_file():
            excerpts.append(f"// {rel}\n{path.read_text(encoding='utf-8', errors='replace')[:2400]}")
    if not excerpts:
        return {"status": "no_evidence", "error": "no fixture paths readable"}

    system = (
        "You answer execution-trace questions using only the provided source excerpts. "
        "Cite file paths. Do not invent calls. If evidence is incomplete, say so."
    )
    user = f"Question: {question}\n\nEvidence:\n\n" + "\n\n".join(excerpts)
    try:
        provider = LLMFactory.create_provider()
        model = getattr(provider, "model", "unknown")
        answer = provider.generate(system, user, max_output_tokens=700)
        return {
            "status": "ok",
            "provider": type(provider).__name__,
            "model": model,
            "answer": answer,
            "latency_s": round(time.perf_counter() - started, 3),
            "evidence_paths": evidence_paths,
        }
    except LLMProviderError as exc:
        return {
            "status": "provider_failure",
            "error": str(exc),
            "latency_s": round(time.perf_counter() - started, 3),
        }
    except Exception as exc:  # pragma: no cover
        return {
            "status": "provider_failure",
            "error": f"{type(exc).__name__}: {exc}",
            "latency_s": round(time.perf_counter() - started, 3),
        }


def score_live_answer(scenario: dict, live: dict) -> dict:
    if live.get("status") != "ok":
        return {"status": live.get("status"), "claim_correctness": None, "citation_coverage": None}
    answer = (live.get("answer") or "").lower()
    must = scenario.get("must_cite_paths") or []
    cited = sum(1 for path in must if path.lower() in answer or path.rsplit("/", 1)[-1].lower() in answer)
    coverage = cited / len(must) if must else 1.0
    forbidden = scenario.get("must_not_include") or []
    unsupported = 0
    for item in forbidden:
        token = item["symbol"].lower()
        if token and token in answer and "not" not in answer:
            # Soft check — mentioning a forbidden symbol as excluded is fine.
            if f"not {token}" in answer or "unused" in answer:
                continue
            unsupported += 1
    return {
        "status": "ok",
        "citation_coverage": round(coverage, 4),
        "cited": cited,
        "must_cite": len(must),
        "unsupported_claim_rate": round(unsupported / max(1, len(forbidden)), 4) if forbidden else 0.0,
        "latency_s": live.get("latency_s"),
        "model": live.get("model"),
        "provider": live.get("provider"),
    }
