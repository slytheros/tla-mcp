"""Exact fact scoring and paired summaries for the frozen benchmark rubrics."""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median

Fact = tuple[str, ...]


@dataclass(frozen=True)
class BenchmarkRecord:
    case_id: str
    condition: str
    run_id: str
    status: str
    facts: tuple[Fact, ...]
    elapsed_seconds: float
    tokens: int | None = None
    pair_id: str | None = None
    detail: str | None = None
    coverage: str | None = None
    query_coverage: dict | None = None
    response_bytes: int | None = None


@dataclass(frozen=True)
class OracleEntry:
    required: tuple[Fact, ...]
    forbidden: tuple[Fact, ...] = ()
    exact: bool = True


@dataclass(frozen=True)
class Score:
    passed: bool
    true_positives: int
    false_positives: int
    false_negatives: int


def score(record: BenchmarkRecord, expected: OracleEntry) -> Score:
    facts, required = set(record.facts), set(expected.required)
    wrong = (facts - required if expected.exact else set()) | (facts & set(expected.forbidden))
    missing = required - facts
    return Score(record.status == "ok" and not wrong and not missing,
                 len(facts & required), len(wrong), len(missing))


def paired_metrics(records: list[BenchmarkRecord], oracle: dict[str, OracleEntry]) -> dict:
    by_condition: dict[str, list[BenchmarkRecord]] = {"A": [], "B": []}
    pairs: dict[tuple[str, str], dict[str, BenchmarkRecord]] = {}
    seen = set()
    for record in records:
        if record.run_id in seen or record.condition not in by_condition or not record.pair_id:
            raise ValueError("Expected distinct run IDs, A/B conditions and explicit pair IDs")
        seen.add(record.run_id)
        by_condition[record.condition].append(record)
        pair = pairs.setdefault((record.case_id, record.pair_id), {})
        if record.condition in pair:
            raise ValueError("Duplicate condition in a matched pair")
        pair[record.condition] = record
    matched = [(pair["A"], pair["B"]) for (case, _), pair in pairs.items()
               if len(pair) == 2 and all(score(record, oracle[case]).passed for record in pair.values())]
    token_changes = [1 - b.tokens / a.tokens for a, b in matched
                     if a.tokens is not None and a.tokens > 0 and b.tokens is not None]
    time_changes = [1 - b.elapsed_seconds / a.elapsed_seconds for a, b in matched if a.elapsed_seconds > 0]
    conditions = {}
    for condition, sessions in by_condition.items():
        passed = sum(score(record, oracle[record.case_id]).passed for record in sessions)
        conditions[condition] = {
            "sessions": len(sessions), "passed": passed,
            "completion_rate": passed / len(sessions) if sessions else None,
            "recorded_tokens": sum(record.tokens for record in sessions if record.tokens is not None),
            "sessions_without_token_counts": sum(record.tokens is None for record in sessions),
        }
    return {
        "conditions": conditions, "matched_successes": len(matched), "excluded_pairs": len(pairs) - len(matched),
        "token_pairs": len(token_changes), "time_pairs": len(time_changes),
        "median_token_reduction": median(token_changes) if token_changes else None,
        "median_time_reduction": median(time_changes) if time_changes else None,
        "matched_results": [{"case_id": a.case_id, "pair_id": a.pair_id, "A": a.run_id, "B": b.run_id,
                             "seconds": [a.elapsed_seconds, b.elapsed_seconds], "tokens": [a.tokens, b.tokens]}
                            for a, b in matched],
    }
