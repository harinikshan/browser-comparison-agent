"""Subprocess entry point for the live console.

Runs the UNMODIFIED orchestrator with a caller-supplied session id so the
live server knows which `state/sessions/<sid>/` directory to poll. All
progress prints flow to stdout, which the server tees into a per-run log.

    uv run python _live_runner.py <session_id> <query...>
"""
import asyncio
import sys

from flow import Executor


def main() -> None:
    if len(sys.argv) < 3:
        print("usage: _live_runner.py <session_id> <query...>", file=sys.stderr)
        raise SystemExit(2)
    sid = sys.argv[1]
    query = " ".join(sys.argv[2:])
    asyncio.run(Executor().run(query, session_id=sid))


if __name__ == "__main__":
    main()
