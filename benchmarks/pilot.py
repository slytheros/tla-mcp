"""Validate and score externally collected paired sessions without launching agents."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict
from pathlib import Path

from .runner import ORACLE, TASKS, _oracle_entry
from .score import BenchmarkRecord, paired_metrics, score
from .slytheros.adapter import digest, read_json

PILOT = TASKS / "pilot.json"


def schedule() -> list[tuple[str, str]]:
    return [(task["id"], condition) for task in read_json(PILOT)["tasks"] for condition in task["order"]]


def score_sessions(data: dict) -> dict:
    """Bind all results to one frozen protocol, with explicit identities and limits."""
    protocol = read_json(PILOT)
    if data["revision"] != protocol["revision"] or data["pilot_sha256"] != digest(PILOT):
        raise ValueError("Session protocol or source revision differs")
    if data["oracle_sha256"] != digest(ORACLE):
        raise ValueError("Session oracle differs")
    for field in ("model", "reasoning", "harness", "permissions", "toolchain", "budget_approval"):
        if not data[field]:
            raise ValueError(f"Missing pilot setting: {field}")
    budget = data["session_budget"]
    for field in ("seconds", "tokens", "cost"):
        if not math.isfinite(budget[field]) or budget[field] <= 0:
            raise ValueError(f"Invalid session budget: {field}")
    sessions = data["sessions"]
    planned = schedule()
    observed = [(item["case_id"], item["condition"]) for item in sessions]
    if observed != planned[:len(observed)]:
        raise ValueError("Sessions must follow the frozen task and condition order")
    if len({item["workspace_id"] for item in sessions}) != len(sessions):
        raise ValueError("Each session needs a fresh workspace")
    oracle = read_json(ORACLE)
    expected = {task["id"]: _oracle_entry(oracle[task["id"]]) for task in protocol["tasks"]}
    records = []
    results = []
    for item in sessions:
        if not item["session_id"] or not item["workspace_id"] or not isinstance(item["tool_calls"], list):
            raise ValueError("Missing session identity or tool call list")
        if item["status"] not in {"ok", "timeout", "error", "cancelled", "budget_exceeded"}:
            raise ValueError("Unknown session status")
        elapsed = item["elapsed_seconds"]
        cost = item["cost"]
        counts = (item["input_tokens"], item["output_tokens"])
        if any(value is not None and (type(value) is not int or value < 0) for value in counts):
            raise ValueError("Invalid token counts")
        tokens = sum(counts) if None not in counts else None
        if not all(math.isfinite(value) and value >= 0 for value in (elapsed, cost, item["warmup_seconds"])):
            raise ValueError("Invalid elapsed time, cost or warm-up")
        status = item["status"]
        if elapsed > budget["seconds"] or cost > budget["cost"] or (tokens is not None and tokens > budget["tokens"]):
            status = "budget_exceeded"
        facts = item["facts"]
        if not isinstance(facts, list) or not all(isinstance(row, list) and all(isinstance(v, str) for v in row)
                                                  for row in facts):
            status = "error"
            facts = []
        record = BenchmarkRecord(item["case_id"], item["condition"], item["session_id"], status,
                                 tuple(map(tuple, facts)), elapsed, tokens, pair_id=data["pilot_id"])
        records.append(record)
        results.append({"session": item, "status": status, "score": asdict(score(record, expected[record.case_id]))})
    return {"schema_version": 1, "complete": len(sessions) == len(planned), "planned_sessions": len(planned),
            "settings": {key: value for key, value in data.items() if key != "sessions"},
            "results": results, "metrics": paired_metrics(records, expected)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=Path, help="Local session JSON to score")
    args = parser.parse_args()
    result = score_sessions(read_json(args.sessions)) if args.sessions else {
        "protocol": read_json(PILOT), "pilot_sha256": digest(PILOT), "oracle_sha256": digest(ORACLE)}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
