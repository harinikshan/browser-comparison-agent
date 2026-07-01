"""Session 10 demo runner — runs the three Computer-Use tasks and prints each
recorded trajectory directory (the submission evidence).

    ./.venv/bin/python computer_demo.py                # all three
    ./.venv/bin/python computer_demo.py calculator     # one task by name

Each run drops a trajectory under state/sessions/<sid>/computer/<task>_<ts>/
(cua-driver turn folders + optional mp4) plus per-turn replay artifacts. Point
the replay viewer at the session to see the cascade:

    ./.venv/bin/python replay_viewer.py <sid>
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

from computer.skill import ComputerSkill
from computer import tasks

ROOT = Path(__file__).parent


def _persist_session(sid: str, query: str, nodes: list[dict]) -> None:
    """Write a minimal graph.json (networkx node_link_data shape) + query.txt so
    the S9 replay_viewer renders this run — the demo drives ComputerSkill
    directly rather than through flow.py, so we persist the trace ourselves."""
    sdir = ROOT / "state" / "sessions" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "query.txt").write_text(query, encoding="utf-8")
    gnodes, edges = [], []
    for i, n in enumerate(nodes, start=1):
        nid = f"n:{i}"
        gnodes.append({"id": nid, "skill": "computer",
                       "inputs": [], "metadata": n["metadata"],
                       "status": "complete" if n["success"] else "failed",
                       "result": n["result"]})
        if i > 1:
            edges.append({"source": f"n:{i-1}", "target": nid})
    payload = {"directed": True, "multigraph": False, "graph": {},
               "nodes": gnodes, "edges": edges}
    (sdir / "graph.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


async def _run_one(name: str, sid: str) -> dict:
    node = tasks.ALL[name]
    skill = ComputerSkill(
        artifacts_root=str(ROOT / "state" / "sessions" / sid / "computer"),
        session=sid,
    )
    print(f"\n=== TASK: {name} — {node.metadata['goal']}")
    res = await skill.run(node)
    out = res.output
    print(f"  success={res.success} verified={out.get('verified')} "
          f"path={out.get('path')} layers_tried={out.get('layers_tried')} "
          f"vision_calls={out.get('vision_calls')}")
    print(f"  result={out.get('result')!r}")
    if res.error:
        print(f"  error[{res.error_code}]: {res.error}")
    print(f"  trajectory: {out.get('trajectory_dir')}")
    return {"task": name, "success": res.success, "output": out,
            "error": res.error, "error_code": res.error_code,
            "metadata": node.metadata, "result": res.model_dump()}


async def main() -> None:
    which = sys.argv[1:] or ["calculator", "discord", "figma"]
    sid = f"s10-{int(time.time())}"
    print(f"session: {sid}")
    results = []
    for name in which:
        if name not in tasks.ALL:
            print(f"unknown task {name!r}; choices: {list(tasks.ALL)}")
            continue
        results.append(await _run_one(name, sid))

    _persist_session(sid, "Session 10 Computer-Use demo: " + ", ".join(which),
                     results)

    print("\n=== SUMMARY ===")
    for r in results:
        o = r["output"]
        print(f"  {r['task']:12s} success={r['success']} "
              f"path={o.get('path')} vision_calls={o.get('vision_calls')} "
              f"verified={o.get('verified')}")
    print(f"\nreplay:  ./.venv/bin/python replay_viewer.py {sid}")


if __name__ == "__main__":
    asyncio.run(main())
