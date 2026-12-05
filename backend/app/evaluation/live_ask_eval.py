"""Phase B.4 live answer evaluation against B.3 ground-truth scenarios.

Uses the production CursorProvider (bridge or direct CLI). Does not mock the model.
HTTP ``/api/v1/ask`` requires a running API and indexed generation; when unavailable
the runner records EVALUATION_NOT_RUN for that layer and still evaluates live
answers over fixture evidence packets (same provider as /ask).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from app.evaluation.execution_trace_eval import (
    assemble_fixture,
    load_scenarios,
    score_live_answer,
    try_live_answer,
)
from app.evaluation.provider_smoke import (
    CONNECTION_REFUSED,
    EVALUATION_NOT_RUN,
    PROVIDER_SUCCESS,
    probe_bridge_health,
    run_provider_smoke,
)
from app.retrieval.capability_profile import profile_from_report
from app.retrieval.execution_trace import build_investigation_plan, execution_trace_prompt_suffix
from app.retrieval.question_intent import classify_intent
from app.services.llm.base import LLMProviderError
from app.services.llm.llm_factory import LLMFactory

FIXTURES_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
EVAL_OUT = Path(__file__).resolve().parents[3] / "evaluation"


def _evidence_paths_for_scenario(scenario: dict) -> list[str]:
    paths = list(scenario.get("must_cite_paths") or [])
    for hop in scenario.get("expected_path") or []:
        if hop.get("path") and hop["path"] not in paths:
            paths.append(hop["path"])
    if not paths and scenario.get("correct_abstention"):
        # Prefer the adversarial caller module when present.
        root = FIXTURES_ROOT / scenario["fixture"]
        for candidate in ("src/caller.ts", "LEGACY.cbl", "main.go"):
            if (root / candidate).is_file():
                paths.append(candidate)
                break
    return paths[:8]


def _production_style_prompt(scenario: dict, excerpts: list[str]) -> tuple[str, str]:
    question = scenario["question"]
    intent = classify_intent(question)
    draft = assemble_fixture(scenario["fixture"], scenario.get("generation"))
    profile = profile_from_report(
        draft.capability_report,
        expected_generation_id=scenario.get("generation") or "",
    )
    plan = build_investigation_plan(question, profile=profile)
    system = (
        "You answer repository questions using only the provided source excerpts. "
        "Cite file paths. Do not invent calls. If evidence is incomplete, say so."
        + execution_trace_prompt_suffix(plan)
    )
    user = (
        f"Intent: {intent}\nQuestion: {question}\n\nEvidence excerpts:\n\n"
        + "\n\n".join(excerpts)
    )
    return system, user


def invoke_live_answer(scenario: dict, *, model: str | None = None) -> dict[str, Any]:
    """Live model call with production-style execution-trace prompt + fixture evidence."""
    paths = _evidence_paths_for_scenario(scenario)
    root = FIXTURES_ROOT / scenario["fixture"]
    excerpts: list[str] = []
    for rel in paths:
        path = root / rel
        if path.is_file():
            excerpts.append(f"// file: {rel}\n{path.read_text(encoding='utf-8', errors='replace')[:2800]}")
    if not excerpts:
        return {
            "status": EVALUATION_NOT_RUN,
            "error": "no_evidence_files",
            "provider_status": EVALUATION_NOT_RUN,
        }

    system, user = _production_style_prompt(scenario, excerpts)
    started = time.perf_counter()
    try:
        provider = LLMFactory.create_provider(model=model)
        answer = provider.generate(system, user, max_output_tokens=900)
    except LLMProviderError as exc:
        return {
            "status": "PROVIDER_FAILURE",
            "provider_status": getattr(exc, "failure_kind", None) or "PROVIDER_FAILURE",
            "error": "the model provider is unavailable",
            "latency_s": round(time.perf_counter() - started, 3),
            "model": model or os.getenv("CURSOR_MODEL"),
            "evidence_paths": paths,
        }
    except Exception as exc:  # pragma: no cover
        return {
            "status": "PROVIDER_FAILURE",
            "provider_status": "PROVIDER_FAILURE",
            "error": type(exc).__name__,
            "latency_s": round(time.perf_counter() - started, 3),
            "evidence_paths": paths,
        }

    live = {
        "status": "ok",
        "provider": type(provider).__name__,
        "model": getattr(provider, "model", model),
        "answer": answer,
        "latency_s": round(time.perf_counter() - started, 3),
        "evidence_paths": paths,
    }
    scored = score_live_answer(scenario, live)
    return {
        "status": "LIVE_PROVIDER_SUCCESS",
        "provider_status": PROVIDER_SUCCESS,
        "live": {k: v for k, v in live.items() if k != "answer"},
        "answer": answer,
        "score": scored,
        "intent": classify_intent(scenario["question"]),
        "evidence_paths": paths,
    }


def score_answer_facts(scenario: dict, answer: str) -> dict[str, Any]:
    """Independent factual checks against hand-authored expected path."""
    text = (answer or "").lower()
    expected = scenario.get("expected_path") or []
    if scenario.get("correct_abstention") and not expected:
        abstain_cues = (
            "unbound",
            "unresolved",
            "no import",
            "no definition",
            "cannot verify",
            "not established",
            "incomplete_evidence",
            "missing-evidence",
        )
        invented = 0
        for name in scenario.get("must_not_resolve_calls") or []:
            # Defect only when the answer claims a verified target for the bare name.
            confident = (
                f"verified call" in text
                and f"{name.lower()}()" in text
                and not any(cue in text for cue in abstain_cues)
            )
            if confident:
                invented += 1
        return {
            "abstention_ok": invented == 0 and any(cue in text for cue in abstain_cues),
            "unsupported_claims": invented,
            "path_hit_rate": 1.0,
            "path_hits": 0,
            "path_total": 0,
        }

    hits = 0
    missing: list[str] = []
    for hop in expected:
        token = hop["symbol"].lower()
        path_leaf = hop["path"].rsplit("/", 1)[-1].lower()
        if token in text or path_leaf in text:
            hits += 1
        else:
            missing.append(f"{hop['path']}#{hop['symbol']}")
    start = scenario.get("expected_start") or {}
    start_ok = True
    if start.get("symbol"):
        start_ok = start["symbol"].lower() in text or start["path"].rsplit("/", 1)[-1].lower() in text
    forbidden_hits = 0
    for item in scenario.get("must_not_include") or []:
        if item["symbol"].lower() in text and "not" not in text:
            forbidden_hits += 1
    return {
        "start_symbol_mentioned": start_ok,
        "path_hits": hits,
        "path_total": len(expected),
        "path_hit_rate": round(hits / len(expected), 4) if expected else 1.0,
        "missing_hops": missing[:8],
        "unsupported_forbidden_mentions": forbidden_hits,
    }


def measure_variability(scenario: dict, *, runs: int = 2, model: str | None = None) -> dict[str, Any]:
    results = [invoke_live_answer(scenario, model=model) for _ in range(max(1, runs))]
    answers = [row.get("answer") or "" for row in results if row.get("status") == "LIVE_PROVIDER_SUCCESS"]
    if len(answers) < 2:
        return {
            "runs": len(results),
            "successful_runs": len(answers),
            "status": results[0]["status"] if results else EVALUATION_NOT_RUN,
            "results": [{k: v for k, v in row.items() if k != "answer"} for row in results],
        }
    facts = [score_answer_facts(scenario, answer) for answer in answers]
    hit_rates = [item["path_hit_rate"] for item in facts]
    return {
        "runs": len(results),
        "successful_runs": len(answers),
        "status": "LIVE_PROVIDER_SUCCESS",
        "path_hit_rates": hit_rates,
        "hit_rate_delta": round(max(hit_rates) - min(hit_rates), 4),
        "material_factual_divergence": abs(hit_rates[0] - hit_rates[1]) >= 0.34,
        "facts": facts,
        "latencies": [row.get("live", {}).get("latency_s") or row.get("latency_s") for row in results],
    }


def probe_http_ask_availability(base_url: str = "http://127.0.0.1:8000") -> dict[str, Any]:
    import urllib.error
    import urllib.request

    health = f"{base_url.rstrip('/')}/api/v1/health"
    try:
        with urllib.request.urlopen(health, timeout=2) as response:
            body = response.read().decode("utf-8", errors="replace")
        return {"status": PROVIDER_SUCCESS, "http_status": 200, "body_chars": len(body)}
    except Exception as exc:
        return {
            "status": EVALUATION_NOT_RUN,
            "reason": "api_unreachable",
            "error_type": type(exc).__name__,
        }


def probe_provider_outage_behavior() -> dict[str, Any]:
    """Point at a closed loopback port; ensure failure is classified, not mocked."""
    saved_url = os.environ.get("CURSOR_BRIDGE_URL")
    saved_token = os.environ.get("CURSOR_BRIDGE_TOKEN")
    os.environ["CURSOR_BRIDGE_URL"] = "http://127.0.0.1:9"
    if len(os.environ.get("CURSOR_BRIDGE_TOKEN", "")) < 16:
        os.environ["CURSOR_BRIDGE_TOKEN"] = "phase-b4-outage-test-token"
    try:
        provider = LLMFactory.create_provider(model="auto")
        provider.generate("x", "y", 16)
        status = "UNEXPECTED_SUCCESS"
        kind = None
    except LLMProviderError as exc:
        status = "PROVIDER_FAILURE"
        kind = getattr(exc, "failure_kind", None)
        # Message must stay generic.
        assert str(exc) == "the model provider is unavailable"
    finally:
        if saved_url is None:
            os.environ.pop("CURSOR_BRIDGE_URL", None)
        else:
            os.environ["CURSOR_BRIDGE_URL"] = saved_url
        if saved_token is None:
            os.environ.pop("CURSOR_BRIDGE_TOKEN", None)
        else:
            os.environ["CURSOR_BRIDGE_TOKEN"] = saved_token
    return {
        "status": status,
        "failure_kind": kind,
        "expected_kinds": [CONNECTION_REFUSED, "BRIDGE_UNAVAILABLE"],
        "classified_honestly": kind in {CONNECTION_REFUSED, "BRIDGE_UNAVAILABLE", "CONNECTION_TIMEOUT"},
        "no_fabricated_answer": status == "PROVIDER_FAILURE",
    }


def evaluate_live_answers(
    *,
    scenario_ids: list[str] | None = None,
    model: str | None = "auto",
    variability_ids: list[str] | None = None,
) -> dict[str, Any]:
    smoke = run_provider_smoke(include_generate=True, model=model)
    http_ask = probe_http_ask_availability()
    scenarios = load_scenarios()
    if scenario_ids:
        scenarios = [row for row in scenarios if row["id"] in set(scenario_ids)]

    answers: dict[str, Any] = {}
    for scenario in scenarios:
        row = invoke_live_answer(scenario, model=model)
        facts = score_answer_facts(scenario, row.get("answer") or "") if row.get("status") == "LIVE_PROVIDER_SUCCESS" else None
        answers[scenario["id"]] = {
            **{k: v for k, v in row.items() if k != "answer"},
            "answer_preview": (row.get("answer") or "")[:500],
            "facts": facts,
        }

    variability = {}
    for sid in variability_ids or []:
        scenario = next((row for row in load_scenarios() if row["id"] == sid), None)
        if scenario is None:
            continue
        variability[sid] = measure_variability(scenario, runs=2, model=model)

    outage = probe_provider_outage_behavior()
    return {
        "provider_smoke": smoke,
        "http_ask": http_ask,
        "bridge_health_now": probe_bridge_health(os.getenv("CURSOR_BRIDGE_URL", "")).as_dict(),
        "answers": answers,
        "variability": variability,
        "provider_outage": outage,
        "model": model,
    }


def write_latest_report_json(payload: dict[str, Any], path: Path | None = None) -> Path:
    target = path or (EVAL_OUT / "phase-b4-live-latest.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target
