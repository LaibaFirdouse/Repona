# Phase B.3 — End-to-end execution-trace reliability

**Status:** Complete (evaluation + targeted hardening). No commit/tag/push.  
**Principle:** Correct traces beat long traces. Ambiguous and unsupported paths must abstain honestly.

Deterministic results: `evaluation/phase-b3-deterministic-latest.json`  
Live attempt log: `evaluation/phase-b3-live-latest.json`

---

## 1. End-to-end architecture flow

Production path (`AnswerService._answer_events` in `backend/app/retrieval/answer.py`):

1. **Intent** — `route_question` / `classify_intent` → `execution_trace` when flow/trace cues match (`question_intent.py`).
2. **Capability profile** — `load_capability_profile(db, generation)` from persisted capability report; foreign generation IDs rejected.
3. **Investigation plan** — `build_investigation_plan` + `ground_investigation_plan` select stages/strategies from question + capability (`execution_trace.py`).
4. **Retrieval lanes** — lexical / symbol / vector (lazy materialisation as configured).
5. **Neo4j graph edges** — `_edges` multi-hop via `CALLS`/`REFERENCES`/`ROUTES_TO` (`graph_expand.next_symbol_frontier`); `allow_edge` admits protocol edges.
6. **Neighbor span materialisation** — graph neighbours become chunk choices; missing bodies may lazy-materialise.
7. **Seed / enrich / sibling expand** — investigation seeds, body enrichment, multipart symbol parts.
8. **Snapshot hydration** — `_load_span_text` from source revision snapshot (generation-scoped).
9. **Execution-trace expand** — up to 3 passes of `expand_execution_trace_evidence`:
   - resolved `CALLS` edges → follow targets
   - protocol `ROUTES_TO` edges → follow handlers (not treated as CALLS)
   - HTTP strings in loaded spans → route adapters (when DB available)
   - observed call sites → unique catalogue definitions only
10. **Stage ordering** — `order_spans_by_execution_stage`.
11. **Pack / budget** — `pack_evidence` with required symbol ids; citations via evidence aliases.
12. **LLM answer** — Cursor (or configured) provider + `execution_trace_prompt_suffix`; claim review on cited ids.

### Planner vs resolver mismatch (audited)

| Planner belief | Resolver reality | Handling |
| --- | --- | --- |
| `follow_verified_calls` when calls SUPPORTED/PARTIAL | Only `resolved` CALLS followed | Honest; unresolved recorded |
| `follow_protocol_links` | ROUTES_TO `protocol` edges | **Fixed in B.3** — previously dropped by `allow_edge` |
| Go package CALLS | Were unresolved despite IMPORTS | **Fixed** — Go namespace bindings + `go_module` in import scope |
| Unsupported language | No CALLS | Strategies collapse; expand abstains |

---

## 2. Evaluation methodology

Three layers scored separately against hand-authored paths in  
`backend/tests/fixtures/ground_truth/e2e/execution_paths.json`:

| Layer | What is scored |
| --- | --- |
| **Graph** | Resolved CALLS / protocol ROUTES_TO cover expected hops; forbidden symbols absent |
| **Evidence** | Seed + expand (+ optional full graph hops) cover expected implementation symbols |
| **Final answer** | Live LLM citations/claims when provider available |

**Ablation:** same draft, question, and plan; `use_graph=True` vs `False` (no CALLS/ROUTES_TO GraphEdges).

Harness: `backend/app/evaluation/execution_trace_eval.py`  
Tests: `backend/tests/test_execution_trace_e2e.py`

---

## 3. Ground-truth scenarios

| ID | Fixture | Language | Path summary |
| --- | --- | --- | --- |
| A | `execution_flow` | TypeScript | UI → ROUTES_TO → POST → createStudyPlan → generateTasks / savePlan |
| B | `fastapi_orders` | Python | submit_customer_order → place_customer_order → inventory + persist |
| C | `go_warehouse` | Go | stockHandler → StockLevels → CountBins |
| D | `cross_stack_shipment` | Mixed | onDispatch → enqueueParcel → ROUTES_TO create_shipment → reserve_tracking_code |
| E | `adversarial_rels` | TypeScript | Bare `create`/`execute` must stay unresolved |
| E | `unsupported_cobol` | COBOL | No fabricated CALLS |

---

## 4. Graph correctness results (deterministic)

| Scenario | Start symbol | Graph P | Graph R | FP | Notes |
| --- | --- | --- | --- | --- | --- |
| A TypeScript | `onGenerate` ✓ | 1.00 | 1.00 | 0 | |
| B Python | `submit_customer_order` ✓ | 1.00 | 1.00 | 0 | |
| C Go | `stockHandler` ✓ | 1.00 | 1.00 | 0 | After Go namespace fix |
| D Cross-stack | `onDispatch` ✓ | 1.00 | 1.00 | 0 | `protocol_present` |
| E Adversarial | n/a abstain | 1.00 | 1.00 | 0 | bare create/execute unresolved |
| E COBOL | n/a abstain | 1.00 | 1.00 | 0 | no fabricated CALLS |

Denominators are small fixture path lengths (3–5 hops). These are **not** production corpus scores.

---

## 5. Evidence-packet correctness results

| Scenario | Evidence recall (graph ON) | Evidence recall (graph OFF) | Δ recall |
| --- | --- | --- | --- |
| A | 1.00 | 0.20 | +0.80 |
| B | 1.00 | 0.25 | +0.75 |
| C | 1.00 | 0.33 | +0.67 |
| D | 1.00 | 0.25 | +0.75 |
| E adversarial | 1.00 (abstain) | 1.00 | 0 |
| E COBOL | 1.00 (abstain) | 1.00 | 0 |

