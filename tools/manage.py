import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from runtime import ROOT, base_url, docker, load_env


def bootstrap():
    env = ROOT / ".env"
    if not env.exists():
        text = (ROOT / ".env.example").read_text()
        for placeholder in ["replace-with-random-value", "replace-alice", "replace-anton", "replace-olga", "replace-boris", "replace-admin", "replace-confirmation-secret"]:
            text = text.replace(placeholder, secrets.token_urlsafe(32))
        env.write_text(text)
        env.chmod(0o600)
    interpreter = ROOT / ".venv/bin/python"
    if not interpreter.exists():
        subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True)
    subprocess.run([str(interpreter), "-m", "pip", "install", "-r", str(ROOT / "requirements.lock")], check=True)
    print("Bootstrap completed; local tokens were generated and not printed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["bootstrap", "up", "down", "clean", "health", "seed", "models", "use", "test"])
    parser.add_argument("--config", default="baseline", choices=["baseline", "candidate"])
    args = parser.parse_args()
    load_env()
    if args.action == "bootstrap":
        return bootstrap()
    if args.action == "models":
        import shutil
        binary = shutil.which("ollama") or "/opt/homebrew/bin/ollama"
        for model in ["qwen3:8b", "bge-m3"]:
            subprocess.run([binary, "pull", model], check=True)
        return
    if args.action == "up":
        docker("up", "-d", "--build", "--wait", "--wait-timeout", "180")
        return
    if args.action == "down":
        return docker("down")
    if args.action == "clean":
        print("Deleting only nimbusdesk-hw3 Docker volumes (database and Jaeger). Versioned artifacts and Ollama models are preserved.")
        return docker("down", "--volumes", "--remove-orphans")
    if args.action == "use":
        env = ROOT / ".env"
        lines = [line for line in env.read_text().splitlines() if not line.startswith("AGENT_CONFIG=")]
        env.write_text("\n".join(lines) + "\nAGENT_CONFIG=" + args.config + "\n")
        os.environ["AGENT_CONFIG"] = args.config
        return docker("up", "-d", "--no-deps", "--force-recreate", "app")
    if args.action == "test":
        return docker("exec", "-T", "-e", "OFFLINE_TESTS=1", "app", "python", "-m", "pytest", "-q")
    import httpx
    with httpx.Client(timeout=180) as client:
        if args.action == "seed":
            for attempt in range(20):
                try:
                    result = client.post(base_url() + "/admin/seed", headers={"X-Admin-Token": os.environ["ADMIN_TOKEN"]})
                    break
                except httpx.TransportError:
                    if attempt == 19:
                        raise
                    time.sleep(0.5)
        else:
            result = client.get(base_url() + "/health")
        result.raise_for_status()
        print(json.dumps(result.json(), ensure_ascii=False, indent=2))
        if args.action == "health":
            data = result.json()
            if data["status"] != "ok" or not data["llm"]["models_ready"]:
                raise SystemExit(1)


if __name__ == "__main__":
    main()
