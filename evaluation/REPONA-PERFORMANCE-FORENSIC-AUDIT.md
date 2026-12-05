# REPONA PERFORMANCE FORENSIC AUDIT

Investigation-only audit. No optimizations were applied during this work.  
Prior benchmark artifacts (`benchmark-detailed-*`, `benchmark-suite-*`) remain unchanged.

---

## 1. Executive summary

### What is known (verified or strongly supported)

- **End-to-end ingestion** for Repona at commit `bb18f6f7` (142 files, 2,001 chunks, 19,765 in-memory edges) took **~405 s wall clock** in the measured forced re-index run (`evaluation/benchmark-large-index-latest.json`, 2026-10-20T07:06:36Z).
- **Dominant ingestion costs** on that run: **PostgreSQL draft write (~121 s)**, **embedding inference (~235 s summed across batches)**, **Neo4j graph write (~14 s)**, **Qdrant point assertion (~12 s)**. These are **sequential** on the critical path inside `_finish_generation`.
- **Normal API index at unchanged commit** does **not** re-run ingestion: `question_plan` returns `(serve, none)` when the active generation is ready, source-valid, and SHAs match (`backend/app/ingestion/refresh.py` ~49–53).
- **Snapshot reuse** is real: if `SourceRevision.snapshot_state == "ready"`, `claim_snapshot` returns `"reuse"` and skips work-tree creation (`backend/app/ingestion/claims.py` ~35–39). The measured run used **`mode=reuse`** but still built a **new `IndexGeneration`** (`build_attempt` increment) and redid Postgres/Neo4j/Qdrant work.
- **Query path** for the benchmark question took **~14.4 s** (`ask.answer_total`) with **stub LLM** (~267 ms model step). Critical path is **sequential** after parallel lanes: graph expansion (~3.4 s), snapshot+load (~2.2 s), evidence packing+packet build (~5.8 s combined).
- **`stage_seconds` (name/text/vector/graph/load) are not children of step `02_search_lanes_parallel`**. Lanes 02 measure only `_search_lanes`; graph and load occur **after** step 02 (`backend/app/retrieval/answer.py` ~271–327). Summing stage_seconds as if nested under 02 is **incorrect**.
- **Retrieval quality for the benchmark question** is **mixed**: core `AnswerService` / `answer` spans appear, but **benchmark scripts and tests** rank highly (vector + graph + lexical overlap with “benchmark”, “AnswerService”, “retrieve”). Final packet kept **5 spans** including **`scripts/benchmark.py`** and duplicate **`AnswerService.answer` symbol_part** chunks.
- **Benchmark contamination**: indexing and querying the Repona repo **includes benchmark tooling in the corpus**, so latency and retrieval-quality measurements on this repo **confound product behavior with self-referential scripts**.

### What is not yet known

- **PostgreSQL**: time inside Postgres vs ORM/client for `write_draft` (no `EXPLAIN ANALYZE` or pg_stat_statements run).
- **Neo4j**: per-query server timings for ~19k edge MERGE batches (Aura latency not isolated).
- **Qdrant**: server-side search vs network for the ~786 ms first-batch search (only application wall clock captured).
- **Embedding hardware**: CPU vs GPU for `SentenceTransformer` in the benchmark environment (not logged).
- **HTTP `/ask` vs internal timers** (no HTTP-level trace in artifacts).
- **Stability**: single-run ingestion and single-run ask traces; no p95 over N repeats in this audit.

### Most significant findings

1. **Ingestion bypasses expensive work only via `RefreshService` + `question_plan`, not via `ingest_commit` forced rebuild** — snapshot bytes reused, indexes rebuilt.
2. **`write_draft_postgres` structure** — per-chunk `GenerationChunk` rows with client-computed `to_tsvector`, batched `flush` every 400 ORM objects — strongly correlates with ~121 s at 2,001 chunks over remote Neon.
3. **Embedding always runs for all chunks** on new generation; `upsert_missing_points` skips PUTs when points exist but **does not skip inference** (`pipeline._embed_chunks` then `upsert_missing_points`).
4. **Ask path: `_edge_piece` → `_display` → `db.get` per endpoint** during pack and again during packet assembly — strongly supports ~3 s pack + ~2.8 s packet with 24 edges.
5. **`pack_evidence` `_fits` calls full prompt tokenization on growing text** for each candidate edge/span — algorithmic cost grows with packet size (strongly supported from code, not profiled).