Graph-off retains the seed symbol only; graph-on recovers the rest of the authored path.  
Noise (`must_not_include`) FP = 0 on all positive scenarios.

Offline expand stubs DB chunk picks; production always has Postgres. Graph membership is therefore the primary measured signal here.

---

## 6. Live LLM answer results

**Provider attempt:** `CursorProvider` / configured model (`composer-2.5-fast` / `auto`).

| Outcome | Detail |
| --- | --- |
| Status | **`provider_failure`** |
| Cause | `CURSOR_BRIDGE_URL=http://127.0.0.1:8765` bridge unavailable; no successful fallback in this environment |
| Mock used? | **No** — failures recorded separately from retrieval quality |

Final-answer citation/claim metrics are therefore **not scored** for B.3. Deterministic graph + evidence layers still stand.

To re-run live when the bridge/CLI is healthy:

```bash
PYTHONPATH=backend .venv/bin/python -c \
  "from app.evaluation.execution_trace_eval import try_live_answer, load_scenarios; print(try_live_answer(load_scenarios()[0]['question'], load_scenarios()[0]['must_cite_paths'], fixture='execution_flow'))"
```

---

## 7. Graph-versus-no-graph comparison

On scenarios A–D, relationship expansion **measurably improves** execution-path evidence recall (+0.67 to +0.80) without increasing forbidden-symbol noise in these fixtures.

Graph-off is not “wrong”; it is incomplete — typically only the starting symbol. That matches the product goal: relationships should pull implementation bodies, not invent hops.

Latency of offline expand is negligible (&lt;10 ms); production Neo4j + materialisation cost is outside this fixture harness.

---

## 8. Citation and claim-validation results

| Source | Result |
| --- | --- |
| Deterministic pack tests (existing `test_execution_trace.py`) | Required call-site symbols survive pack; partial-trace claims need real evidence ids |
| Live citations | **Not measured** (provider failure) |
| Unsupported-claim rate (live) | n/a |

---

## 9. Generation and lazy-materialisation results

| Check | Result |
| --- | --- |
| Foreign capability generation on expand | `stop_reason=capability_generation_mismatch`; no follow-up choices (`test_execution_trace_e2e`) |
| Neo4j edge query filters | `index_generation_id` + `writer_epoch` (unchanged) |
| Lazy materialisation | Unchanged; graph neighbour materialise errors recorded in trace, do not rewrite relationship identity |
| Repeated offline assemble | Stable edge resolutions on fixtures |

Full DB+Qdrant lazy round-trip was not re-driven in B.3 beyond existing unit coverage; no regression introduced in hydrate/materialise paths.

---

## 10. Failure analysis and fixes

| Defect | Stage | Fix | Regression |
| --- | --- | --- | --- |
| `allow_edge` dropped `ROUTES_TO` | Neo4j → spans | Admit symbol↔symbol protocol edges; rank in `EDGE_ORDER` | `test_execution_trace_e2e` |
| Frontier ignored protocol hops | Multi-hop `_edges` | `ROUTES_TO`+`protocol` extends frontier | same |
| Expand ignored index ROUTES_TO | `expand_execution_trace_evidence` | Follow protocol edges when strategy enabled | same |
| Go package CALLS unresolved | Resolver | Go import bindings + pass `go_module` into import scope; multi-file namespace paths | Go warehouse scenario |
| FastAPI router typo `APIRouter(...))` | Fixture | Corrected `fastapi_orders` router | existing FastAPI tests |
| E2E manifest broke B.2 `evaluate_all` glob | Eval layout | Moved under `ground_truth/e2e/` | B.2 suite green |

---

## 11. Remaining limitations

1. Live LLM validation blocked by unavailable Cursor bridge in this environment.
2. Evidence-layer offline scoring approximates production expand (no real chunk DB).
3. Fixture paths are small; scores do not generalise to large monorepos.
4. Java / Rust / C# still lack verified CALLS (abstention preserved).
5. ROUTES_TO byte-range provenance still incomplete.
6. Soft HTTP text matching still depends on route adapters when edges are absent.
7. Answer correctness under live models remains an open measurement.

---

## 12. Recommended next priorities

1. **Re-run live Cursor eval** with a working bridge or CLI auth; score citation coverage + claim correctness on A–D.
2. **Wire production packet metrics** (path coverage vs plan stages) into answer traces for continuous monitoring.
3. **Optional SCIP** for TypeScript/Go method receivers where static import namespaces are insufficient.
4. **Complete ROUTES_TO source ranges** from client fetch spans.
5. **Larger multi-repo benchmark** once live answer scoring works — keep per-language breakdowns.

---

## Regression

```text
pytest test_execution_trace_e2e.py test_relationship_reliability.py \
       test_relationship_resolve.py test_execution_trace.py \
       test_capability_planner.py test_language_adapters.py
→ 87 passed
```

---

## Acceptance mapping

| Criterion | Status |
| --- | --- |
| Correct relationships → relevant implementation evidence | **Met** on A–D (graph-on recall 1.0; ablation positive) |
| Relevant evidence → accurate traces | **Met** at graph/evidence layers; live answer **blocked by provider** |
| Final answers supported by citations | **Not measured** (provider failure recorded, not mocked) |
| Graph expansion helps or limitations documented | **Helps** on A–D; documented |
| Ambiguous/unsupported handled honestly | **Met** (E scenarios) |
| Fresh/lazy/repeated generation safety | Capability mismatch + existing generation filters verified; lazy paths unchanged |

Phase B.3 establishes that relationship improvements from B.1/B.2 translate into better execution-path evidence under controlled fixtures, and that protocol edges are now consumed end-to-end. Live answer quality remains to be measured when the Cursor provider is reachable.
