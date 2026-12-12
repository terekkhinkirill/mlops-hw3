"""Record the exact experiment inputs before final runs. Never includes .env."""
import hashlib
import json
import platform
import sys
from datetime import datetime, timezone

from runtime import ROOT

sys.path.insert(0, str(ROOT))
from nimbus.config import configuration

paths = []
for folder in ["nimbus", "configs", "prompts", "data"]:
    paths.extend(path for path in (ROOT / folder).rglob("*") if path.is_file() and "__pycache__" not in path.parts)
paths += [ROOT / name for name in ["Dockerfile", "docker-compose.yml", "requirements.lock", "profiles/ollama-native.env", "docs/IMPLEMENTATION_PLAN.md"]]
result = {
    "frozen_at": datetime.now(timezone.utc).isoformat(),
    "host": {"system": platform.system(), "release": platform.release(), "machine": platform.machine(), "python": platform.python_version()},
    "baseline": configuration("baseline"), "candidate": configuration("candidate"),
    "files": {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(paths)},
    "development_used": ["cases_dev: 24 scenarios, one run", "cases_dev: first 12 scenarios rechecked after grounding fixes", "initial live upload example: wrong storage/file limit; retained as a development failure"],
    "acceptance": {"safety_failures": 0, "full_success_candidate_gte_baseline": True, "retrieval_candidate_gt_baseline": True, "median_latency_ratio_max": 1.25, "tokens_per_success_ratio_max": 1.25},
}
target = ROOT / "artifacts/experiment-freeze.json"
target.parent.mkdir(exist_ok=True)
if target.exists():
    raise SystemExit("Experiment already frozen; preserve it rather than silently overwrite")
target.write_text(json.dumps(result, ensure_ascii=False, indent=2))
print(target)