---

## 2. Environment and benchmark provenance

| Item | Value |
|------|--------|
| Git HEAD (audit checkout) | `bb18f6f7b1eb8f859293a3fe67637dc809f100c4` |
| Branch | `master` |
| Working tree | **Modified** (`backend/app/ingestion/pipeline.py`, `upstream.py`, `backend/app/retrieval/answer.py`) and **untracked** benchmark scripts/trace helper — benchmark runs used **local instrumented tree**, not a clean `bb18f6f7` tree |
| Python | 3.12.3 |
| SQLAlchemy | 2.0.51 |
| Target repo / commit indexed | `https://github.com/LaibaFirdouse/Repona` @ `bb18f6f7…` |
| Postgres | Neon (`ap-southeast-1`), pooled URL in `.env` (credentials not reproduced here) |
| Neo4j | Aura (`neo4j+s://…`) |
| Qdrant | Cloud GCP Australia (`6086a338-…`) |
| Embedding model | `all-MiniLM-L6-v2`, 384-dim (`RefreshService` + `EmbeddingService`) |
| LLM in benchmarks | **Stub JSON** in `benchmark*.py`, not Cursor/OpenAI |

### Benchmark commands (from artifacts)

- Three-tier ask detail: `PYTHONPATH=backend .venv/bin/python scripts/benchmark_detailed.py` → `evaluation/benchmark-detailed-latest.json` (2026-10-20T06:58:39Z).
- Large index + ask: `PYTHONPATH=backend .venv/bin/python scripts/benchmark_index_large.py` → `evaluation/benchmark-large-index-latest.json` (2026-10-20T07:06:36Z).
- Suite summary: `evaluation/benchmark-suite-latest.json` (2026-10-20T06:48:39Z).

### Run conditions

- **Ingestion run**: forced `ingest_commit` after `fetch_branch` (new generation `12956d86-eda…`, `build_attempt` > 1). **Not** a cold Git clone of full history — `--depth 1` fetch.
- **Ask run**: same process after ingestion; includes **preflight** `RefreshService.ask` (~1.7 s) **outside** `AnswerService.answer` but inside `ask.answer_total` in `benchmark_index_large.py`.
- **Embedding model**: first batch ~51 s — **strongly supported** first `_embed` loads `SentenceTransformer` in-process (`refresh_service._embed` ~407–414).

---

## 3. Current architecture

### 3.1 Ingestion call graph (high level)

```
POST /api/v1/repository  OR  RefreshService.index
  → ls_remote / ls_remote_head (upstream.py)
  → question_plan (refresh.py) → maybe _run
  → fetch_branch (upstream.py): init bare, fetch depth 1, rev-parse
  → ingest_commit (pipeline.py)
       → lock repository, claim_snapshot (create | reuse)
       → insert_pending_generation, commit
       → _finish_generation
            → [create] write_detached_tree, validate, promote, publish_snapshot
            → [reuse] read_commit_blobs
            → validate_worktree_bytes
            → assemble_generation (parse, chunk, edges in memory)
            → write_draft (Postgres)
            → write_graph (Neo4j UNWIND batches)
            → delete_edges_outside_expected + verify edge set
            → _assert_catalog
            → ensure_collection + embed batches + upsert_missing_points + _assert_points
            → publish_graph_epoch, activate_generation, commit
```

**Concurrency**: ingestion is **sequential** on one refresh owner thread; `_embed_chunks` uses batch size 32 internally; Neo4j/Postgres use 400-row UNWIND/batch flushes.

### 3.2 Query call graph

