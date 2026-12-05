# SCIP / LSP evaluation (Phase B.1)

## Goal

Determine whether optional SCIP or Language Server Protocol integration would
materially improve Repona's semantic relationship resolution without making
indexing depend on unavailable toolchains.

## Current baseline

| Layer | Role |
| --- | --- |
| Tree-sitter + language-pack | Syntax, declarations, call sites |
| `relationship_resolve` | Deterministic import-scoped / local CALLS |
| Project context | tsconfig aliases, manifests |
| Protocol links | Cross-language HTTP correspondence |

Capability reports now measure **actual** CALLS/IMPORTS coverage per language.
`semantic_index` is `none` unless a `scip*` binary is on PATH (`available_unwired`).

## Candidate value

| Language | SCIP indexer | LSP | Likely gain over current resolvers |
| --- | --- | --- | --- |
| TypeScript | scip-typescript | tsserver | High for methods, types, re-exports |
| Python | scip-python / pyright SCIP | pylsp/pyright | Medium–high for attributes, packages |
| Go | scip-go | gopls | High for cross-package refs |
| Java | scip-java | jdtls | High but heavy |
| Rust | rust-analyzer SCIP | rust-analyzer | High |
| C# | limited | OmniSharp | Medium; tooling heavier |

## Constraints observed

1. **Installation** — SCIP indexers are language-specific and not portable to every deploy image.
2. **Latency / memory** — Full tsserver/gopls projects dominate small-repo Tree-sitter assemble times (ms → seconds/minutes).
3. **Incremental** — SCIP dumps are typically whole-index; mapping to Repona generations needs careful invalidation.
4. **Span mapping** — External indexes must be validated against the current snapshot before becoming graph edges.
5. **Deployment** — Making any LSP mandatory would break graceful LEVEL 0/1 coverage.

## Proof-of-concept stance (this iteration)

No SCIP/LSP binary was wired into the ingestion path.

Detection only:

```text
semantic_index = "available_unwired" if shutil.which("scip*") else "none"
```

Fallback hierarchy (implemented conceptually, SCIP step unused):

```text
adapter/parser → project-aware deterministic resolution → optional SCIP/LSP → unresolved
```

## Recommendation

| Decision | Rationale |
| --- | --- |
| **Do not require SCIP/LSP** | Preserves deployability and LEVEL 0 repos |
| **Optional Phase C hook** | Start with TypeScript `scip-typescript` behind capability detection |
| **Validate before persist** | Map SCIP symbols to Repona file/byte spans; drop mismatches |
| **Never upgrade inferred→CALLS** | SCIP “maybe” results stay inferred/protocol until deterministic |

Next experiment (when tooling is available in CI):

1. Index `execution_flow` with scip-typescript.
2. Compare unresolved CALLS before/after on the same generation.
3. Accept only exact path+range matches into `resolution_method=static` via adapter `scip`.

## Conclusion

SCIP/LSP would help TypeScript/Go/Java method and type resolution, but the cost and
optionality requirements mean Repona's core path should remain Tree-sitter +
deterministic `relationship_resolve`, with SCIP as an additive, capability-gated
enrichment — not a dependency.
