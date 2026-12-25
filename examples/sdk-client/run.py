"""Run one turn through VoidCode's public client API, locally or via RPC."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from voidcode.client import Client
from voidcode.sdk import ClientError, RunSpec


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--workspace", type=Path)
    target.add_argument("--server", help="Loopback server base URL")
    parser.add_argument("--state-dir", type=Path, help="Local state override")
    parser.add_argument("--session", help="Resume an existing session by ID or unique prefix")
    parser.add_argument("--max-steps", type=int, default=8)
    parser.add_argument("prompt")
    args = parser.parse_args()
    token = os.environ.get("VOIDCODE_SDK_TOKEN") if args.server else None
    if args.server and (args.state_dir is not None or not token):
        parser.error("--server requires VOIDCODE_SDK_TOKEN and does not accept --state-dir")

    try:
        spec = RunSpec(prompt=args.prompt, max_steps=args.max_steps)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        return asyncio.run(run(args, token, spec))
    except ClientError as exc:
        print(f"Client error ({exc.status_code}, {exc.code}): {exc}", file=sys.stderr)
        return 1


async def run(args: argparse.Namespace, token: str | None, spec: RunSpec) -> int:
    target = Client.remote(args.server, token=token) if args.server else Client.local(args.workspace, state_dir=args.state_dir)
    async with target as client:
        session = await client.session(args.session, include_archived=False) if args.session is not None else await client.create_session()
        result = await session.run(spec)
        print(json.dumps(result.as_payload(), ensure_ascii=False))

    # A parked or queued receipt is not completed work. Never auto-approve.
    return 0 if result.status == "completed" else 2 if result.status in ("waiting", "queued") else 1


if __name__ == "__main__":
    raise SystemExit(main())