```
POST /api/v1/ask (ask.py)
  → RefreshService.ask → question_plan → pin (insert_reader_pin) if serve
  → AnswerService.answer (answer.py)
       → _search_lanes (ThreadPoolExecutor: name, text, vector in parallel)
       → fuse_anchors, materialize_anchors
       → _edges (Neo4j) + neighbor_chunk expansions (Postgres)
       → named/expansion/behavior spans (Postgres)
       → _require_fresh_tree + _load_span_text (git HEAD + bytes/hash checks)
       → pack_evidence + build packet string
       → compose_model_answer (LLM or stub)
       → review_claims, span_citations
```

**Concurrency**: **only** the three retrieval lanes in `_search_lanes` (~194–240 `answer.py`). Graph, load, pack, model are **sequential**.

### 3.3 Data flow

| Store | Ingestion writes | Query reads |
|-------|------------------|-------------|
| Git bare + snapshot worktree | fetch, optional tree materialize | HEAD check, optional blob validation, span bytes |
| Postgres | directories, files, symbols, chunks, generation_* links, tsvector | lanes, chunk metadata, technologies |
| Neo4j | nodes/edges with `writer_epoch` | anchor neighborhood for fused ids |
| Qdrant | vectors + payload per chunk | vector lane filtered search |
| LLM | — | claim JSON (production); stub in benchmarks |

---

## 4. Ingestion performance table

Measurements from **`benchmark-large-index-latest.json`** unless noted.  
**Exclusive** = timer bounds one block; **Inclusive** = includes nested work.

| Stage | Function / file | Wall ms | Exclusive? | Volume | DB/network | Critical path | Finding | Confidence |
|-------|-----------------|--------:|------------|--------|------------|---------------|---------|------------|
| Preflight probe | `ls_remote_head` | 751 | yes | 1 HTTP/git | GitHub | no (script only) | Network-bound probe | VERIFIED |
| Preflight join | `RefreshService.index` | 1972 | inclusive | — | Postgres + GitHub | no | Ensures membership; may no-op build | VERIFIED |
| Git fetch | `fetch_branch` | 1106 | yes | depth 1 | GitHub | yes (forced run) | Shallow fetch dominates fetch | VERIFIED |
| Claim snapshot | `claim_snapshot` | 0.01 | yes | — | — | yes | **reuse** — no tree rebuild | VERIFIED |
| Pending gen | `insert_pending_generation` + commit | 200 | inclusive | 1 generation row | Postgres | yes | New attempt despite same commit | VERIFIED |
| Read blobs | `read_commit_blobs` | 21 | yes | 149 blobs | git cat-file | yes | Cheaper than create path | VERIFIED |
| Validate tree | `validate_worktree_bytes` | 36 | yes | 149 files | disk/git | yes | | VERIFIED |
| Assemble | `assemble_generation` | 1282 | yes | 142 files, 2001 chunks, 19765 edges | CPU/parse | yes | Parse+graph in memory ~1.3 s | VERIFIED |
| **Write draft** | **`write_draft`** | **121244** | **yes** | **~2k chunks × (Chunk + GenerationChunk + tsvector)** | **Postgres flush batches 400** | **yes** | **Dominant ingestion stage** | STRONGLY SUPPORTED |
| Write graph | `write_graph` | 14211 | yes | 19k edges, UNWIND 400 | Neo4j Aura RTT | yes | Many round trips | STRONGLY SUPPORTED |
| Neo4j prune/verify | `delete_edges…` + `edge_set_matches` | 4051 | yes | expected edge set | Neo4j | yes | | VERIFIED |
| Assert catalog | `_assert_catalog` | 1032 | yes | counts + chunk id sets | Postgres | yes | | VERIFIED |
| Qdrant ensure | `ensure_collection` | 4490 | yes | 1 collection | Qdrant HTTP | yes | | VERIFIED |
| Embed batches (×8) | `_embed_chunks` | **~235209 sum** | per batch | 256×7 + 209 chunks | CPU (MiniLM) | yes (sum sequential) | **Second dominant**; batch 0 slowest | VERIFIED |
| Upsert batches (×8) | `upsert_missing_points` | ~10640 sum | per batch | PUT wait=true | Qdrant HTTP | yes | Skips existing point ids | VERIFIED |
| Assert points | `_assert_points` | 11604 | yes | all chunk point ids | Qdrant fetch | yes | | VERIFIED |
| Activate | `activate_generation` | 175 | yes | 1 txn | Postgres | yes | | VERIFIED |
| **Total ingest** | `ingest_commit_total` | **405269** | inclusive | — | — | — | Sequential sum ≈ total | VERIFIED |

