# Phase B.2 — Relationship reliability evaluation

**Status:** Complete (evaluation + targeted hardening). No commit/tag/push.  
**Principle:** A clearly reported unresolved relationship is better than a confidently fabricated one.

## 1. Methodology and ground-truth definitions

### Supported relationship types (current)

| Type | Emitted by assemble | Resolution statuses |
| --- | --- | --- |
| `CALLS` | yes | `resolved`, `unresolved`, `ambiguous`, `external` |
| `IMPORTS` | yes | same |
| `REFERENCES` | yes | same (not heavily ground-truthed) |
| `ROUTES_TO` | yes (protocol) | `protocol` only |
| `DEPENDS_ON` | yes (from resolved IMPORTS) | `resolved` |
| `HANDLES` / `READS_FROM` / `WRITES_TO` | accepted by graph store | **not emitted** in B.1/B.2 |

### Resolution methods / strategies

- Methods: `static`, `config`, `protocol`, `unresolved`, `ambiguous`
- CALLS strategies: `local_exact`, `import_scoped`, `import_namespace`, `self_method`, `common_name`, `external_receiver`, `builtin_or_host`, `dynamic_or_typed_receiver`
- Never: global unique-name matching for common names (`create`, `execute`, …)

### Ground truth

Hand-authored manifests in `backend/tests/fixtures/ground_truth/*.json`.

Matching key: `(relationship, source_path, mentioned_name, target_path?, resolution)`.

**Expected** edges must appear with the stated resolution.  
**must_not_resolve** forbids `resolved` edges for named sites (adversarial / unsupported languages).

Harness: `backend/app/evaluation/relationship_eval.py`  
Regression suite: `backend/tests/test_relationship_reliability.py`

Fixtures evaluated:

| Manifest | Fixture focus |
| --- | --- |
| `execution_flow` | TS imports, aliases, namespace CALLS, ROUTES_TO |
| `fastapi_orders` | Python package imports + CALLS, external fastapi |
| `cross_stack_shipment` | TS↔Python CALLS + HTTP protocol |
| `adversarial_rels` | aliases, missing modules, common-name abstention |
| `routes_to_stress` | methods, `{param}`, duplicates, base URL |
| `go_inventory` | go.mod IMPORTS; no fabricated stdlib CALLS |
| `java_methods` / `rust_mods` / `csharp_methods` | abstention (no fabricated CALLS) |

## 2. Per-language / per-relationship scores

From `evaluate_all()` (reproducible locally):

| Language / fixture group | Relationship | TP | FP | FN | Precision | Recall | F1 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| TypeScript (`execution_flow` + `adversarial_rels`) | CALLS | 12 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| TypeScript | IMPORTS | 3 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| TypeScript | ROUTES_TO | 1 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| Python (`fastapi_orders`) | CALLS | 3 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| Python | IMPORTS | 2 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| Mixed cross-stack | CALLS | 3 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| Mixed cross-stack | ROUTES_TO | 1 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| Mixed routes stress | ROUTES_TO | 2 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| Go | IMPORTS | 2 | 0 | 0 | 1.00 | 1.00 | 1.00 |
| Java / Rust / C# | CALLS | — | 0 fabricated | — | n/a | n/a | abstain |

**These scores are not universal language support.** They cover small, hand-checked fixtures only.

## 3. False-positive / false-negative examples

On the current ground-truth set: **no FPs or FNs** for evaluated expected edges.

Defects found during construction (fixed):

| Defect | Fix |
| --- | --- |
| FastAPI router `prefix` ignored → weak/soft ROUTES_TO | Compose `APIRouter(prefix)` + decorator path in FastAPI adapter |
| Template/`API_BASE` fetch URLs not extracted | Strip origin / `${VAR}` and normalise `{param}` |
| Duplicate GET `/items` handlers incorrectly linkable | Require unique method+path match; skip ambiguous |
| DELETE vs GET param path could soft-match | Method filter before emit |
| Source file changes did not invalidate `ROUTES_TO` | Invalidation kinds include `ROUTES_TO`/`HANDLES` |
| Broken `APIRouter(...)` fixture syntax | Corrected `fastapi_orders` router file |

## 4. External / unresolved / ambiguous abstention

