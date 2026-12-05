# Phase B.4 — Live answer reliability and provider path validation

**Status:** Complete for provider diagnosis + live model answer scoring on B.3 ground truth.  
**HTTP `/api/v1/ask`:** `EVALUATION_NOT_RUN` (API process not listening on `:8000`).  
**No commit/tag/push.**

Artifacts:

- `evaluation/phase-b4-live-latest.json`
- `evaluation/phase-b4-adversarial-answer.txt`
- Harness: `backend/app/evaluation/provider_smoke.py`, `live_ask_eval.py`
- Tests: `backend/tests/test_provider_smoke.py`

Status vocabulary used below: `LIVE_PROVIDER_SUCCESS` | `PROVIDER_FAILURE` | `EVALUATION_NOT_RUN` | `DETERMINISTIC_TEST_RESULT`.

---

## 1. Provider architecture and actual execution path

```text
Browser / curl
    → POST /api/v1/ask  (FastAPI, host network docker OR local uvicorn)   [API not running in this session]
        → RefreshService.ask → AnswerService.answer
            → retrieve / expand / pack evidence
            → LLMFactory.create_provider() → CursorProvider
                ├─ if CURSOR_BRIDGE_URL set:
                │     HTTP POST http://127.0.0.1:8765/v1/generate
                │       Authorization: Bearer $CURSOR_BRIDGE_TOKEN
                │       → host process: python -m app.services.llm.cursor_bridge
                │           → agent --print --mode ask --sandbox … --model …
                └─ else:
                      CursorProvider runs `agent` in-process (same ask flags)
```

| Question | Finding |
| --- | --- |
| Who starts the bridge? | **Operator**, manually (`PYTHONPATH=backend .venv/bin/python -m app.services.llm.cursor_bridge`). Compose does **not** start it. |
| Where does the bridge run? | Host loopback `CURSOR_BRIDGE_HOST`/`PORT` (default `127.0.0.1:8765`). |
| Where does the API run? | Designed as Docker `network_mode: host` (`docker-compose.yml`) or host process; **neither was up** during B.4 (`:8000` refused). |
| Network namespaces | With host networking, API and bridge share the host netns, so `127.0.0.1:8765` is correct. No `host.docker.internal` substitution is required for the accepted compose profile. |
| Address actually used | From `.env`: `CURSOR_BRIDGE_URL=http://127.0.0.1:8765`. |
| Lifecycle | **Continuous** manual process for the session; not on-demand per request. |

Phase B.3 eval process was a **host** Python venv with `.env` loaded — same loopback as the bridge. Topology mismatch was **not** the failure mode.

---

## 2. Root cause of the Phase B.3 bridge failure

| Classification | Evidence |
| --- | --- |
| **`CONNECTION_REFUSED`** | TCP connect to `127.0.0.1:8765` failed with errno 111 while bridge process was absent. |
| Not auth | Token present (length 43 ≥ 16). |
| Not wrong host for this topology | Host-to-host loopback is the documented design. |
| Not model outage | Direct CLI (`CURSOR_BRIDGE_URL` cleared) returned `PROVIDER_SUCCESS` immediately. |

**Root cause:** the Cursor bridge host process was not running. Phase B.3 treated that as a blocked live evaluation (correct) but did not start the bridge.

Secondary lifecycle hazard found while starting the bridge:

- Unquoted `APP_NAME=… Intelligence …` in `.env` / `.env.example` breaks `set -a; . ./.env` (`Intelligence: command not found`). **Fixed** by quoting in `.env` and `.env.example`.

---

## 3. Direct CLI versus bridge results

Smoke (`run_provider_smoke(model="auto")`) after starting the bridge:

| Path | Status | Latency (approx.) |
| --- | --- | --- |
| Bridge `/health` | `PROVIDER_SUCCESS` | &lt;0.1s |
| Bridge generate via `CursorProvider` | `LIVE_PROVIDER_SUCCESS` / `PROVIDER_SUCCESS` | ~21s |
| Direct CLI via `CursorProvider` | `PROVIDER_SUCCESS` | ~16s |

Both return usable model text. Model selection (`auto` / `composer-2.5-fast`) and host `agent` login are consistent. Production still prefers the bridge when `CURSOR_BRIDGE_URL` is set (Docker API keeps CLI login on the host). **No silent production path switch.**

---

## 4. Fixes and regression tests

| Fix | Kind | Test |
| --- | --- | --- |
| Start bridge for evaluation | Operational | Smoke stages pass |
| Quote `APP_NAME` in `.env` / `.env.example` | Lifecycle | `test_app_name_is_quoted_in_env_example` |
| `LLMProviderError.failure_kind` on bridge errors | Diagnostics (HTTP detail unchanged) | `test_connection_refused_kind`, `test_short_token_is_authentication_failure` |
| `CURSOR_SANDBOX=native` still passes `--sandbox` | CLI flag regression | `test_native_sandbox_env_still_passes_sandbox_flag` |
| Provider smoke + live ask harness | Evaluation | `provider_smoke.py`, `live_ask_eval.py` |

