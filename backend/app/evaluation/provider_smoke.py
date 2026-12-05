"""Staged Cursor provider smoke tests (Phase B.4).

Classifies failures precisely for diagnostics. Does not print secrets.
Public API responses remain the generic LLMProviderError / HTTP 503 contract.
"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlparse

from app.services.llm.base import LLMProviderError
from app.services.llm.cursor_bridge import bridge_endpoint
from app.services.llm.cursor_provider import CursorProvider
from app.services.llm.llm_factory import LLMFactory

# Diagnostic codes for evaluation (not a parallel production error taxonomy).
BRIDGE_UNAVAILABLE = "BRIDGE_UNAVAILABLE"
CONNECTION_REFUSED = "CONNECTION_REFUSED"
CONNECTION_TIMEOUT = "CONNECTION_TIMEOUT"
AUTHENTICATION_FAILURE = "AUTHENTICATION_FAILURE"
MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
REQUEST_REJECTED = "REQUEST_REJECTED"
RESPONSE_PARSE_FAILURE = "RESPONSE_PARSE_FAILURE"
PROVIDER_SUCCESS = "PROVIDER_SUCCESS"
EVALUATION_NOT_RUN = "EVALUATION_NOT_RUN"


@dataclass
class StageResult:
    stage: str
    status: str
    detail: str = ""
    latency_s: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _redacted_bridge_config() -> dict[str, Any]:
    url = os.getenv("CURSOR_BRIDGE_URL", "").strip()
    token = os.getenv("CURSOR_BRIDGE_TOKEN", "")
    parsed = urlparse(url) if url else None
    return {
        "llm_provider": os.getenv("LLM_PROVIDER") or "",
        "cursor_model": os.getenv("CURSOR_MODEL") or "",
        "bridge_url_configured": bool(url),
        "bridge_host": parsed.hostname if parsed else None,
        "bridge_port": parsed.port if parsed else None,
        "bridge_token_configured": len(token) >= 16,
        "bridge_token_length": len(token) if token else 0,
        "cursor_api_key_configured": bool(os.getenv("CURSOR_API_KEY", "").strip()),
        "app_env": os.getenv("APP_ENV") or "",
    }


def probe_tcp(host: str, port: int, *, timeout: float = 2.0) -> StageResult:
    started = time.perf_counter()
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return StageResult(
            "tcp_connection",
            PROVIDER_SUCCESS,
            f"{host}:{port} open",
            round(time.perf_counter() - started, 3),
        )
    except ConnectionRefusedError:
        return StageResult(
            "tcp_connection",
            CONNECTION_REFUSED,
            f"{host}:{port} refused",
            round(time.perf_counter() - started, 3),
        )
    except TimeoutError:
        return StageResult(
            "tcp_connection",
            CONNECTION_TIMEOUT,
            f"{host}:{port} timeout",
            round(time.perf_counter() - started, 3),
        )
    except OSError as exc:
        return StageResult(
            "tcp_connection",
            BRIDGE_UNAVAILABLE,
            f"{type(exc).__name__}",
            round(time.perf_counter() - started, 3),
        )
    finally:
        sock.close()


def probe_bridge_health(url: str, *, timeout: float = 3.0) -> StageResult:
    started = time.perf_counter()
    if not url.strip():
        return StageResult("bridge_health", BRIDGE_UNAVAILABLE, "CURSOR_BRIDGE_URL unset")
    parsed = urlparse(url.strip())
    health = f"http://{parsed.hostname}:{parsed.port}/health"
    try:
        with urllib.request.urlopen(health, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
        if response.status == 200 and body.get("status") == "ok":
            return StageResult(
                "bridge_health",
                PROVIDER_SUCCESS,
                "ok",
                round(time.perf_counter() - started, 3),
            )
        return StageResult(
            "bridge_health",
            BRIDGE_UNAVAILABLE,
            f"unexpected body keys={list(body)[:6]}",
            round(time.perf_counter() - started, 3),
        )
    except urllib.error.HTTPError as exc:
        return StageResult(
            "bridge_health",
            BRIDGE_UNAVAILABLE,
            f"http_{exc.code}",
            round(time.perf_counter() - started, 3),
        )
    except ConnectionRefusedError:
        return StageResult(
            "bridge_health",
            CONNECTION_REFUSED,
            "refused",
            round(time.perf_counter() - started, 3),
        )
    except TimeoutError:
        return StageResult(
            "bridge_health",
            CONNECTION_TIMEOUT,
            "timeout",
            round(time.perf_counter() - started, 3),
        )
    except OSError as exc:
        detail = "refused" if getattr(exc, "errno", None) == 111 else type(exc).__name__
        status = CONNECTION_REFUSED if detail == "refused" else BRIDGE_UNAVAILABLE
        return StageResult("bridge_health", status, detail, round(time.perf_counter() - started, 3))
    except (json.JSONDecodeError, UnicodeError):
        return StageResult(
            "bridge_health",
            RESPONSE_PARSE_FAILURE,
            "invalid_json",
            round(time.perf_counter() - started, 3),
        )


def classify_bridge_http_error(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in {401, 403}:
            return AUTHENTICATION_FAILURE
        if exc.code == 400:
            return REQUEST_REJECTED
        if exc.code == 503:
            return MODEL_UNAVAILABLE
        return BRIDGE_UNAVAILABLE
    if isinstance(exc, TimeoutError):
        return CONNECTION_TIMEOUT
    if isinstance(exc, ConnectionRefusedError):
        return CONNECTION_REFUSED
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ConnectionRefusedError):
            return CONNECTION_REFUSED
        if isinstance(reason, TimeoutError):
            return CONNECTION_TIMEOUT
        if isinstance(reason, OSError) and getattr(reason, "errno", None) == 111:
            return CONNECTION_REFUSED
        return BRIDGE_UNAVAILABLE
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 111:
        return CONNECTION_REFUSED
    if isinstance(exc, (json.JSONDecodeError, UnicodeError)):
        return RESPONSE_PARSE_FAILURE
    return BRIDGE_UNAVAILABLE


def probe_bridge_generate(
    *,
    model: str | None = None,
    timeout: float | None = None,
) -> StageResult:
    """POST a minimal packet through CursorProvider bridge path."""
    started = time.perf_counter()
    url = os.getenv("CURSOR_BRIDGE_URL", "").strip()
    token = os.getenv("CURSOR_BRIDGE_TOKEN", "")
    if not url:
        return StageResult("bridge_generate", BRIDGE_UNAVAILABLE, "CURSOR_BRIDGE_URL unset")
    if len(token) < 16:
        return StageResult("bridge_generate", AUTHENTICATION_FAILURE, "bridge token missing or short")
    try:
        bridge_endpoint(url)
    except LLMProviderError:
        return StageResult("bridge_generate", REQUEST_REJECTED, "bridge url rejected by policy")

    provider = CursorProvider(model=model, timeout=timeout)
    # Ensure bridge path is used.
    os.environ["CURSOR_BRIDGE_URL"] = url
    try:
        text = provider.generate("Be terse.", "Reply with exactly the word READY.", 32)
    except LLMProviderError as exc:
        # Re-probe to distinguish refused vs auth without leaking secrets.
        parsed = urlparse(url)
        tcp = probe_tcp(parsed.hostname or "127.0.0.1", int(parsed.port or 8765))
        if tcp.status != PROVIDER_SUCCESS:
            return StageResult(
                "bridge_generate",
                tcp.status,
                "provider unavailable after tcp failure",
                round(time.perf_counter() - started, 3),
            )
        health = probe_bridge_health(url)
        # Auth check: wrong token against healthy bridge.
        bad = _auth_probe(url, timeout=timeout or 30.0)
        if bad == AUTHENTICATION_FAILURE:
            return StageResult(
                "bridge_generate",
                AUTHENTICATION_FAILURE,
                "authorized request failed; token may be wrong or model failed",
                round(time.perf_counter() - started, 3),
            )
        return StageResult(
            "bridge_generate",
            MODEL_UNAVAILABLE if health.status == PROVIDER_SUCCESS else BRIDGE_UNAVAILABLE,
            "LLMProviderError",
            round(time.perf_counter() - started, 3),
            meta={"health": health.status},
        )
    except Exception as exc:  # pragma: no cover
        return StageResult(
            "bridge_generate",
            classify_bridge_http_error(exc),
            type(exc).__name__,
            round(time.perf_counter() - started, 3),
        )

    if not isinstance(text, str) or not text.strip():
        return StageResult(
            "bridge_generate",
            RESPONSE_PARSE_FAILURE,
            "empty result",
            round(time.perf_counter() - started, 3),
        )
    return StageResult(
        "bridge_generate",
        PROVIDER_SUCCESS,
        "ok",
        round(time.perf_counter() - started, 3),
        meta={"response_chars": len(text), "model": provider.model},
    )


def _auth_probe(url: str, *, timeout: float) -> str | None:
    """Return AUTHENTICATION_FAILURE if a deliberately bad token gets 401."""
    try:
        endpoint = bridge_endpoint(url)
    except LLMProviderError:
        return None
    payload = json.dumps(
        {
            "system_message": "x",
            "user_message": "y",
            "max_output_tokens": 8,
            "model": "auto",
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Authorization": "Bearer intentionally-invalid-token",
            "Content-Type": "application/json",
            "Content-Length": str(len(payload)),
        },
    )
    try:
        urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return AUTHENTICATION_FAILURE
    except Exception:
        return None
    return None


def probe_direct_cli(*, model: str | None = None, timeout: float | None = None) -> StageResult:
    """Invoke Cursor CLI in-process with bridge env cleared for this call only."""
    started = time.perf_counter()
    saved_url = os.environ.pop("CURSOR_BRIDGE_URL", None)
    saved_token = os.environ.pop("CURSOR_BRIDGE_TOKEN", None)
    try:
        provider = CursorProvider(model=model or os.getenv("CURSOR_MODEL") or "auto", timeout=timeout)
        text = provider.generate("Be terse.", "Reply with exactly the word READY.", 32)
    except LLMProviderError:
        return StageResult(
            "direct_cli",
            MODEL_UNAVAILABLE,
            "LLMProviderError",
            round(time.perf_counter() - started, 3),
        )
    except OSError as exc:
        return StageResult(
            "direct_cli",
            MODEL_UNAVAILABLE,
            type(exc).__name__,
            round(time.perf_counter() - started, 3),
        )
    finally:
        if saved_url is not None:
            os.environ["CURSOR_BRIDGE_URL"] = saved_url
        if saved_token is not None:
            os.environ["CURSOR_BRIDGE_TOKEN"] = saved_token

    if not isinstance(text, str) or not text.strip():
        return StageResult(
            "direct_cli",
            RESPONSE_PARSE_FAILURE,
            "empty result",
            round(time.perf_counter() - started, 3),
        )
    return StageResult(
        "direct_cli",
        PROVIDER_SUCCESS,
        "ok",
        round(time.perf_counter() - started, 3),
        meta={"response_chars": len(text), "model": provider.model},
    )


def run_provider_smoke(*, include_generate: bool = True, model: str | None = None) -> dict[str, Any]:
    config = _redacted_bridge_config()
    stages: list[StageResult] = []
    url = os.getenv("CURSOR_BRIDGE_URL", "").strip()
    parsed = urlparse(url) if url else None
    host = parsed.hostname if parsed else "127.0.0.1"
    port = parsed.port if parsed else 8765

    stages.append(
        StageResult(
            "bridge_process_config",
            PROVIDER_SUCCESS if config["bridge_url_configured"] else BRIDGE_UNAVAILABLE,
            "configured" if config["bridge_url_configured"] else "bridge url unset",
            meta={"lifecycle": "manual host process; compose does not start bridge"},
        )
    )
    if config["bridge_url_configured"]:
        stages.append(probe_tcp(host or "127.0.0.1", int(port or 8765)))
        stages.append(probe_bridge_health(url))
        if include_generate and stages[-1].status == PROVIDER_SUCCESS:
            stages.append(probe_bridge_generate(model=model))
        elif include_generate:
            stages.append(
                StageResult(
                    "bridge_generate",
                    EVALUATION_NOT_RUN,
                    "skipped because health failed",
                )
            )
    else:
        stages.append(StageResult("tcp_connection", EVALUATION_NOT_RUN, "no bridge url"))
        stages.append(StageResult("bridge_health", EVALUATION_NOT_RUN, "no bridge url"))
        stages.append(StageResult("bridge_generate", EVALUATION_NOT_RUN, "no bridge url"))

    if include_generate:
        stages.append(probe_direct_cli(model=model))

    overall = PROVIDER_SUCCESS
    for stage in stages:
        if stage.stage in {"bridge_generate", "direct_cli"} and stage.status == PROVIDER_SUCCESS:
            continue
        if stage.status not in {PROVIDER_SUCCESS, EVALUATION_NOT_RUN} and stage.stage.startswith("bridge"):
            overall = stage.status
            break
    # Prefer reporting success if either path works when documenting availability.
    path_success = {
        "bridge": any(s.stage == "bridge_generate" and s.status == PROVIDER_SUCCESS for s in stages),
        "direct_cli": any(s.stage == "direct_cli" and s.status == PROVIDER_SUCCESS for s in stages),
    }
    return {
        "config": config,
        "stages": [stage.as_dict() for stage in stages],
        "path_success": path_success,
        "factory_provider": type(LLMFactory.create_provider(model=model)).__name__,
        "overall_bridge_status": overall,
    }