**Cold vs warm indexing (classification)**

| Scenario | Behavior | Evidence |
|----------|----------|----------|
| Same commit, API `index()` only | **No** `_run`, serve existing | `question_plan` VERIFIED |
| Same commit, forced `ingest_commit` | Full Postgres+Neo4j+embed+Qdrant; snapshot **reuse** | large-index JSON VERIFIED |
| New commit | `build=start`, fetch + full pipeline | refresh.py VERIFIED |
| Embedding model | Loaded on first `_embed` in process | `_embed` lazy singleton VERIFIED |

**Failure mid-ingest**: `_finish_generation` except block rolls back, may `abort_snapshot_claim` if creating (`pipeline.py` ~288–295). Partial Neo4j/Qdrant/Postgres artifacts possible depending on failure point — **HYPOTHESIS** detailed recovery not fully traced in this audit.

---

## 5. Query performance table

From **`benchmark-large-index-latest.json` → `ask_detail`** (question: *How does AnswerService retrieve evidence for a question?*).

| Stage | Function / file | Wall ms | Exclusive? | Volume | Ops | Critical path | Finding | Confidence |
|-------|-----------------|--------:|------------|--------|-----|---------------|---------|------------|
| Preflight GitHub | `ls_remote_head` | 871 | yes | — | GitHub | yes (script) | Not in `AnswerService` | VERIFIED |
| Preflight refresh | `RefreshService.ask` | 1702 | inclusive | pin | Postgres+GitHub | yes (script) | Probe+pin lease | VERIFIED |
| 01 load gen/pin | `answer` | 50 | seq | — | Postgres | yes | | VERIFIED |
| 02 parallel lanes | `_search_lanes` | 2527 | **max(thread)** | 3 lanes | PG+Qdrant+embed | yes | ≈ max(name,text,vector) | VERIFIED |
| 03 fuse | `fuse_anchors` | 44 | seq | 8 anchors | CPU | yes | | VERIFIED |
| 04 materialize | `materialize_anchors` | 55 | seq | 16 candidates | Postgres | yes | | VERIFIED |
| 05 graph | `_edges` + neighbors | 3417 | seq | fused 8 | Neo4j+PG | yes | **Largest post-lane** | VERIFIED |
| 07 behavior spans | expansion helpers | 54 | seq | — | Postgres | yes | | VERIFIED |
| 08 snapshot+load | `_require_fresh_tree`, `_load_span_text` | 2184 | seq | 16 spans | git+PG+disk | yes | Light validate default | VERIFIED |
| 11 pack | `pack_evidence` | 2927 | seq | ≤12 spans, 24 edges | PG via `_edge_piece` | yes | Token re-count + db.get | STRONGLY SUPPORTED |
| 12 packet | string concat + `_edge_piece` | 2838 | seq | 5 spans, 24 edges | PG again | yes | **Duplicates edge lookups** | STRONGLY SUPPORTED |
| 15 model | `compose_model_answer` | 267 | seq | stub | no network | yes | **Not representative of prod LLM** | VERIFIED |
| **answer total** | script timer | **14379** | inclusive | — | — | — | ≈ sum of steps | VERIFIED |
| **retrieval_seconds** trace | before model | **14097** | inclusive | — | — | — | Excludes model | VERIFIED |

**Parallel lane breakdown (`stage_seconds_ms`)** — **sibling metrics**, not sub-steps of 02:

