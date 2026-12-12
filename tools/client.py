import argparse
import json
from uuid import uuid4

import httpx

from runtime import base_url, headers, load_env


def main():
    load_env()
    parser = argparse.ArgumentParser(description="NimbusDesk CLI")
    parser.add_argument("--user", default="alice", choices=["alice", "anton", "olga", "boris"])
    parser.add_argument("--session")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new")
    chat = commands.add_parser("chat")
    chat.add_argument("text")
    remember = commands.add_parser("remember")
    remember.add_argument("key")
    remember.add_argument("value")
    forget = commands.add_parser("forget")
    forget.add_argument("key")
    commands.add_parser("memories")
    commands.add_parser("proposals")
    confirmation = commands.add_parser("confirm")
    confirmation.add_argument("proposal_id")
    confirmation.add_argument("payload_hash")
    confirmation.add_argument("--idempotency-key", default=None)
    args = parser.parse_args()
    with httpx.Client(base_url=base_url(), headers=headers(args.user), timeout=200) as client:
        if args.command == "new":
            response = client.post("/sessions")
        elif args.command == "remember":
            response = client.put("/memories/" + args.key, json={"memory_key": args.key, "value": args.value})
        elif args.command == "forget":
            response = client.delete("/memories/" + args.key)
        elif args.command == "memories":
            response = client.get("/memories")
        elif args.command == "confirm":
            response = client.post("/proposals/" + args.proposal_id + "/confirm", json={"payload_hash": args.payload_hash, "idempotency_key": args.idempotency_key or str(uuid4())})
        elif args.command == "proposals":
            if not args.session:
                parser.error("--session is required")
            response = client.get(f"/sessions/{args.session}/proposals")
        else:
            session = args.session
            if not session:
                result = client.post("/sessions")
                result.raise_for_status()
                session = result.json()["session_id"]
                print("Session:", session)
            with client.stream("POST", f"/sessions/{session}/messages", json={"text": args.text, "idempotency_key": str(uuid4())}) as stream:
                stream.raise_for_status()
                for line in stream.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    if event["event"] == "delta":
                        print(event["text"], end="", flush=True)
                    elif event["event"] in {"proposal", "error", "done"}:
                        print("\n" + json.dumps(event, ensure_ascii=False, indent=2))
            print()
            return
        response.raise_for_status()
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