| Case | Expected | Observed |
| --- | --- | --- |
| `console.log`, `NextResponse.json`, `fetch` | external | external |
| Bare `create()` / `execute()` without import | unresolved | unresolved (`common_name`) |
| Missing `./does-not-exist` import | unresolved | unresolved |
| `fmt` Go import | external | external |
| Ambiguous duplicate `/items` GET handlers | no ROUTES_TO | no ROUTES_TO |
| Incorrectly resolved ambiguous | 0 | 0 |

## 5. ROUTES_TO evaluation

`routes_to_stress` checks:

| Scenario | Result |
| --- | --- |
| GET `/api/v2/users/{id}` ↔ `@router.get("/users/{user_id}")` + prefix | protocol TP |
| POST `/api/v2/users` | protocol TP |
| DELETE same path template | correctly abstains |
| Duplicate GET `/items` | correctly abstains |
| `https://api.example.com` base URL | stripped; path matched |
| Protocol ≠ CALLS | preserved in planner strategies / expand |

## 6. Provenance round-trip

For CALLS/IMPORTS with statuses `resolved|external|unresolved`:

- `resolution_method` and `strategy` present
- CALLS `resolved` includes `start_byte`/`end_byte`
- Simulated Neo4j property round-trip (`graph_row_round_trip`) preserves fields
- Capability report `generation_id` mismatch → profile rejected (`source=missing`)

ROUTES_TO may omit byte ranges today (assembly-level protocol link); recorded as a known limitation, not silently invented.

## 7. Incremental invalidation

| Change | Invalidates |
| --- | --- |
| `*.ts` / `*.py` / … source | IMPORTS, CALLS, REFERENCES, DECLARES, DEPENDS_ON, **ROUTES_TO**, HANDLES |
| `tsconfig.json` | IMPORTS, CALLS, DEPENDS_ON |
| `go.mod` | IMPORTS, DEPENDS_ON, CALLS |
| `README.md` | nothing |

Stale cross-generation edges remain prevented by existing generation + `writer_epoch` graph semantics; capability profiles refuse foreign generation IDs.

## 8. Downstream execution traces

| Question class | Result |
| --- | --- |
| Cross-stack shipment flow | Intent `execution_trace`; strategies include `follow_protocol_links` + `discover_http_routes`; protocol edges present; expand does not invent CALLS from empty loaded set |
| Frontend question on FastAPI-only repo | `frontend_update` → `blocked_stages` |
| Adversarial bare `create`/`execute` | Not resolved; cannot seed fabricated hops |

Planner behaviour from Phase A.1 preserved; relationship graph improvements feed strategies via measured capability coverage.

## 9. Known limitations / unsupported cases

1. Java / Rust / C# **CALLS** not semantically resolved (LEVEL ≤2) — abstention required.
2. Go **cross-package CALLS** unresolved without SCIP/gopls (IMPORTS OK within module).
3. Default-export CALLS, typed `obj.method`, overloads.
4. OpenAPI / GraphQL / protobuf / Kafka protocol kinds not implemented.
5. ORM `READS_FROM` / `WRITES_TO` not emitted.
6. ROUTES_TO byte-range provenance incomplete.
7. REFERENCES precision not fully ground-truthed.
8. Soft path suffix matching removed for ROUTES_TO uniqueness; still no runtime proof of invocation.
9. Fixture scores ≠ production multi-million-LOC accuracy.

## 10. Recommended next improvements (impact order)

1. **Optional SCIP for TypeScript/Go** behind `semantic_index` gate — method/type CALLS (see SCIP-LSP eval).
2. **ROUTES_TO source ranges** from client fetch spans.
3. **Python attribute CALLS** for `self.` / known locals with narrow typing.
4. **REFERENCES ground truth** and metrics in capability reports.
5. **OpenAPI path binding** as additional protocol evidence.
6. **True incremental edge rebuild** applying `invalidation.py` keys inside refresh pipeline.

## Regression

```text
pytest test_relationship_reliability.py test_relationship_resolve.py \
       test_execution_trace.py test_capability_planner.py test_language_adapters.py
→ 77 passed
```

## Acceptance

Repona now has reproducible, language-specific relationship accuracy measurements on hand-authored ground truth; provenance and invalidation behaviour are tested; ROUTES_TO abstains under ambiguity; downstream traces use protocol relationships without fabricating CALLS.