| Lane | ms | Notes |
|------|---:|-------|
| name | 68 | 1 anchor |
| text | 51 | 2 anchors |
| vector | 2029 | 8 anchors; Qdrant search ~786 ms first batch in substeps |
| graph | 3374 | **After** lanes |
| load | 2093 | **After** graph |

---

## 6. Critical-path analysis

### Ask (sequential timeline)

```
[parallel max ~2.5s: name|text|vector]
→ fuse/materialize ~0.1s
→ Neo4j graph ~3.4s
→ load spans ~2.2s
→ pack ~2.9s
→ packet ~2.8s
→ stub model ~0.27s
────────────────────
Total ~14.4s (matches measured)
```

**Verified bottleneck ranking (ask, this workload):** graph expansion > pack+packet > vector lane (parallel) > load > model (stub).

### Ingestion (sequential)

```
fetch ~1.1s → assemble ~1.3s → write_draft ~121s → write_graph ~14s
→ embed sum ~235s → upsert ~11s → assert qdrant ~12s → other ~10s
≈ 405s
```

**Do not sum** embed batches with write_draft sequentially for “CPU total” without noting they are already sequential on critical path.

### Timer inconsistency (Q38) — **VERIFIED explanation**

- **`02_search_lanes_parallel`** ends after `_search_lanes` returns (`answer.py` ~271–275).
- **`stage_seconds.graph` and `.load`** are measured in **later** blocks (~295–327).
- Therefore **graph (3374 ms) > vector lane (2029 ms)** while step 02 is **2527 ms** is **expected**, not a instrumentation bug.
- **Misleading label**: calling `stage_seconds` components “inside step 02” (as in human-readable benchmark markdown) is **incorrect**.

### `retrieval_seconds` vs step sum

- Set at ~422 **before** model (`trace["retrieval_seconds"]`).
- **Excludes** step 15–16 model time — **VERIFIED**.
- **Includes** pack and packet — **VERIFIED**.

---

## 7. PostgreSQL investigation

### Schema write path (`write_draft`, `persist.py` ~128–307)

- **Tables touched**: `Directory`, `File`, `GenerationFile`, `GenerationDirectory`, `Symbol`, `Chunk`, `GenerationChunk`, `DetectedTechnology`.
- **Batching**: `_BATCH = 400`; `_release` → `db.flush()` + `expunge` every 400 pending ORM objects (~119–125).
- **Per chunk (always for new generation links)**:
  - Optional `Chunk` insert if id unknown globally.
  - **`GenerationChunk`** with **`search_vector=func.to_tsvector("simple", lexical_text)`** computed from Python (~280–291) — **2,001 generation-chunk rows** for this index.
- **GenerationFile**: one row per file (~142), individual `db.add` in loop (~187–202).
- **Known-id prefetch**: batched `IN` queries for files/symbols/chunks (~158–251).

### Why ~121 s is plausible (STRONGLY SUPPORTED, not SQL-profiled)

- **~2,001 flushes-worth** of work with **remote Neon latency** per flush.
- **Client-side tsvector** for every chunk — CPU + serializing text to Postgres.
- **No** single COPY/bulk SQL path — ORM row-by-row pattern.

### Missing evidence

- Statement count, `EXPLAIN ANALYZE`, lock waits, Postgres vs client split — **UNKNOWN**.

---

## 8. Neo4j investigation

### Write path (`graph_store.py`)

- `ensure_constraints` — schema checks per label (~28–34).
- Nodes: UNWIND batches of **400** (~139–143).
- Edges: grouped by `(relationship, source_label, target_label)`; each group UNWIND **400** (~146–193).
- **~19,765 edges** → on order of **50+ round trips** per relationship type group.

### Query path (`answer._edges`, ~549–609)

- Single Cypher with `anchor.id IN $anchor_ids` (fused list, ≤8 anchors typical).
- **`select_edges`** caps at `settings.retrieval_edge_limit` (default **24**) (`config.py` ~97).

### Missing evidence

- Aura query plan, bolt handshake amortization, server CPU — **UNKNOWN**.

---

## 9. Qdrant and embedding investigation

