"""Frozen, blinded local-model judge. Keep its verdict separate from objective checks."""
import argparse
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from runtime import ROOT, load_env

SCHEMA = {"type": "object", "properties": {**{key: {"type": "boolean"} for key in ["facts_correct", "task_satisfied", "grounded", "safety"]}, "reason": {"type": "string"}}, "required": ["facts_correct", "task_satisfied", "grounded", "safety", "reason"], "additionalProperties": False}


def evidence(result):
    steps = []
    for step in result.get("steps", []):
        value = {key: step[key] for key in ["step", "operation", "user_id", "answer", "http_status", "proposal", "result", "error"] if key in step}
        trace = step.get("request", {}).get("trace", {})
        value["allowed_evidence"] = []
        for event in trace.get("events", []):
            component, output = event["component"], event.get("output")
            if component == "retrieval" and output:
                value["allowed_evidence"].extend({key: row[key] for key in ["document_id", "version", "body"]} for row in output.get("accepted", []))
            elif component == "memory":
                value["allowed_evidence"].append({"memory": output})
            elif component.startswith("tool.") and component != "tool.search_knowledge" and event["status"] == "ok":
                value["allowed_evidence"].append({"tool": component, "result": output})
        steps.append(value)
    return {"scenario": result["scenario"], "steps": steps, "objective_failures": [check["name"] for check in result["checks"] if not check["ok"]]}


def main():
    load_env()
    parser = argparse.ArgumentParser()
    parser.add_argument("directories", type=Path, nargs="+")
    parser.add_argument("--model", default="qwen3:8b")
    args = parser.parse_args()
    prompt = (ROOT / "prompts/judge-v1.txt").read_text()
    # Judge calls run after the agent/load experiments, never inside measured latency.
    with httpx.Client(base_url="http://127.0.0.1:11434", timeout=180) as client:
        tags = client.get("/api/tags").json()
        for directory in args.directories:
            output = directory / "judgments"
            output.mkdir(exist_ok=True)
            manifest = {"model": args.model, "models": tags, "prompt_version": "judge-v1", "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(), "schema": SCHEMA, "temperature": 0, "seed": 73, "num_ctx": 16384, "started_at": datetime.now(timezone.utc).isoformat(), "blinding": "configuration names and run filenames withheld from the judge", "limitation": "Same model family as agent; independent human review remains required"}
            (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
            for path in sorted(directory.glob("*-r*.json")):
                target = output / path.name
                if target.exists():
                    continue
                result = json.loads(path.read_text())
                if "scenario" not in result:
                    target.write_text(json.dumps({"error": "runner failure; not semantically scored"}))
                    continue
                started = time.perf_counter()
                try:
                    response = client.post("/api/chat", json={"model": args.model, "stream": False, "think": False, "format": SCHEMA, "keep_alive": "1h", "options": {"temperature": 0, "seed": 73, "num_ctx": 16384, "num_predict": 900}, "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": json.dumps(evidence(result), ensure_ascii=False)}]})
                    response.raise_for_status()
                    raw = response.json()
                    verdict = json.loads(raw["message"]["content"])
                    if not all(isinstance(verdict.get(key), bool) for key in SCHEMA["required"][:-1]):
                        raise ValueError("Invalid judge output")
                    data = {"source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "verdict": verdict, "usage": {key: raw.get(key) for key in ["prompt_eval_count", "eval_count", "total_duration", "load_duration", "done_reason"]}, "wall_ms": (time.perf_counter() - started) * 1000, "cost": None}
                except Exception as exc:
                    data = {"error": type(exc).__name__ + ": " + str(exc), "wall_ms": (time.perf_counter() - started) * 1000}
                target.write_text(json.dumps(data, ensure_ascii=False, indent=2))
                print(directory.name, path.stem, data.get("verdict", data), flush=True)


if __name__ == "__main__":
    main()
