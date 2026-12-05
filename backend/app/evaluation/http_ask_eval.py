"""Phase B.4.1: HTTP ``/api/v1/ask`` evaluation against B.3/B.4 ground truth.

Exercises the real FastAPI route with a live Cursor provider. Does not mock the model.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from app.evaluation.execution_trace_eval import load_scenarios
from app.evaluation.live_ask_eval import score_answer_facts

DEFAULT_BASE = "http://127.0.0.1:8000"
FIXTURE_GIT_BASE = os.getenv("REPONA_B41_GIT_HTTP", "http://127.0.0.1:8766")
EVAL_OUT = Path(__file__).resolve().parents[3] / "evaluation"

# Map scenario ids → fixture bare-repo names served over local git HTTP.
SCENARIO_REPOS = {
    "A_typescript_execution_flow": "execution_flow",
    "B_python_fastapi_orders": "fastapi_orders",
    "C_go_warehouse": "go_warehouse",
    "D_cross_stack_shipment": "cross_stack_shipment",
    "E_adversarial_rels": "adversarial_rels",
}


def _opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def _request(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    payload: dict | None = None,
    *,
    timeout: float = 600,
) -> tuple[int, dict | list | str]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            if not raw:
                return resp.status, {}
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body: dict | list | str = json.loads(raw)
        except json.JSONDecodeError:
            body = raw
        return exc.code, body


def health(base: str = DEFAULT_BASE) -> dict[str, Any]:
    opener = _opener()
    status, body = _request(opener, "GET", f"{base.rstrip('/')}/api/v1/health", timeout=15)
    return {"http_status": status, "body": body, "ok": status == 200 and isinstance(body, dict) and body.get("status") == "ok"}


def ensure_client(opener: urllib.request.OpenerDirector, base: str) -> str:
    status, body = _request(opener, "GET", f"{base.rstrip('/')}/api/v1/client", timeout=30)
    if status != 200 or not isinstance(body, dict) or not body.get("client_id"):
        raise RuntimeError(f"client session failed: {status} {body}")
    return str(body["client_id"])


def index_repository(
    opener: urllib.request.OpenerDirector,
    base: str,
    *,
    repo_url: str,
    user_id: str,
    poll_max: int = 60,
    poll_interval_s: float = 5.0,
) -> dict[str, Any]:
    started = time.perf_counter()
    repository_id = ""
    generation_id = ""
    last: dict[str, Any] = {}
    for attempt in range(poll_max):
        status, body = _request(
            opener,
            "POST",
            f"{base.rstrip('/')}/api/v1/repository",
            {"repo_url": repo_url, "user_id": user_id},
            timeout=600,
        )
        last = {"http_status": status, "body": body, "attempt": attempt + 1}
        if status != 201 or not isinstance(body, dict):
            return {
                "status": "RETRIEVAL_FAILURE",
                "error": "index_rejected",
                **last,
                "latency_s": round(time.perf_counter() - started, 3),
            }
        repository_id = str(body.get("repository_id") or repository_id)
        generation_id = str(body.get("generation_id") or generation_id)
        action = body.get("action")
        if action == "serve":
            return {
                "status": "RETRIEVAL_SUCCESS",
                "repository_id": repository_id,
                "generation_id": generation_id,
                "action": action,
                "attempts": attempt + 1,
                "latency_s": round(time.perf_counter() - started, 3),
                "message": body.get("message"),
            }
        if action not in {"wait", "index"}:
            return {
                "status": "RETRIEVAL_FAILURE",
                "error": f"unexpected_action:{action}",
                "repository_id": repository_id,
                **last,
                "latency_s": round(time.perf_counter() - started, 3),
            }
        time.sleep(poll_interval_s)
    return {
        "status": "RETRIEVAL_FAILURE",
        "error": "index_timeout",
        "repository_id": repository_id,
        **last,
        "latency_s": round(time.perf_counter() - started, 3),
    }


def ask_http(
    opener: urllib.request.OpenerDirector,
    base: str,
    *,
    repository_id: str,
    user_id: str,
    question: str,
    model: str | None = "auto",
    provider: str | None = "cursor",
    timeout: float = 600,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "repository_id": repository_id,
        "user_id": user_id,
        "question": question,
    }
    if model:
        payload["model"] = model
    if provider:
        payload["provider"] = provider
    started = time.perf_counter()
    status, body = _request(
        opener,
        "POST",
        f"{base.rstrip('/')}/api/v1/ask",
        payload,
        timeout=timeout,
    )
    latency = round(time.perf_counter() - started, 3)
    if status == 503:
        return {
            "status": "PROVIDER_FAILURE",
            "http_status": status,
            "body": body,
            "latency_s": latency,
        }
    if status >= 400:
        detail = body.get("detail") if isinstance(body, dict) else body
        kind = "RETRIEVAL_FAILURE"
        if isinstance(detail, str) and "provider" in detail.lower():
            kind = "PROVIDER_FAILURE"
        return {
            "status": kind,
            "http_status": status,
            "body": body,
            "latency_s": latency,
        }
    if not isinstance(body, dict):
        return {"status": "RETRIEVAL_FAILURE", "http_status": status, "body": body, "latency_s": latency}
    answer = str(body.get("answer") or "")
    citations = body.get("citations") or []
    return {
        "status": "HTTP_API_SUCCESS",
        "http_status": status,
        "latency_s": latency,
        "repository_id": body.get("repository_id"),
        "generation_id": body.get("generation_id"),
        "provider": body.get("provider"),
        "model": body.get("model"),
        "action": body.get("action"),
        "answer": answer,
        "citations": citations,
        "message": body.get("message"),
        "live_provider": bool(body.get("provider") == "cursor" and answer),
    }


def validate_ask_result(scenario: dict, ask: dict[str, Any]) -> dict[str, Any]:
    if ask.get("status") != "HTTP_API_SUCCESS":
        return {
            "answer_validated": False,
            "retrieval_success": ask.get("status") == "RETRIEVAL_SUCCESS",
            "live_provider_success": False,
            "reason": ask.get("status"),
        }
    facts = score_answer_facts(scenario, ask.get("answer") or "")
    cites = ask.get("citations") or []
    cite_paths = []
    for item in cites:
        if isinstance(item, dict):
            cite_paths.append(str(item.get("path") or item.get("relative_path") or ""))
        else:
            cite_paths.append(str(item))
    must = scenario.get("must_cite_paths") or []
    cited = 0
    for path in must:
        leaf = path.rsplit("/", 1)[-1].lower()
        blob = " ".join(cite_paths).lower() + "\n" + (ask.get("answer") or "").lower()
        if path.lower() in blob or leaf in blob:
            cited += 1
    coverage = cited / len(must) if must else 1.0
    path_ok = facts.get("path_hit_rate", 0) >= 0.75 or facts.get("abstention_ok") is True
    return {
        "answer_validated": bool(path_ok and ask.get("live_provider")),
        "retrieval_success": True,
        "live_provider_success": bool(ask.get("live_provider")),
        "facts": facts,
        "citation_coverage": round(coverage, 4),
        "citation_count": len(cites),
        "must_cite": len(must),
    }


def run_http_ask_evaluation(
    *,
    base: str = DEFAULT_BASE,
    model: str = "auto",
    scenario_ids: list[str] | None = None,
    index: bool = True,
) -> dict[str, Any]:
    health_row = health(base)
    if not health_row["ok"]:
        return {
            "status": "EVALUATION_NOT_RUN",
            "reason": "api_unhealthy",
            "health": health_row,
        }

    opener = _opener()
    client_id = ensure_client(opener, base)
    scenarios = load_scenarios()
    if scenario_ids:
        wanted = set(scenario_ids)
        scenarios = [row for row in scenarios if row["id"] in wanted]

    results: dict[str, Any] = {}
    repos: dict[str, Any] = {}

    for scenario in scenarios:
        sid = scenario["id"]
        fixture = SCENARIO_REPOS.get(sid)
        if not fixture:
            results[sid] = {"status": "EVALUATION_NOT_RUN", "reason": "no_fixture_mapping"}
            continue
        repo_url = f"{FIXTURE_GIT_BASE.rstrip('/')}/{fixture}.git"
        if index or fixture not in repos:
            indexed = index_repository(opener, base, repo_url=repo_url, user_id=client_id)
            repos[fixture] = indexed
            if indexed.get("status") != "RETRIEVAL_SUCCESS":
                results[sid] = {
                    "status": "RETRIEVAL_FAILURE",
                    "index": indexed,
                    "repo_url": repo_url,
                }
                continue
        else:
            indexed = repos[fixture]

        ask = ask_http(
            opener,
            base,
            repository_id=indexed["repository_id"],
            user_id=client_id,
            question=scenario["question"],
            model=model,
        )
        validation = validate_ask_result(scenario, ask)
        results[sid] = {
            "status": ask.get("status"),
            "repo_url": repo_url,
            "index": {k: v for k, v in indexed.items() if k != "body"},
            "ask": {k: v for k, v in ask.items() if k != "answer"},
            "answer_preview": (ask.get("answer") or "")[:600],
            "validation": validation,
            "classifications": {
                "HTTP_API_SUCCESS": ask.get("status") == "HTTP_API_SUCCESS",
                "LIVE_PROVIDER_SUCCESS": validation.get("live_provider_success"),
                "RETRIEVAL_SUCCESS": validation.get("retrieval_success"),
                "ANSWER_VALIDATED": validation.get("answer_validated"),
                "PROVIDER_FAILURE": ask.get("status") == "PROVIDER_FAILURE",
                "RETRIEVAL_FAILURE": ask.get("status") == "RETRIEVAL_FAILURE",
            },
        }

    return {
        "status": "HTTP_API_SUCCESS" if health_row["ok"] else "EVALUATION_NOT_RUN",
        "base_url": base,
        "model": model,
        "health": health_row,
        "client_id_prefix": client_id[:8],
        "results": results,
        "repos": {name: {k: v for k, v in row.items() if k != "body"} for name, row in repos.items()},
    }


def probe_http_errors(base: str = DEFAULT_BASE) -> dict[str, Any]:
    opener = _opener()
    client_id = ensure_client(opener, base)
    cases: dict[str, Any] = {}

    status, body = _request(opener, "POST", f"{base.rstrip('/')}/api/v1/ask", {}, timeout=30)
    cases["missing_fields"] = {"http_status": status, "detail_type": type(body).__name__}

    status, body = _request(
        opener,
        "POST",
        f"{base.rstrip('/')}/api/v1/ask",
        {
            "repository_id": "00000000-0000-4000-8000-000000000000",
            "user_id": client_id,
            "question": "trace anything",
        },
        timeout=60,
    )
    cases["invalid_repository"] = {
        "http_status": status,
        "detail": body.get("detail") if isinstance(body, dict) else body,
    }

    # Provider unavailable: temporarily cannot test from outside without mutating API env.
    cases["provider_unavailable_note"] = (
        "Exercise by stopping the host bridge; API returns HTTP 503 with generic detail."
    )
    return cases