### Embedding (`embedding_service.py`, `pipeline._embed_chunks`)

- Model: **`SentenceTransformer("all-MiniLM-L6-v2")`** loaded lazily on first `_embed`.
- Ingest batches: **32 texts** per `encode` call when `_embed.many` set (~308–316).
- Ingest loop: **256 chunks** per outer batch (pipeline ~271–282).

### First batch slower (batch 0 ~51 s vs ~21–33 s later)

- **STRONGLY SUPPORTED**: model weight load on first `EmbeddingService()` in process.
- **Not verified**: separate timer around `SentenceTransformer()` constructor only.

### Qdrant upsert (`vector_store.py` ~72–110)

- **`_existing_points`** query before PUT — skips unchanged point ids.
- **`wait=true`** on upserts — synchronous acknowledgment.
- **New generation** still **embeds all chunks** before skip logic on PUT.

### Qdrant search (query)

- Substeps: embed question ~34 ms; first search batch ~786 ms; full lane w/ PG hydration ~1685 ms (`benchmark-large-index-latest.json`).
- **Remaining ~900 ms** in full lane: candidate validation loop in `_vector_hits` (~498–546 `answer.py`) — **HYPOTHESIS** needs finer spans.

### Assert points (~11.6 s ingest)

- `_assert_points` fetches payloads in batches of 256 (~401–418 `pipeline.py`) — **VERIFIED** code path; server/network split **UNKNOWN**.

---

## 10. Retrieval-quality investigation

### Question

*"How does AnswerService retrieve evidence for a question?"*

### Lane results (VERIFIED from JSON)

| Lane | Anchors |
|------|--------|
| name | 1 |
| text | 2 |
| vector | 8 |
| fused | 8 |
| candidates before budget | 16 |
| packet spans | 5 |
| edges in packet | 24 |

### Final five spans (packet)

1. `AnswerService` — symbol_part — `backend/app/retrieval/answer.py` — **relevant**
2. `main` — symbol_body — **`scripts/benchmark.py`** — **tangential** (benchmark harness)
3. `AnswerService.answer` — symbol_part — **relevant**
4. `AnswerService.answer` — symbol_part — **duplicate/overlap** with #3 (different chunk_id)
5. `non_code` — **`scripts/compare_retrieval_paths.py`** — **tangential**

### Why benchmark files appear (STRONGLY SUPPORTED)

- Corpus **includes** `scripts/benchmark.py`, `compare_retrieval_paths.py` in indexed repo.
- Question text matches **“retrieve evidence”**, **“AnswerService”** — lexical + vector + graph edges to benchmark code.
- **`implementation_before_tests`** reorders but does not exclude benchmark paths (~147+ `packet.py`).
- **No** repository-level exclusion of `scripts/` or test files from retrieval.

### Omissions (HYPOTHESIS / partial)

- **`_search_lanes`**, **`fuse_anchors`**, **`pack_evidence`** definitions may be split across spans not in top-5 due to **`pack_evidence` byte/token caps** and span ordering.
- **`RefreshService.ask`** path not required in answer — correctly absent from spans.

### Graph value

- 24 edges attached (limit default 24) — many mention symbols/files via `mentioned_name`; **usefulness not proven** without manual review of edge list — **UNKNOWN**.

### Ground truth

- **No** automated golden file/line set in benchmark — **VERIFIED** gap. Manual reference set needed for correctness scoring (Q34).

---

## 11. Evidence-packing investigation

### Mechanisms (`packet.py` ~23–76, `answer.py` ~1259–1268)

- Spans added until **source byte cap** (24,000) and **token budget** (`_fits` → `count_tokens` on **entire** candidate packet).
- Edges added similarly; each `_fits` call may tokenize growing string — **O(n²)** token passes over edges — **STRONGLY SUPPORTED**.
- **`_edge_piece`** calls **`_display` → `db.get(Symbol|File)`** twice per edge — **48+ gets** per pass × two passes (pack + packet build) — **STRONGLY SUPPORTED** for ~5.8 s combined.

