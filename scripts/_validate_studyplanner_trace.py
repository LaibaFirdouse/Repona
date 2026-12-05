"""Offline StudyPlanner execution-trace validation (no live API required).

Compares CALLS resolution before/after @/ alias support and shows the
investigation plan + HTTP route binding for the generate-plan flow.
"""

from __future__ import annotations

from pathlib import Path

from app.ingestion.assemble import SourceBlob, assemble_generation, _js_alias_targets
from app.retrieval.execution_trace import (
    build_investigation_plan,
    _http_routes_in_text,
)
from app.retrieval.question_intent import classify_intent
from app.storage.identity import repository_id

ROOT = Path("/tmp/studyplanner-src")
if not ROOT.exists():
    raise SystemExit(f"StudyPlanner source missing at {ROOT}")


def blobs() -> list[SourceBlob]:
    items: list[SourceBlob] = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(ROOT))
        if rel.startswith(".git/") or "node_modules" in rel:
            continue
        if path.suffix.lower() not in {".ts", ".tsx", ".js", ".jsx", ".md"} and path.name not in {
            "package.json",
            "tsconfig.json",
        }:
            continue
        items.append(SourceBlob(rel, "100644", "x", path.read_bytes()))
    return items


def summarize(draft) -> dict:
    calls = [e for e in draft.edges if e.relationship == "CALLS"]
    imports = [e for e in draft.edges if e.relationship == "IMPORTS"]
    by_id = {s.id: s for s in draft.symbols}
    interesting = []
    for edge in calls:
        if edge.mentioned_name not in {"connectDB", "generateTasks", "getServerSession", "fetch"}:
            if edge.resolution != "resolved":
                continue
        src = by_id.get(edge.source_id)
        tgt = by_id.get(edge.target_id)
        interesting.append(
            {
                "caller": src.qualified_name if src else "?",
                "mention": edge.mentioned_name,
                "resolution": edge.resolution,
                "callee": tgt.qualified_name if tgt else "file/unresolved",
            }
        )
    return {
        "files": len(draft.files),
        "calls_total": len(calls),
        "calls_resolved": sum(1 for e in calls if e.resolution == "resolved"),
        "imports_at": sum(1 for e in imports if e.mentioned_name.startswith("@/")),
        "imports_at_resolved": sum(
            1 for e in imports if e.mentioned_name.startswith("@/") and e.resolution == "resolved"
        ),
        "interesting_calls": interesting[:30],
    }


REPO = str(repository_id("https://github.com/LaibaFirdouse/StudyPlanner"))
draft = assemble_generation(REPO, "f" * 40, blobs(), "a" * 64, "44444444-4444-4444-8444-444444444444", workers=1)
summary = summarize(draft)

overview_q = "Tell me about this repo"
flow_q = (
    "Trace the complete request flow when a user generates a new study plan. "
    "Start from the frontend click handler and follow the actual HTTP request through "
    "authentication, validation, AI generation or rule-engine logic, MongoDB persistence, "
    "API response and frontend state update."
)
vague_followup = "Explain me the exact request flow here"

page = (ROOT / "app" / "page.tsx").read_text()
routes = _http_routes_in_text(page)
plan = build_investigation_plan(flow_q)

print("=== StudyPlanner offline validation ===")
paths = {f.relative_path for f in draft.files}
print("alias targets @/lib/db:", _js_alias_targets("@/lib/db", paths))
print("alias targets @/lib/ruleEngine:", _js_alias_targets("@/lib/ruleEngine", paths))
print("summary:", {k: v for k, v in summary.items() if k != "interesting_calls"})
print("resolved generate/db calls:")
for row in summary["interesting_calls"]:
    if row["mention"] in {"connectDB", "generateTasks"}:
        print(" ", row)

print("\nintent overview:", classify_intent(overview_q))
print("intent flow:", classify_intent(flow_q))
print("intent vague follow-up:", classify_intent(vague_followup))
print("http routes in app/page.tsx:", routes)
print("investigation stages:", [s.key for s in plan.stages])
print("path hints:", plan.path_hints)
print("feature terms:", plan.feature_terms[:8])

# Expected route file present?
expected = "app/api/generate-plan/route.ts"
print("generate-plan route indexed:", expected in paths)
print(
    "NOTE: Live /ask validation requires a re-index so Neo4j CALLS edges pick up @/ resolution; "
    "query-time HTTP route follow-up and unique-name call follow-up work without re-index."
)
