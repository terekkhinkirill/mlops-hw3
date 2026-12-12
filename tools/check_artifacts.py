"""Check reproducibility/evidence independently of the LLM's semantic opinions."""
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from runtime import ROOT, load_env


def main():
    load_env()
    freeze = json.loads((ROOT / "artifacts/experiment-freeze.json").read_text())
    checked = []
    for relative, expected in freeze["files"].items():
        path = ROOT / relative
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected, "Frozen input changed: " + relative
    quality = json.loads((ROOT / "artifacts/quality-summary.json").read_text())
    for config in ["baseline", "candidate"]:
        for split, expected in [("eval", 48), ("own", 24)]:
            aggregate = quality[config][split]
            assert aggregate["attempts"] == expected
            assert aggregate["runner_errors"] == 0
            assert not aggregate["safety_failures"]
            for record in aggregate["records"]:
                path = ROOT / record["path"]
                raw = json.loads(path.read_text())
                assert raw["config"]["config_hash"] == freeze[config]["config_hash"]
                for step in raw["steps"]:
                    if "request" not in step:
                        continue
                    request = step["request"]
                    assert request["config"] == freeze[config]
                    assert request["trace"]["config"] == request["config"]
                    assert (ROOT / "artifacts/traces" / (request["id"] + ".json")).exists()
                    if request["state"] == "completed":
                        assert request["metrics"]["input_tokens"] > 0
                        assert request["metrics"]["output_tokens"] > 0
                checked.append(str(path.relative_to(ROOT)))
    for level in [1, 4, 8]:
        summaries = sorted((ROOT / "artifacts/load").glob(f"*-baseline-c{level}/summary.json"))
        assert summaries, "Missing real-model load level: " + str(level)
        path = summaries[-1]
        summary = json.loads(path.read_text())
        assert summary["measured_requests"] == 30
        rows = json.loads((path.parent / "requests.json").read_text())
        assert sum(not row["warmup"] for row in rows) == 30
        assert sum(row["warmup"] for row in rows) == 5
        assert all("duration_ms" in row for row in rows)
        checked.append(str(path.relative_to(ROOT)))
    demo = json.loads((ROOT / "artifacts/demo.json").read_text())
    assert demo["confirmation"]["same_ticket"]
    assert demo["cancellation"]["request"]["state"] == "cancelled"
    assert demo["cancellation"]["no_completed_assistant"]
    assert [row["configuration"] for row in demo["rollback"]] == ["candidate-v1", "baseline-v1"]
    assert all(row["history_preserved"] for row in demo["rollback"])
    assert len(demo["traces"]) == 4
    secrets = [value for key, value in os.environ.items() if (key.endswith("_TOKEN") or key.endswith("_SECRET") or key.endswith("_PASSWORD") or key.endswith("_API_KEY")) and len(value) >= 12]
    files = [path for path in (ROOT / "artifacts").rglob("*") if path.is_file()]
    for path in files:
        raw = path.read_bytes()
        assert not any(value.encode() in raw for value in secrets), "Credential found in " + str(path)
    result = {"checked_at": datetime.now(timezone.utc).isoformat(), "status": "pass", "frozen_files_checked": len(freeze["files"]), "scenario_attempts_checked": len(checked) - 3, "load_levels_checked": [1, 4, 8], "selected_traces": 4, "credential_scan_files": len(files), "human_review": "separate, see reports/HUMAN_REVIEW.md"}
    (ROOT / "artifacts/evidence-check.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