Public `/ask` still returns generic HTTP 503 `"the model provider is unavailable"` on provider errors (`DETERMINISTIC_TEST_RESULT` / existing ask route contract).

---

## 5. Live `/ask` evaluation results

| Layer | Status |
| --- | --- |
| HTTP `POST /api/v1/ask` | **`EVALUATION_NOT_RUN`** — nothing listening on `127.0.0.1:8000` |
| Live CursorProvider + production-style execution-trace prompt + fixture evidence | **`LIVE_PROVIDER_SUCCESS`** for scenarios A–D and E adversarial |

HTTP full-stack ask (Postgres/Qdrant/Neo4j + indexed generation + API) was not brought up in this phase. Live answer quality below uses the **same provider** `/ask` would call, with B.3 ground-truth fixture evidence packets.

---

## 6. Final-answer accuracy (live model)

Model: `auto` via bridge-backed `CursorProvider`.

| Scenario | Status | Path hit rate | Start mentioned | Forbidden noise |
| --- | --- | --- | --- | --- |
| A TypeScript | `LIVE_PROVIDER_SUCCESS` | 1.00 (5/5) | yes | 0 |
| B Python | `LIVE_PROVIDER_SUCCESS` | 1.00 (4/4) | yes | 0 |
| C Go | `LIVE_PROVIDER_SUCCESS` | 1.00 (3/3) | yes | 0 |
| D Cross-stack | `LIVE_PROVIDER_SUCCESS` | 1.00 (4/4) | yes | 0 |
| E Adversarial | `LIVE_PROVIDER_SUCCESS` | abstention_ok | n/a | bare create/execute unbound |

Cross-stack answers used protocol-aware wording (HTTP / handler) without treating ROUTES_TO as a function CALL in the sampled output.

---

## 7. Citation correctness

| Scenario | Citation coverage (must_cite_paths mentioned) |
| --- | --- |
| A | 1.00 |
| B | 1.00 |
| C | 1.00 |
| D | 1.00 |

Citations point at implementation paths from the evidence packet. This is path-mention scoring, not full claim-validator E-id scoring (packet used file-path excerpts without packed E-aliases).

---

## 8. Model variability

Scenario A, two identical runs (`model=auto`, same evidence):

| Metric | Value |
| --- | --- |
| Successful runs | 2 |
| Path hit rates | 1.0, 1.0 |
| Hit-rate delta | 0.0 |
| Material factual divergence | **false** |

Wording may differ; factual hop coverage did not.

---

## 9. Provider failure behavior

Forced outage: `CURSOR_BRIDGE_URL=http://127.0.0.1:9` with a valid-length token.

| Check | Result |
| --- | --- |
| Exception | `LLMProviderError("the model provider is unavailable")` |
| `failure_kind` | `CONNECTION_REFUSED` |
| Fabricated answer | **No** |
| Distinct from retrieval failure | Yes (raised before/at generate; ask maps to 503, not 4xx retrieval) |

---

## 10. Remaining limitations

1. **HTTP `/api/v1/ask` not exercised** — API and data services were down (`EVALUATION_NOT_RUN`).
2. Live answers used fixture evidence packets, not a freshly indexed generation in Postgres/Neo4j.
3. Citation scoring is path-based, not packed evidence-id claim validation.
4. Bridge remains a **manual** dependency; process absence recurs as `CONNECTION_REFUSED`.
5. Compose host-network assumption may not hold on non-Linux Docker; not re-tested here.
6. IDE-injected `CURSOR_SANDBOX=native` previously dropped `--sandbox`; now passed through — confirm CLI accepts `native` on all hosts.

---

## Acceptance

| Criterion | Result |
| --- | --- |
| Provider path understood | **Yes** |
| B.3 bridge failure root cause | **`CONNECTION_REFUSED` — bridge not running** |
| Live model exercised | **Yes** (`LIVE_PROVIDER_SUCCESS` on A–E) |
| Answers vs ground truth | **Yes** (path hit rate 1.0 on A–D; honest abstention on E) |
| Citation / factual consistency | **Measured** (incl. A variability) |
| Provider vs retrieval failures distinguishable | **Yes** |

Phase B.4 does **not** claim a completed HTTP `/ask` end-to-end milestone while the API remains down. It does claim the bridge failure is explained, both provider paths work when the bridge is up, and live model answers match hand-authored execution paths on the B.3 fixtures.
