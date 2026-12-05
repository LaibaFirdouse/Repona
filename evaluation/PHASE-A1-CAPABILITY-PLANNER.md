# Phase A.1 — Capability-aware execution-trace planning

**Status:** Implemented. No commit/tag/push.  
**Scope:** Connect persisted generation capability reports to the investigation planner. No new language/framework adapters, no SCIP/LSP, no graph redesign.

## 1. Architecture changes

| Component | Change |
| --- | --- |
| `IndexGeneration.capability_report_json` | Persists the assemble-time capability report (TEXT JSON), generation-scoped |
| `create_database_tables` | `ALTER TABLE … ADD COLUMN IF NOT EXISTS capability_report_json` |
| `write_draft` | Writes `draft.capability_report` onto the generation row (forces matching `generation_id`) |
| `retrieval/capability_profile.py` | Normalised `CapabilityProfile` with facet states: supported / partial / unsupported / not_applicable / unknown |
| `execution_trace.py` | Plans accept a profile; stage applicability, blocked stages, and strategies are capability-driven |
| `answer.py` | Loads profile once per execution-trace ask; records it in the retrieval trace |

No duplicate capability model: the profile is a planner view of `RepositoryCapabilityReport.as_dict()`.

## 2. Capability flow: ingestion → planning

```
assemble_generation
  → build_capability_report(...).as_dict()
  → GenerationDraft.capability_report
  → write_draft → IndexGeneration.capability_report_json
  → ask (execution_trace intent only)
       → load_capability_profile(db, generation)
       → build_investigation_plan(..., profile=)
       → ground_investigation_plan(..., profile=)
       → investigation_seed_choices / expand_execution_trace_evidence
```

- Profile is **generation-specific**. A report whose `generation_id` disagrees is rejected (`unknown` / mismatch abort).
- Missing JSON → catalogue language-count fallback with facets marked **unknown** (not unsupported).
- Manifests are **not** rescanned on ask.

## 3. Planning behaviour changes

New plan fields: `strategies`, `blocked_stages`, `stage_status`, `capability_generation_id`, `capability_notes`.

Strategies (selected from facets, not hard-coded apps):

- `follow_verified_calls` — CALLS supported/partial  
- `inspect_source_call_sites` — partial/unknown CALLS  
- `discover_http_routes` — route-capable framework detected  
- `follow_protocol_links` — multi-language + HTTP  
- `lexical_catalogue_search` / `source_span_retrieval` — always available fallbacks  
- `lexical_route_inspection` — HTTP stage asked but route adapters weak  

Stage distinctions:

| Status | Meaning |
| --- | --- |
| not_applicable | Stage irrelevant to question and/or repository |
| blocked_unsupported | Question asks for it; repository cannot support it |
| applicable / applicable_lexical | Investigate with available strategies |
| unresolved | Investigated; evidence still missing |
| verified | Evidence present for the stage |

Expand respects strategies: no CALLS following when unsupported; HTTP/protocol follow only when enabled; foreign `capability_generation_id` aborts expand.

## 4. Behaviour by capability level

| Repository shape | Planner outcome |
| --- | --- |
| Next.js + TypeScript (`execution_flow`) | Frontend + HTTP + CALLS strategies; route discovery on |
| FastAPI + Python (`fastapi_orders`) | API/database stages; frontend not_applicable; frontend question → blocked |
| Python service→DB (same fixture, no UI cues) | No invented frontend stages |
| Spring (`spring_catalog`) | Route discovery; CALLS often unsupported/partial → source/lexical strategies |
| COBOL (`unsupported_cobol`) | Lexical/source only; no CALLS/HTTP strategies |
| Cross-stack (`cross_stack_shipment`) | Protocol-link + HTTP + multi-language strategies |
| Missing report | Unknown facets; conservative lexical + source inspect; not claimed unsupported |

## 5. Regression results

`PYTHONPATH=backend pytest backend/tests/test_capability_planner.py backend/tests/test_execution_trace.py backend/tests/test_language_adapters.py backend/tests/test_storage_schema.py`

**53 passed.**

Covered cases in `test_capability_planner.py`: Next/TS, FastAPI, frontend-on-backend blocked, Spring, COBOL, cross-stack protocol, unknown metadata, foreign generation rejection, expand skip/mismatch, pack integrity, planning latency smoke, before/after plan shape.

## 6. Before / after investigation plans

Example question (FastAPI orders):  
`Trace the request flow when a customer submits an order through the API to the database.`

| | Before (question-only) | After (capability-aware) |
| --- | --- | --- |
| Strategies | implicit / none recorded | `source_span_retrieval`, `lexical_catalogue_search`, `follow_verified_calls`, `discover_http_routes`, … |
| `frontend_update` | often not selected | explicitly `not_applicable` |
| `capability_generation_id` | empty | bound to active generation |
| App-specific seeds | none (preserved) | none (preserved) |

Frontend question on FastAPI-only repo → `frontend_update` in `blocked_stages` (`blocked_unsupported`), not fabricated UI evidence.

## 7. Query latency

- Profile load: one column read on `IndexGeneration` (no manifest scan, no extra LLM).
- Planning: 50× `build_investigation_plan` with a warm profile finishes **&lt; 1 s** in smoke test.
- Non–execution-trace intents unchanged (profile not loaded).

## 8. Remaining limitations

1. ORM/event facets stay mostly **unknown/unsupported** until adapters exist.  
2. Protocol links influence **strategy selection**; graph emission of protocol edges is still Phase B.  
3. Catalogue fallback cannot reconstruct framework detection without the persisted report.  
4. Planner does not yet re-score RRF lanes from facets (path/lexical merge only).  
5. Existing generations need re-index (or empty JSON → unknown fallback) to get rich profiles.

## 9. StudyPlanner / FastAPI tracing

- `test_execution_trace.py` still green (Next-style fixture + FastAPI order wording regressions).  
- Capability awareness does **not** reintroduce StudyPlanner path/symbol injection.  
- FastAPI backend-only questions keep frontend stages out of the applicable set.

## Acceptance

Repona now chooses investigation strategies from what the **indexed generation** reports it can support, rather than assuming a fixed application architecture.
