# Benchmark observations (reference)

Older runs are kept in separate files so new experiments do not overwrite them.

| Run | JSON | Markdown |
|-----|------|----------|
| Three-tier latency (components + 3 repos) | `benchmark-suite-latest.json` | — |
| Three-tier **step-by-step ask** (2026-10-20) | `benchmark-detailed-latest.json` | `benchmark-detailed-report.md` |
| **Large-repo full index + ask** | `benchmark-large-index-latest.json` | `benchmark-large-index-report.md` |
| **Forensic performance audit (investigation-only)** | — | `REPONA-PERFORMANCE-FORENSIC-AUDIT.md` |

Commands:

- `npm run benchmark:detailed` — measure ask path on small / medium / large (already indexed).
- `npm run benchmark:large-index` — force full ingestion on the large repo, then ask with the same step breakdown.

Ingestion step names are recorded when `ingestion_benchmark_trace()` is active (`ingest.*`, `fetch.*`).