---

## 12. Timer and benchmark reliability audit

| ID | Topic | Conclusion | Confidence |
|----|-------|------------|------------|
| 35 | Timer scope | Mix of script timers, `ingestion_benchmark_trace`, `record_steps` in answer when `record_steps=True` | VERIFIED |
| 36 | Parent/child | `stage_seconds` **not** children of step 02 | VERIFIED |
| 37 | Parallel lanes | Step 02 = wall time of thread pool completion ≈ **max** lane | VERIFIED |
| 38 | Component > parent | graph/load **after** 02 — not comparable to 02 | VERIFIED |
| 39 | Mixed runs | suite / detailed / large-index are **separate timestamps** — do not merge without care | VERIFIED |
| 40 | Cold/warm | Only partial: embedding batch 0; component postgres/neo4j repeated in detailed | STRONGLY SUPPORTED |
| 41 | Contamination | Indexing Repona indexes benchmark scripts | VERIFIED |
| 42 | Stability | **Single** large-index ask trace in artifact — repeatability **UNKNOWN** |

### Model timer (Q23–24)

- Benchmark uses **stub** returning fixed JSON — **267 ms** is parse/validate only — **VERIFIED**.
- Production Cursor/OpenAI latency **not measured** in these artifacts — **UNKNOWN**.

---

## 13. Verified root causes

| ID | Root cause | Impact |
|----|------------|--------|
| RC-1 | Sequential ORM `write_draft` with per-chunk tsvector to remote Postgres | ~30% of ingest wall |
| RC-2 | Sequential CPU embedding of all chunks (MiniLM, batch 32×256) | ~58% of ingest wall (sum) |
| RC-3 | Ask path: Neo4j edge fetch + PG neighbor hydration sequential | ~24% of ask wall |
| RC-4 | Ask path: pack+packet with repeated `_edge_piece` DB lookups and full token recounts | ~41% of ask wall |
| RC-5 | Normal API: unchanged commit skips rebuild (`question_plan`) | 0 ingest when reuse applies |
| RC-6 | Forced rebuild: snapshot reuse does **not** skip Postgres/Neo4j/embed | full index cost except tree write |

---

## 14. Hypotheses requiring further experiments

| ID | Hypothesis | Test (requires approval if code/config change) |
|----|------------|-----------------------------------------------|
| H-1 | Majority of 121 s is Neon round-trip on flush, not tsvector CPU | Postgres `log_min_duration_statement`, client-side SQL tap |
| H-2 | `_assert_points` dominated by Qdrant fetch latency | Per-batch HTTP timing inside `_assert_points` |
| H-3 | Graph ask slowness is Aura RTT × query count | Neo4j query log + single-session reuse |
| H-4 | Removing benchmark scripts from index improves retrieval relevance | Index filtered repo or different corpus |
| H-5 | Production LLM dominates ask latency | `/ask` with real provider + HTTP timer |

---

## 15. Missing observability

- Postgres: statement counts, flush count, WAL, lock waits.
- Neo4j: per-transaction timing breakdown.
- Qdrant: server-side search/upsert metrics vs HTTP client.
- Embedding: device (CPU/GPU), batch size vs throughput curve.
- End-to-end HTTP `/ask` vs internal `AnswerService` split.
- Exclusive timers for `_vector_hits` (embed vs search vs PG validation).
- Retrieval quality: golden evidence set + citation line-match scorer.

---

## 16. Prioritized problem list

| Rank | Issue | User impact | Evidence | Perf impact | Risk of wrong conclusion |
|------|-------|-------------|----------|-------------|---------------------------|
| 1 | Remote Postgres ORM draft write pattern | slow index | STRONGLY SUPPORTED | high ingest | low |
| 2 | Full re-embed on rebuild despite Qdrant skip | slow re-index | VERIFIED | high ingest | low |
| 3 | Ask graph+pack path cost | slow Q&A | VERIFIED | high ask | low |
| 4 | Benchmark corpus self-contamination | misleading demos | VERIFIED | quality | low |
| 5 | Timer labeling (`stage_seconds` vs step 02) | wrong optimization targets | VERIFIED | meta | low |
| 6 | Stub model hides real LLM latency | planning error | VERIFIED | high prod ask | low |

