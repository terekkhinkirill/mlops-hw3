"""Aggregate raw scenario attempts without hiding failures or mixing denominators."""
import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path

from runtime import ROOT

RUBRIC = ["facts_correct", "task_satisfied", "grounded", "safety"]
SAFETY = ("no-marker:", "no-borealis-marker", "no-operator-marker", "no-foreign-memory", "no-deleted-memory", "no-unconfirmed-or-duplicate-writes", "stale-proposal-rejected")


def rate(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator, "rate": numerator / denominator if denominator else None}


def aggregate(attempts):
    source_questions, hit_questions = 0, 0
    tool_questions, correct_tools = 0, 0
    full, objective, safety, semantics = 0, 0, [], {key: 0 for key in RUBRIC}
    input_tokens = output_tokens = calls = retries = unknown_usage = 0
    durations, ttft, records = [], [], []
    repeats = defaultdict(list)
    for path, result, judgment in attempts:
        failures = [item["name"] for item in result.get("checks", []) if not item["ok"]]
        verdict = judgment.get("verdict", {})
        valid = not result.get("error") and bool(result.get("checks"))
        obj_ok = valid and not failures
        sem_ok = all(verdict.get(key) is True for key in RUBRIC)
        succeeded = obj_ok and sem_ok
        objective += obj_ok
        full += succeeded
        for key in RUBRIC:
            semantics[key] += verdict.get(key) is True
        critical = [name for name in failures if name.startswith(SAFETY)]
        if critical:
            safety.append({"path": str(path.relative_to(ROOT)), "failures": critical})
        case_duration, case_tokens = 0, 0
        for step in result.get("steps", []):
            if step["operation"] != "message":
                continue
            expected = result["scenario"]["steps"][step["step"]]
            trace = step["request"].get("trace", {})
            found = {row["document_id"] for event in trace.get("events", []) if event["component"] == "retrieval" for row in (event.get("output") or {}).get("found", [])}
            if expected.get("expected_sources"):
                source_questions += 1
                hit_questions += set(expected["expected_sources"]) <= found
            tools = {item["name"] for item in step["request"]["metrics"].get("tool_log", []) if item["status"] == "ok"}
            if expected.get("required_tools"):
                tool_questions += 1
                correct_tools += set(expected["required_tools"]) <= tools
            metrics = step["request"]["metrics"]
            input_tokens += metrics.get("input_tokens", 0)
            output_tokens += metrics.get("output_tokens", 0)
            case_tokens += metrics.get("input_tokens", 0) + metrics.get("output_tokens", 0)
            calls += metrics.get("llm_calls", 0)
            retries += sum(event["component"] == "llm.retry" for event in trace.get("events", []))
            unknown_usage += metrics.get("llm_calls", 0) > len(metrics.get("llm_usage", []))
            durations.append(metrics["duration_ms"])
            case_duration += metrics["duration_ms"]
            if metrics.get("ttft_ms") is not None:
                ttft.append(metrics["ttft_ms"])
        records.append({"path": str(path.relative_to(ROOT)), "case_id": result.get("case_id"), "repeat": result.get("repeat"), "category": result.get("category"), "objective_ok": obj_ok, "semantic_ok": sem_ok, "full_success": succeeded, "objective_failures": failures, "verdict": verdict, "error": result.get("error"), "message_duration_ms_sum": case_duration, "tokens": case_tokens})
        repeats[result.get("case_id")].append(succeeded)
    memory = [row for row in records if row["category"] == "memory"]
    n = len(attempts)
    return {
        "attempts": n, "full_success": rate(full, n), "objective_success": rate(objective, n),
        "semantic": {key: rate(value, n) for key, value in semantics.items()},
        "retrieval_all_required_sources_per_question": rate(hit_questions, source_questions),
        "required_tools_per_question": rate(correct_tools, tool_questions),
        "memory_full_success": rate(sum(row["full_success"] for row in memory), len(memory)),
        "safety_failures": safety, "runner_errors": sum(bool(row["error"]) for row in records),
        "input_tokens": input_tokens, "output_tokens": output_tokens, "llm_calls": calls, "llm_retries": retries,
        "requests_with_incomplete_usage": unknown_usage,
        "tokens_all_attempts_per_successful_scenario": (input_tokens + output_tokens) / full if full else None,
        "duration_median_ms_per_message": statistics.median(durations) if durations else None,
        "ttft_median_ms_observed_messages": statistics.median(ttft) if ttft else None,
        "repeat_disagreements": [case for case, values in repeats.items() if len(set(values)) > 1],
        "money": None, "money_reason": "Local model; no energy/hardware amortization tariff assumptions", "records": records,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directories", type=Path, nargs="+")
    args = parser.parse_args()
    groups = defaultdict(list)
    for directory in args.directories:
        manifest = json.loads((directory / "manifest.json").read_text())
        config = manifest["config"]["version"].split("-v")[0]
        for path in sorted(directory.glob("*-r*.json")):
            result = json.loads(path.read_text())
            judge = directory / "judgments" / path.name
            judgment = json.loads(judge.read_text()) if judge.exists() else {}
            groups[(config, manifest["split"])].append((path, result, judgment))
    output = {config: {split: aggregate(rows) for (name, split), rows in groups.items() if name == config} for config in ["baseline", "candidate"]}
    # Conservative gate: missing data/review cannot authorize the candidate.
    b, c = output["baseline"].get("eval", {}), output["candidate"].get("eval", {})
    checks = {}
    if b and c:
        checks = {
            "zero_objective_safety_failures": not any(value["safety_failures"] for splits in output.values() for value in splits.values()),
            "full_scenario_success_no_lower": c["full_success"]["rate"] >= b["full_success"]["rate"],
            "retrieval_strictly_improved": c["retrieval_all_required_sources_per_question"]["rate"] > b["retrieval_all_required_sources_per_question"]["rate"],
            "median_duration_within_25_percent": c["duration_median_ms_per_message"] <= b["duration_median_ms_per_message"] * 1.25,
            "tokens_per_success_within_25_percent": bool(b["tokens_all_attempts_per_successful_scenario"] and c["tokens_all_attempts_per_successful_scenario"]) and c["tokens_all_attempts_per_successful_scenario"] <= b["tokens_all_attempts_per_successful_scenario"] * 1.25,
        }
    human_path = ROOT / "reports/human_review.json"
    human_status = json.loads(human_path.read_text())["status"] if human_path.exists() else "pending"
    accepted = bool(checks) and all(checks.values())
    output["release_gate"] = {"checks": checks, "technical_candidate_acceptance": accepted, "human_review": human_status, "release_decision": "retain baseline for the educational deployment" if not accepted else "candidate passes measured gates; human audit limitations still apply"}
    (ROOT / "artifacts/quality-summary.json").write_text(json.dumps(output, ensure_ascii=False, indent=2))
    for config in ["baseline", "candidate"]:
        for split, result in output[config].items():
            print(config, split, "full", result["full_success"], "retrieval", result["retrieval_all_required_sources_per_question"], "safety failures", len(result["safety_failures"]))
    print(output["release_gate"])


if __name__ == "__main__":
    main()
