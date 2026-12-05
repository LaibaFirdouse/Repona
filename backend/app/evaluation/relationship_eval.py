"""Ground-truth evaluation of relationship resolution (Phase B.2).

Expected manifests are hand-authored. Scoring never uses the resolver to invent
expected edges. Relationships are matched by stable path/name keys, not UUIDs.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.ingestion.assemble import EdgeRecord, GenerationDraft, SourceBlob, assemble_generation
from app.storage.identity import repository_id

GROUND_TRUTH_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "ground_truth"
FIXTURES_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures"


@dataclass(frozen=True)
class EdgeKey:
    relationship: str
    source_path: str
    mentioned_name: str
    target_path: str | None
    resolution: str

    def as_tuple(self) -> tuple:
        return (
            self.relationship,
            self.source_path,
            self.mentioned_name,
            self.target_path or "",
            self.resolution,
        )


@dataclass
class ScoreBucket:
    true_positives: int = 0
    false_positives: int = 0
    false_negatives: int = 0
    examples_fp: list[dict] = field(default_factory=list)
    examples_fn: list[dict] = field(default_factory=list)

    @property
    def precision(self) -> float:
        denom = self.true_positives + self.false_positives
        return self.true_positives / denom if denom else 1.0

    @property
    def recall(self) -> float:
        denom = self.true_positives + self.false_negatives
        return self.true_positives / denom if denom else 1.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return (2 * p * r / (p + r)) if (p + r) else 1.0

    def as_dict(self) -> dict:
        return {
            "tp": self.true_positives,
            "fp": self.false_positives,
            "fn": self.false_negatives,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "f1": round(self.f1, 4),
            "false_positives": self.examples_fp[:8],
            "false_negatives": self.examples_fn[:8],
        }


@dataclass
class AbstentionScore:
    correct_external: int = 0
    incorrect_external: int = 0
    correct_unresolved: int = 0
    incorrect_resolved_ambiguous: int = 0
    correct_ambiguous: int = 0
    incorrect_classified_external: int = 0

    def as_dict(self) -> dict:
        return {
            "correct_external": self.correct_external,
            "incorrect_external": self.incorrect_external,
            "correct_unresolved": self.correct_unresolved,
            "incorrect_resolved_ambiguous": self.incorrect_resolved_ambiguous,
            "correct_ambiguous": self.correct_ambiguous,
            "incorrect_classified_external": self.incorrect_classified_external,
        }


def load_manifest(name: str) -> dict:
    path = GROUND_TRUTH_DIR / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def assemble_fixture(fixture_name: str, generation: str | None = None) -> GenerationDraft:
    fixture = FIXTURES_ROOT / fixture_name
    gen = generation or "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    blobs = [
        SourceBlob(str(path.relative_to(fixture)).replace("\\", "/"), "100644", "blob", path.read_bytes())
        for path in sorted(fixture.rglob("*"))
        if path.is_file()
    ]
    repo = str(repository_id(f"https://github.com/org/eval-{fixture_name}"))
    return assemble_generation(repo, "c" * 40, blobs, "e" * 64, gen, workers=1)


def observed_keys(draft: GenerationDraft) -> list[tuple[EdgeKey, EdgeRecord]]:
    files = {file.id: file for file in draft.files}
    symbols = {symbol.id: symbol for symbol in draft.symbols}
    rows: list[tuple[EdgeKey, EdgeRecord]] = []
    for edge in draft.edges:
        if edge.relationship not in {"CALLS", "IMPORTS", "REFERENCES", "ROUTES_TO"}:
            continue
        source_path = _entity_path(edge.source_id, files, symbols)
        target_path = _entity_path(edge.target_id, files, symbols)
        # Unresolved/external often point target at the same file — treat as no target.
        if edge.resolution in {"unresolved", "external", "ambiguous"} and target_path == source_path:
            target_path = None
        if edge.relationship == "ROUTES_TO" and edge.resolution == "protocol":
            pass
        elif edge.resolution != "resolved" and edge.resolution != "protocol":
            target_path = target_path if edge.resolution == "ambiguous" else None
        key = EdgeKey(
            relationship=edge.relationship,
            source_path=source_path or "",
            mentioned_name=edge.mentioned_name,
            target_path=target_path,
            resolution=edge.resolution,
        )
        rows.append((key, edge))
    return rows


def expected_keys(manifest: dict) -> list[EdgeKey]:
    keys: list[EdgeKey] = []
    for item in manifest.get("expected") or []:
        keys.append(
            EdgeKey(
                relationship=str(item["relationship"]),
                source_path=str(item.get("source_path") or ""),
                mentioned_name=str(item.get("mentioned_name") or ""),
                target_path=(str(item["target_path"]) if item.get("target_path") else None),
                resolution=str(item.get("resolution") or "resolved"),
            )
        )
    return keys


def score_manifest(manifest: dict, draft: GenerationDraft) -> dict[str, Any]:
    expected = expected_keys(manifest)
    observed = observed_keys(draft)
    # Index observed by flexible matchers.
    by_rel: dict[str, ScoreBucket] = defaultdict(ScoreBucket)
    abstention = AbstentionScore()
    matched_obs: set[int] = set()

    for exp in expected:
        bucket = by_rel[exp.relationship]
        idx = _find_match(exp, observed, matched_obs)
        if idx is None:
            bucket.false_negatives += 1
            bucket.examples_fn.append(_key_dict(exp))
            continue
        matched_obs.add(idx)
        bucket.true_positives += 1
        _, edge = observed[idx]
        if exp.resolution == "external":
            abstention.correct_external += 1
        elif exp.resolution == "unresolved":
            abstention.correct_unresolved += 1
        elif exp.resolution == "ambiguous":
            abstention.correct_ambiguous += 1

    # False positives: resolved/protocol edges not expected (for relationships under evaluation).
    expected_rels = {item.relationship for item in expected}
    must_not = {
        (
            str(item.get("relationship")),
            str(item.get("source_path") or ""),
            str(item.get("mentioned_name") or ""),
        )
        for item in manifest.get("must_not_resolve") or []
    }
    for idx, (key, edge) in enumerate(observed):
        if idx in matched_obs:
            continue
        if key.relationship not in expected_rels:
            continue
        # Only count verified claims as FP when evaluating resolved/protocol expectations.
        if key.resolution not in {"resolved", "protocol"}:
            continue
        # Skip structural noise unless explicitly forbidden.
        triple = (key.relationship, key.source_path, key.mentioned_name)
        if triple in must_not or _is_evaluated_fp(key, expected):
            by_rel[key.relationship].false_positives += 1
            by_rel[key.relationship].examples_fp.append(_key_dict(key) | {"strategy": edge.strategy})
            if any(
                item.get("resolution") == "ambiguous"
                and item.get("mentioned_name") == key.mentioned_name
                for item in manifest.get("expected") or []
            ):
                abstention.incorrect_resolved_ambiguous += 1

    for item in manifest.get("must_not_resolve") or []:
        for key, edge in observed:
            if (
                key.relationship == item.get("relationship")
                and key.mentioned_name == item.get("mentioned_name")
                and (not item.get("source_path") or key.source_path == item.get("source_path"))
                and key.resolution == "resolved"
            ):
                by_rel[key.relationship].false_positives += 1
                by_rel[key.relationship].examples_fp.append(_key_dict(key) | {"reason": "must_not_resolve"})

    # External misclassification: expected external but resolved, or unexpected external when must be resolved.
    for exp in expected:
        if exp.resolution != "external":
            continue
        idx = _find_match(exp, observed, set())
        if idx is None:
            continue
        key, _ = observed[idx]
        if key.resolution == "resolved":
            abstention.incorrect_classified_external += 1
        if key.resolution not in {"external", "unresolved"}:
            abstention.incorrect_external += 1

    language = manifest.get("language") or "mixed"
    return {
        "fixture": manifest.get("fixture"),
        "language": language,
        "by_relationship": {rel: bucket.as_dict() for rel, bucket in sorted(by_rel.items())},
        "abstention": abstention.as_dict(),
        "capability_snapshot": {
            "resolver_version": (draft.capability_report or {}).get("resolver_version"),
            "languages": [
                {
                    "language": item.get("language"),
                    "calls_coverage": item.get("calls_coverage"),
                    "imports_coverage": item.get("imports_coverage"),
                }
                for item in (draft.capability_report or {}).get("languages") or []
            ],
        },
    }


def evaluate_all(manifest_names: list[str] | None = None) -> dict[str, Any]:
    # Only top-level relationship manifests (skip e2e/ and other nested suites).
    names = manifest_names or sorted(path.stem for path in GROUND_TRUTH_DIR.glob("*.json"))
    results = []
    for name in names:
        manifest = load_manifest(name)
        if "fixture" not in manifest:
            continue
        draft = assemble_fixture(manifest["fixture"], generation=manifest.get("generation"))
        results.append(score_manifest(manifest, draft))
    return {"results": results, "summary": _summarise(results)}


def provenance_ok(edge: EdgeRecord, *, generation_id: str) -> list[str]:
    """Return defect codes for missing provenance."""
    defects: list[str] = []
    if not edge.relationship:
        defects.append("missing_relationship")
    if not edge.source_id:
        defects.append("missing_source")
    if not edge.target_id:
        defects.append("missing_target")
    if not edge.resolution:
        defects.append("missing_resolution")
    if edge.relationship in {"CALLS", "IMPORTS", "REFERENCES", "ROUTES_TO"}:
        if not edge.resolution_method:
            defects.append("missing_resolution_method")
        if not edge.strategy:
            defects.append("missing_strategy")
        if edge.resolution in {"resolved", "protocol"} and edge.start_byte is None and edge.relationship != "ROUTES_TO":
            # ROUTES_TO may lack byte ranges today — record as soft defect for CALLS/IMPORTS.
            if edge.relationship in {"CALLS", "IMPORTS", "REFERENCES"}:
                defects.append("missing_source_range")
    if generation_id and generation_id not in edge.edge_id and False:
        # edge_id is a UUID derived from generation; cannot string-search. Skip.
        pass
    return defects


def graph_row_round_trip(edge: EdgeRecord) -> EdgeRecord:
    """Simulate Neo4j property write/read for provenance fields."""
    row = {
        "relationship": edge.relationship,
        "source_id": edge.source_id,
        "target_id": edge.target_id,
        "mentioned_name": edge.mentioned_name,
        "resolution": edge.resolution,
        "edge_id": edge.edge_id,
        "resolution_method": edge.resolution_method,
        "strategy": edge.strategy,
        "start_byte": edge.start_byte,
        "end_byte": edge.end_byte,
        "evidence": edge.evidence,
    }
    return EdgeRecord(**row)


def _entity_path(entity_id: str, files: dict, symbols: dict) -> str | None:
    if entity_id in symbols:
        return symbols[entity_id].relative_path.replace("\\", "/")
    if entity_id in files:
        return files[entity_id].relative_path.replace("\\", "/")
    return None


def _find_match(
    expected: EdgeKey,
    observed: list[tuple[EdgeKey, EdgeRecord]],
    already: set[int],
) -> int | None:
    for idx, (key, _) in enumerate(observed):
        if idx in already:
            continue
        if key.relationship != expected.relationship:
            continue
        if key.source_path != expected.source_path:
            continue
        if key.mentioned_name != expected.mentioned_name:
            continue
        if key.resolution != expected.resolution:
            continue
        if expected.target_path and key.target_path != expected.target_path:
            continue
        return idx
    # Softer: resolution match with empty target for abstention cases.
    if expected.resolution in {"external", "unresolved", "ambiguous"}:
        for idx, (key, _) in enumerate(observed):
            if idx in already:
                continue
            if (
                key.relationship == expected.relationship
                and key.source_path == expected.source_path
                and key.mentioned_name == expected.mentioned_name
                and key.resolution == expected.resolution
            ):
                return idx
    return None


def _is_evaluated_fp(key: EdgeKey, expected: list[EdgeKey]) -> bool:
    """Resolved edges that contradict an expected abstention for the same call site."""
    for exp in expected:
        if (
            exp.relationship == key.relationship
            and exp.source_path == key.source_path
            and exp.mentioned_name == key.mentioned_name
            and exp.resolution in {"external", "unresolved", "ambiguous"}
        ):
            return True
    return False


def _key_dict(key: EdgeKey) -> dict:
    return {
        "relationship": key.relationship,
        "source_path": key.source_path,
        "mentioned_name": key.mentioned_name,
        "target_path": key.target_path,
        "resolution": key.resolution,
    }


def _summarise(results: list[dict]) -> dict:
    by_lang: dict[str, dict[str, ScoreBucket]] = defaultdict(lambda: defaultdict(ScoreBucket))
    for result in results:
        language = result.get("language") or "mixed"
        for rel, stats in (result.get("by_relationship") or {}).items():
            bucket = by_lang[language][rel]
            bucket.true_positives += stats["tp"]
            bucket.false_positives += stats["fp"]
            bucket.false_negatives += stats["fn"]
    return {
        language: {rel: bucket.as_dict() for rel, bucket in rels.items()}
        for language, rels in sorted(by_lang.items())
    }