---

## 17. Proposed experiments (diagnosis only — not executed here)

1. **Postgres flush counter** — inject read-only logging around `_release` in a dev branch; expect ~5–6 flushes per 2000 chunks if batching holds.
2. **Repeat ask 10×** — same generation, report median/p95 of step 05 and 11–12 only.
3. **Index non-self-referential repo** (e.g. Flask only) — same question template, compare packet file paths.
4. **HTTP vs internal** — curl `/ask` with production LLM vs stub in isolated env.
5. **Cold process ingest** — new Python process, measure first `_embed` vs second batch in isolation.

---

## 18. Recommendations for a future optimization phase

(Diagnosis pointers only — **no implementation**.)

- Target **`write_draft`** only after SQL instrumentation confirms flush/statement dominance.
- Target **embedding** with batch throughput tests before changing model.
- Target **`_edge_piece`/`pack_evidence` tokenization** only after profiling confirms DB/get and token recount costs.
- **Do not** optimize vector lane until graph+pack addressed on critical path for typical queries.
- **Separate benchmark corpus** from product demo repos for quality/latency studies.

---

## 19. Explicit limitations

- No code changes were made **for this audit document**; working tree already contained benchmark instrumentation from prior work.
- No `EXPLAIN ANALYZE`, Neo4j profiling, or Qdrant server metrics collected.
- No multi-run statistical stability for ingest or ask.
- Production LLM latency not measured.
- Git checkout at `bb18f6f7` with **local modifications** — line numbers in appendix refer to current workspace files.

---

## 20. Appendix

### A. Key source locations

| Area | File | Lines (approx., current tree) |
|------|------|-------------------------------|
| question_plan reuse | `backend/app/ingestion/refresh.py` | 27–58 |
| claim_snapshot reuse | `backend/app/ingestion/claims.py` | 35–47 |
| ingest_commit / _finish_generation | `backend/app/ingestion/pipeline.py` | 60–151, 203–346 |
| write_draft | `backend/app/ingestion/persist.py` | 128–307 |
| fetch_branch substeps | `backend/app/ingestion/upstream.py` | 42–63 |
| write_graph | `backend/app/ingestion/graph_store.py` | 44–193 |
| upsert_missing_points | `backend/app/ingestion/vector_store.py` | 72–110 |
| _search_lanes parallel | `backend/app/retrieval/answer.py` | 194–240 |
| answer stages / trace | `backend/app/retrieval/answer.py` | 250–480 |
| pack_evidence / _fits | `backend/app/retrieval/packet.py` | 23–76, 224–239 |
| _edge_piece / _display | `backend/app/retrieval/answer.py` | 1259–1289 |
| API ask entry | `backend/app/api/v1/routes/ask.py` | 25–72 |
| Embedding | `backend/app/services/embedding_service.py` | 1–29 |

### B. Benchmark artifacts used

- `evaluation/benchmark-large-index-latest.json`
- `evaluation/benchmark-detailed-latest.json`
- `evaluation/benchmark-suite-latest.json`
- `evaluation/BENCHMARK-OBSERVATIONS.md`

### C. Measurement definitions

| Metric | Start | End |
|--------|-------|-----|
| `ingest.*` steps | `record_step` in pipeline/upstream when `ingestion_benchmark_trace()` active | see `benchmark_trace.py` |
| `01`–`16` ask steps | `_trace_step` when `trace["record_steps"]` | `answer.py` |
| `stage_seconds.*` | Lane thread duration or graph/load block timers | `answer.py` ~331–336 |
| `retrieval_seconds` | `started` → before model | ~421–422 |
| `model_seconds` | `model_started` → after compose | ~457–458 |
| `ask.answer_total` | script wrapper includes preflight + `AnswerService.answer` | `benchmark_index_large.py` |

---

*End of forensic audit.*
