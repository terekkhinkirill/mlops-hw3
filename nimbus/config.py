import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def source_fingerprint():
    paths = sorted([*(ROOT / "nimbus").glob("*.py"), ROOT / "nimbus/schema.sql", ROOT / "requirements.lock"])
    return digest({str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})


def configuration(name=None):
    name = name or os.getenv("AGENT_CONFIG", "baseline")
    if name not in {"baseline", "candidate"}:
        raise ValueError("Unknown configuration")
    config = json.loads((ROOT / "configs" / f"{name}.json").read_text())
    parent = config.pop("extends", None)
    if parent:
        config = configuration(parent) | config
    config.pop("config_hash", None)
    config["source_hash"] = source_fingerprint()
    config["prompt_hash"] = hashlib.sha256((ROOT / "prompts" / (config["prompt_version"] + ".txt")).read_bytes()).hexdigest()
    config["config_hash"] = digest(config)
    return config


def corpus():
    return [json.loads(line) for line in (ROOT / "data/knowledge.jsonl").read_text().splitlines() if line.strip()]
