# Phase B.1 — Cross-language relationship resolution

**Status:** Implemented. No commit/tag/push.  
**Priority:** Accuracy and provenance over edge count.

## 1. Existing architecture (audit)

| Stage | Behaviour before B.1 |
| --- | --- |
| Extract | Tree-sitter mentions: IMPORTS / CALLS / REFERENCES |
| Resolve | Inline in `assemble._edges`: local name map + all functions from uniquely imported modules |
| Persist | Neo4j edges with `resolution` only (`resolved` / `unresolved` / `ambiguous`) |
| Provenance | Missing (no method, strategy, or source range on edges) |
| Capability | Adapter *level* claimed CALLS support even with weak measured coverage |
| Protocol | `protocol_links` existed but was not written as graph edges |
| Go imports | Unresolved (no go.mod-aware path mapping) |
| SCIP/LSP | Not integrated |

## 2. Common resolver

New module: `backend/app/ingestion/relationship_resolve.py`

- `ImportScope` / `build_import_scope` — named + namespace import bindings
- `resolve_call` — local → import-scoped → namespace → self/this → external/unresolved
- `resolve_import_targets` — unique / ambiguous / external modules
- `go_import_targets` — same-module Go paths from `go.mod`
- `aggregate_relationship_metrics` — measured coverage by language × relationship
- Common-name guard (`create`, `run`, `execute`, …) — never global unique-match
- External receivers/builtins classified as `external`, not fake CALLS

`assemble._edges` now delegates CALLS/IMPORTS resolution to this engine and attaches provenance on `EdgeRecord`.

## 3. Improvements by language

| Language | Improvement |
| --- | --- |
| TypeScript/JS | Import binding extraction; aliased + `import * as` CALLS; tsconfig aliases retained; externals (`console`, `NextResponse`, `fetch`) marked external |
| Python | `from … import` bindings; builtins external; FastAPI service CALLS remain import-scoped |
| Go | Same-module import path resolution via `go.mod` package name |
| Java / Rust / C# | Still language-pack LEVEL ≤2; fixtures added; no fabricated CALLS |
| Cross-stack | `ROUTES_TO` edges with `resolution=protocol` (HTTP path correspondence ≠ CALLS) |

## 4. Precision / recall (fixture ground truth)

| Fixture | Ground-truth focus | Result |
| --- | --- | --- |
| `execution_flow` | POST→createStudyPlan→generateTasks/savePlan | Precision 1.0, Recall 1.0 on required CALLS |
| `fastapi_orders` | Service CALLS chain | ≥3 verified CALLS; coverage `partial`/`supported` |
| `cross_stack_shipment` | HTTP protocol link | `ROUTES_TO` protocol edge present; no TS→Python CALLS invented |
| `go_warehouse` | No fake `http.*` CALLS | Pass |
| `rust_axum` / `csharp_billing` | Indexed, LEVEL ≤2 | Pass |

## 5. Before / after unresolved analysis (assemble wall stats)

| Fixture | CALLS resolved | external | unresolved | ROUTES_TO |
| --- | --- | --- | --- | --- |
| execution_flow | 7 | 3 | 8 | 2 |
| cross_stack_shipment | 2 | 2+ | remaining unresolved include framework decorators | 1 |
| fastapi_orders | 3 | builtins now external | remaining method/attr unresolved | 0 |

Unresolved sites are **retained with provenance** (strategy + method + byte range). They are not deleted to inflate coverage.

## 6. Capability-report changes

- Per-language `relationship_metrics` with denominator = all sites
- `calls_coverage` / `imports_coverage`: supported | partial | unsupported | zero_verified | no_sites | unknown
- Effective language level **downgraded** when adapter claims L3 but measured CALLS are empty/zero
- `resolver_version`, invalidation keys, optional `semantic_index=available_unwired`

## 7. Incremental indexing

- Still generation-based (no schema redesign)
- `invalidation.py` maps changed manifests/sources → relationship kinds to invalidate
- Keys recorded on capability notes for future incremental apply
- Manifest change (e.g. `tsconfig.json`) invalidates IMPORTS + CALLS + DEPENDS_ON

## 8. SCIP / LSP

See [`SCIP-LSP-EVALUATION.md`](SCIP-LSP-EVALUATION.md).

**Recommendation:** keep optional; do not require. Prefer TypeScript SCIP as first gated enrichment later.

## 9. Performance

- Fixture assemble remains **&lt; 100 ms** locally for small corpora
- Resolver is in-process, no extra LLM or network
- Protocol route discovery runs once per assemble over framework adapters already registered

## 10. Regression results

```text
pytest test_relationship_resolve.py test_execution_trace.py \
       test_capability_planner.py test_language_adapters.py
→ 63 passed
```

StudyPlanner/FastAPI execution-trace behaviour preserved (no app-specific injection).

## 11. Remaining unsupported patterns

- Type-aware / overloaded method resolution
- Default-export CALLS binding
- Cross-file `obj.method` without types
- OpenAPI / GraphQL / protobuf / Kafka linking (HTTP only for now)
- ORM READS_FROM / WRITES_TO edges
- Full Go/Java/Rust/C# semantic CALLS
- SCIP/LSP-backed edges

## Acceptance

Repona establishes **verified** relationships where source + config evidence supports them, classifies **external** and **protocol** distinctly from CALLS, measures real coverage in capability reports, and leaves the rest explicitly unresolved — without maximising edge count.
