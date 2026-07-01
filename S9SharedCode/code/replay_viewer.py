"""Session 9 — HTML replay viewer / report generator.

A read-only, post-hoc tool. It walks a persisted session under
`state/sessions/<sid>/` and emits a single self-contained HTML report
that satisfies the Session-9 replay-viewer contract:

    1. Original user goal
    2. Planner DAG (rendered as an SVG node-link diagram)
    3. Browser path chosen   (extract / deterministic / a11y / vision / blocked)
    4. Browser actions taken
    5. Screenshots or page-state logs (per-turn PNGs + a11y legends)
    6. Extracted data
    7. Final comparison table
    8. Turn count and cost summary

It does NOT import or modify the orchestrator. It only reads what the
orchestrator already persisted (`query.txt`, `graph.json`, `nodes/*.json`,
`browser/**`) plus the gateway's `/v1/cost/by_agent` ledger. This keeps the
"orchestrator must not be modified" constraint intact — the viewer is a
plug-in consumer of the persisted trace, nothing more.

Usage:
    uv run python replay_viewer.py <session_id>      # one session
    uv run python replay_viewer.py                   # newest session
    uv run python replay_viewer.py --list            # list sessions

Output: state/sessions/<sid>/replay.html  (path printed on success)
"""
from __future__ import annotations

import base64
import html
import json
import re
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).parent
SESSIONS_ROOT = ROOT / "state" / "sessions"
GATEWAY_URL = "http://localhost:8109"

# Cascade layers in escalation order, used to render the path picker.
CASCADE = ["extract", "deterministic", "a11y", "vision", "blocked"]
CASCADE_BLURB = {
    "extract": "Pure HTTP + trafilatura. No browser, no LLM. Cheapest layer.",
    "deterministic": "Caller-supplied CSS selectors driven through Playwright.",
    "a11y": "Accessibility-tree legend → text LLM picks actions. No screenshot.",
    "vision": "Set-of-marks: annotated screenshot → vision LLM picks actions.",
    "blocked": "CAPTCHA / login-wall / Cloudflare detected — recover or report.",
}


# ── data loading ──────────────────────────────────────────────────────────────

def _latest_session() -> str | None:
    if not SESSIONS_ROOT.exists():
        return None
    dirs = [p for p in SESSIONS_ROOT.iterdir() if p.is_dir()]
    if not dirs:
        return None
    return max(dirs, key=lambda p: p.stat().st_mtime).name


def _load_graph(sdir: Path) -> dict:
    gp = sdir / "graph.json"
    if not gp.exists():
        return {"nodes": [], "edges": []}
    payload = json.loads(gp.read_text())
    # Normalise node_link_data into {id: attrs} + edge list.
    nodes = {}
    for n in payload.get("nodes", []):
        nid = n.get("id")
        nodes[nid] = n
    edges = []
    for e in payload.get("edges", payload.get("links", [])):
        edges.append((e.get("source"), e.get("target")))
    return {"nodes": nodes, "edges": edges, "order": list(nodes.keys())}


def _load_nodestates(sdir: Path) -> dict[str, dict]:
    out = {}
    ndir = sdir / "nodes"
    if not ndir.exists():
        return out
    for p in sorted(ndir.glob("n_*.json")):
        try:
            st = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        out[st.get("node_id")] = st
    return out


def _fetch_cost(session_id: str) -> dict | None:
    try:
        r = httpx.get(f"{GATEWAY_URL}/v1/cost/by_agent",
                      params={"session": session_id}, timeout=10.0)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def _browser_artifacts(sdir: Path) -> list[dict]:
    """Collect per-turn artifacts: [{turn, layer, raw, marked, legend}].

    Session 10: also walks `computer/` so desktop runs render the same way as
    browser runs (same `turn_NN_(raw|marked|legend)` file convention). The
    cua-driver trajectory folders (`turn-00001/`) use a different naming and are
    intentionally skipped here — they are the raw evidence, not the replay view.
    """
    turns: dict[tuple, dict] = {}
    for sub in ("browser", "computer"):
        bdir = sdir / sub
        if not bdir.exists():
            continue
        for png in sorted(bdir.rglob("turn_*")):
            m = re.match(r"turn_(\d+)_(raw|marked|legend)", png.name)
            if not m:
                continue
            turn = int(m.group(1))
            kind = m.group(2)
            layer = png.parent.name       # 'a11y'|'vision'|'deterministic'|'page'
            key = (layer, turn)
            rec = turns.setdefault(key, {"turn": turn, "layer": layer})
            if kind in ("raw", "marked"):
                rec[kind] = png
            else:
                rec["legend"] = png
    return [turns[k] for k in sorted(turns)]


# ── html helpers ────────────────────────────────────────────────────────────

def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def _img_data_uri(p: Path) -> str:
    b = p.read_bytes()
    return "data:image/png;base64," + base64.b64encode(b).decode()


def _md_to_html(text: str) -> str:
    """Minimal markdown renderer: GitHub-style pipe tables → <table>,
    headings, bold/inline-code, and paragraph/line breaks. Enough to render
    a Formatter's final answer faithfully without a markdown dependency."""
    if not text:
        return "<p class='muted'>(no final answer captured)</p>"
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    def inline(s: str) -> str:
        s = esc(s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
        return s

    while i < n:
        line = lines[i]
        # Pipe table: a header row followed by a |---|---| separator.
        if "|" in line and i + 1 < n and re.match(r"^\s*\|?[\s:|-]+\|?\s*$", lines[i + 1]) and "-" in lines[i + 1]:
            header = [c.strip() for c in line.strip().strip("|").split("|")]
            out.append("<table class='cmp'><thead><tr>")
            out += [f"<th>{inline(h)}</th>" for h in header]
            out.append("</tr></thead><tbody>")
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                out.append("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in cells) + "</tr>")
                i += 1
            out.append("</tbody></table>")
            continue
        m = re.match(r"^(#{1,4})\s+(.*)", line)
        if m:
            lvl = len(m.group(1))
            out.append(f"<h{lvl+2}>{inline(m.group(2))}</h{lvl+2}>")
            i += 1
            continue
        if not line.strip():
            out.append("")
            i += 1
            continue
        out.append(f"<p>{inline(line)}</p>")
        i += 1
    return "\n".join(out)


# ── DAG diagram (self-contained SVG) ──────────────────────────────────────────

STATUS_COLOR = {
    "complete": "#1f8a4c", "failed": "#c0392b", "skipped": "#8a8a8a",
    "running": "#d68910", "pending": "#5566aa",
}


def _generations(nodes: dict, edges: list) -> list[list[str]]:
    """Longest-path layering: a node's column = 1 + max(parent column)."""
    parents: dict[str, list[str]] = {nid: [] for nid in nodes}
    for u, v in edges:
        if u in parents and v in parents:
            parents[v].append(u)
    col: dict[str, int] = {}

    def depth(nid, seen=()):
        if nid in col:
            return col[nid]
        if nid in seen or not parents[nid]:
            col[nid] = 0
            return 0
        d = 1 + max(depth(p, seen + (nid,)) for p in parents[nid])
        col[nid] = d
        return d

    for nid in nodes:
        depth(nid)
    maxc = max(col.values(), default=0)
    layers: list[list[str]] = [[] for _ in range(maxc + 1)]
    for nid in nodes:  # preserve insertion order within a layer
        layers[col[nid]].append(nid)
    return layers


def _render_dag(graph: dict) -> str:
    nodes, edges = graph["nodes"], graph["edges"]
    if not nodes:
        return "<p class='muted'>(no graph persisted)</p>"
    layers = _generations(nodes, edges)
    BW, BH = 168, 54          # box w/h
    GAPX, GAPY = 78, 26       # gaps
    PADX, PADY = 24, 24
    pos: dict[str, tuple[int, int]] = {}
    for ci, layer in enumerate(layers):
        for ri, nid in enumerate(layer):
            x = PADX + ci * (BW + GAPX)
            y = PADY + ri * (BH + GAPY)
            pos[nid] = (x, y)
    width = PADX * 2 + len(layers) * BW + (len(layers) - 1) * GAPX
    height = PADY * 2 + max((len(l) for l in layers), default=1) * (BH + GAPY)

    svg = [f"<svg viewBox='0 0 {width} {height}' width='100%' "
           f"style='max-width:{width}px' xmlns='http://www.w3.org/2000/svg' "
           f"font-family=\"ui-sans-serif,system-ui\">"]
    svg.append("<defs><marker id='arr' markerWidth='9' markerHeight='9' "
               "refX='7' refY='3' orient='auto' markerUnits='strokeWidth'>"
               "<path d='M0,0 L7,3 L0,6 Z' fill='#9aa4b2'/></marker></defs>")
    # edges
    for u, v in edges:
        if u not in pos or v not in pos:
            continue
        x1, y1 = pos[u]; x2, y2 = pos[v]
        sx, sy = x1 + BW, y1 + BH / 2
        tx, ty = x2, y2 + BH / 2
        mx = (sx + tx) / 2
        svg.append(f"<path d='M{sx},{sy} C{mx},{sy} {mx},{ty} {tx},{ty}' "
                   f"fill='none' stroke='#9aa4b2' stroke-width='1.6' marker-end='url(#arr)'/>")
    # nodes
    for nid, n in nodes.items():
        if nid not in pos:
            continue
        x, y = pos[nid]
        skill = n.get("skill", "?")
        status = n.get("status", "pending")
        color = STATUS_COLOR.get(status, "#5566aa")
        path = ""
        res = n.get("result")
        if isinstance(res, dict) and res.get("agent_name") in ("browser", "computer"):
            path = (res.get("output") or {}).get("path", "")
        svg.append(
            f"<g><rect x='{x}' y='{y}' width='{BW}' height='{BH}' rx='9' "
            f"fill='#fff' stroke='{color}' stroke-width='2'/>"
            f"<text x='{x+12}' y='{y+22}' font-size='13' font-weight='700' fill='#1a1f29'>{esc(skill)}</text>"
            f"<text x='{x+12}' y='{y+40}' font-size='11' fill='#6b7280'>{esc(nid)} · {esc(status)}"
            f"{(' · ' + esc(path)) if path else ''}</text>"
            f"<circle cx='{x+BW-13}' cy='{y+15}' r='5' fill='{color}'/></g>")
    svg.append("</svg>")
    legend = ("<div class='legend'>" + " ".join(
        f"<span><i style='background:{c}'></i>{esc(s)}</span>"
        for s, c in STATUS_COLOR.items()) + "</div>")
    return "<div class='dag'>" + "".join(svg) + "</div>" + legend


# ── section builders ──────────────────────────────────────────────────────────

def _find_nodes(graph: dict, skill: str) -> list[tuple[str, dict]]:
    return [(nid, n) for nid, n in graph["nodes"].items() if n.get("skill") == skill]


def _result_output(n: dict) -> dict:
    res = n.get("result")
    if isinstance(res, dict):
        return res.get("output") or {}
    return {}


def build_report(session_id: str) -> Path:
    sdir = SESSIONS_ROOT / session_id
    if not sdir.exists():
        raise SystemExit(f"replay_viewer: no session at {sdir}")

    query = (sdir / "query.txt").read_text() if (sdir / "query.txt").exists() else ""
    graph = _load_graph(sdir)
    states = _load_nodestates(sdir)
    cost = _fetch_cost(session_id)
    artifacts = _browser_artifacts(sdir)

    planners = _find_nodes(graph, "planner")
    browsers = _find_nodes(graph, "browser")
    distillers = _find_nodes(graph, "distiller")
    formatters = _find_nodes(graph, "formatter")

    parts: list[str] = []

    # ── 1. Goal ───────────────────────────────────────────────────────────
    parts.append(section("1", "Original user goal", f"""
      <blockquote class='goal'>{esc(query.strip()) or '(empty)'}</blockquote>
      <p class='muted'>session <code>{esc(session_id)}</code> · {len(graph['nodes'])} nodes ·
      {len(graph['edges'])} edges</p>"""))

    # ── 2. Planner DAG ────────────────────────────────────────────────────
    rationale_html = ""
    for nid, n in planners:
        out = _result_output(n)
        rat = out.get("rationale")
        if rat:
            rationale_html += f"<p><strong>{esc(nid)} rationale:</strong> {esc(rat)}</p>"
        emitted = out.get("nodes")
        if isinstance(emitted, list) and emitted:
            rationale_html += "<details><summary>Planner-emitted node specs</summary><pre>" \
                + esc(json.dumps(emitted, indent=2)) + "</pre></details>"
    parts.append(section("2", "Planner DAG", _render_dag(graph) + rationale_html))

    # ── 3. Browser path chosen ────────────────────────────────────────────
    path_html = []
    if not browsers:
        path_html.append("<p class='muted'>No browser node in this run.</p>")
    for nid, n in browsers:
        out = _result_output(n)
        res = n.get("result") or {}
        chosen = out.get("path") or ("blocked" if res.get("error_code") == "gateway_blocked" else "")
        if res.get("error_code") == "gateway_blocked":
            chosen = "blocked"
        ladder = []
        for layer in CASCADE:
            cls = "step chosen" if layer == chosen else "step"
            # layers before the chosen one were tried-and-escalated; after = not reached
            mark = ""
            if chosen in CASCADE:
                ci, li = CASCADE.index(chosen), CASCADE.index(layer)
                if li < ci:
                    mark = "<span class='tag esc'>escalated</span>"
                elif li == ci:
                    mark = "<span class='tag hit'>USED</span>"
                else:
                    mark = "<span class='tag skip'>not reached</span>"
            ladder.append(
                f"<div class='{cls}'><div class='step-h'>{esc(layer)} {mark}</div>"
                f"<div class='step-b'>{esc(CASCADE_BLURB[layer])}</div></div>")
        meta = n.get("metadata") or {}
        path_html.append(
            f"<p><strong>{esc(nid)}</strong> · URL <code>{esc(meta.get('url',''))}</code></p>"
            f"<p class='muted'>goal: {esc(meta.get('goal',''))}</p>"
            f"<div class='ladder'>{''.join(ladder)}</div>"
            f"<p class='muted'>final URL after actions: <code>{esc(out.get('final_url',''))}</code></p>")
        if res.get("error"):
            path_html.append(f"<p class='err'>error: {esc(res.get('error'))}</p>")
    parts.append(section("3", "Browser path chosen", "".join(path_html)))

    # ── 4. Browser actions taken ──────────────────────────────────────────
    act_html = []
    total_actions = 0
    for nid, n in browsers:
        out = _result_output(n)
        acts = out.get("actions") or []
        if not acts:
            act_html.append(f"<p class='muted'>{esc(nid)}: no interactive actions "
                            f"(layer {esc(out.get('path'))} produced content directly).</p>")
            continue
        rows = []
        for a in acts:
            inner = a.get("actions") or []
            total_actions += sum(1 for x in inner if x.get("type") != "done")
            desc = "; ".join(_fmt_action(x) for x in inner)
            rows.append(f"<tr><td>{esc(a.get('turn'))}</td><td>{esc(desc)}</td>"
                        f"<td>{esc(a.get('outcome'))}</td></tr>")
        act_html.append(
            f"<p><strong>{esc(nid)}</strong> — {len(acts)} turns, "
            f"path <code>{esc(out.get('path'))}</code></p>"
            "<table class='actions'><thead><tr><th>turn</th><th>action(s)</th>"
            "<th>outcome</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")
    act_html.insert(0, f"<p class='kpi'>≥ <strong>{total_actions}</strong> visible "
                    f"browser actions (clicks / types / sorts), excluding <code>done</code>.</p>")
    parts.append(section("4", "Browser actions taken", "".join(act_html)))

    # ── 5. Screenshots / page-state logs ──────────────────────────────────
    shot_html = []
    if not artifacts:
        shot_html.append("<p class='muted'>No screenshots captured (Layer-1 extract "
                         "takes no screenshots; only a11y/vision layers do).</p>")
    for rec in artifacts:
        img = rec.get("marked") or rec.get("raw")
        legend_txt = ""
        if rec.get("legend") and rec["legend"].exists():
            legend_txt = rec["legend"].read_text()[:1500]
        shot_html.append("<figure class='shot'>")
        if img and img.exists():
            shot_html.append(f"<img src='{_img_data_uri(img)}' alt='turn {rec['turn']}'/>")
        shot_html.append(f"<figcaption>{esc(rec['layer'])} · turn {esc(rec['turn'])}</figcaption>")
        if legend_txt:
            shot_html.append("<details><summary>a11y legend (page-state log)</summary>"
                             f"<pre>{esc(legend_txt)}</pre></details>")
        shot_html.append("</figure>")
    parts.append(section("5", "Screenshots / page-state logs",
                         "<div class='shots'>" + "".join(shot_html) + "</div>"))

    # ── 6. Extracted data ─────────────────────────────────────────────────
    ext_html = []
    for nid, n in browsers:
        content = _result_output(n).get("content")
        if content:
            ext_html.append(f"<p><strong>{esc(nid)}</strong> raw page extract "
                            f"({len(content)} chars):</p><pre class='extract'>{esc(content[:4000])}</pre>")
    for nid, n in distillers:
        out = _result_output(n)
        if out:
            ext_html.append(f"<p><strong>{esc(nid)}</strong> distilled structured fields:</p>"
                            f"<pre class='extract'>{esc(json.dumps(out, indent=2)[:4000])}</pre>")
    if not ext_html:
        ext_html.append("<p class='muted'>No extracted data found.</p>")
    parts.append(section("6", "Extracted data", "".join(ext_html)))

    # ── 7. Final comparison table ─────────────────────────────────────────
    final_answer = ""
    for nid, n in formatters:
        out = _result_output(n)
        fa = out.get("final_answer")
        if isinstance(fa, str) and fa.strip():
            final_answer = fa
    parts.append(section("7", "Final comparison table", _md_to_html(final_answer)))

    # ── 8. Turn count & cost summary ──────────────────────────────────────
    parts.append(section("8", "Turn count & cost summary",
                         _cost_section(graph, states, cost, total_actions)))

    body = "\n".join(parts)
    htmldoc = _PAGE.replace("{{TITLE}}", esc("Replay · " + session_id)) \
                   .replace("{{BODY}}", body)
    out_path = sdir / "replay.html"
    out_path.write_text(htmldoc, encoding="utf-8")
    return out_path


def _fmt_action(x: dict) -> str:
    t = x.get("type", "?")
    if t == "click":
        return f"click(mark {x.get('mark')})"
    if t == "type":
        return f"type(mark {x.get('mark')}, {x.get('value','')!r})"
    if t == "key":
        return f"key({x.get('value','')})"
    if t == "scroll":
        return f"scroll({x.get('direction','down')})"
    if t == "done":
        return f"done(success={x.get('success')})"
    return t


def _cost_section(graph, states, cost, total_actions) -> str:
    n_nodes = len(graph["nodes"])
    # browser turns
    browser_turns = sum((_result_output(n).get("turns") or 0)
                        for _, n in _find_nodes(graph, "browser"))
    # node-level elapsed from persisted results
    elapsed = 0.0
    for n in graph["nodes"].values():
        res = n.get("result")
        if isinstance(res, dict):
            elapsed += float(res.get("elapsed_s") or 0)

    kpis = (
        "<div class='kpis'>"
        f"<div class='card'><div class='num'>{n_nodes}</div><div>graph nodes (LLM turns)</div></div>"
        f"<div class='card'><div class='num'>{browser_turns}</div><div>browser driver turns</div></div>"
        f"<div class='card'><div class='num'>{total_actions}</div><div>visible page actions</div></div>"
        f"<div class='card'><div class='num'>{elapsed:.0f}s</div><div>summed node latency</div></div>"
        "</div>")

    if not cost:
        return kpis + ("<p class='muted'>Gateway ledger unavailable "
                       "(start the gateway and re-run to populate cost).</p>")
    rows, tot_calls, tot_in, tot_out, tot_usd = [], 0, 0, 0, 0.0
    for agent, recs in cost.items():
        for r in recs:
            tot_calls += r.get("calls", 0); tot_in += r.get("in_tok", 0)
            tot_out += r.get("out_tok", 0); tot_usd += r.get("dollars", 0.0)
            rows.append(f"<tr><td>{esc(r.get('agent'))}</td><td>{esc(r.get('provider'))}</td>"
                        f"<td>{esc(r.get('calls'))}</td><td>{esc(r.get('in_tok'))}</td>"
                        f"<td>{esc(r.get('out_tok'))}</td><td>{esc(r.get('errors'))}</td>"
                        f"<td>${r.get('dollars',0.0):.4f}</td></tr>")
    table = ("<table class='cost'><thead><tr><th>agent</th><th>provider</th><th>calls</th>"
             "<th>in tok</th><th>out tok</th><th>errors</th><th>$</th></tr></thead><tbody>"
             + "".join(rows)
             + f"<tr class='tot'><td colspan='2'>TOTAL</td><td>{tot_calls}</td>"
             f"<td>{tot_in}</td><td>{tot_out}</td><td></td><td>${tot_usd:.4f}</td></tr>"
             "</tbody></table>")
    note = ("<p class='muted'>$0.0000 reflects free-tier provider keys "
            "(Gemini/Groq/Cerebras free quotas); token counts are real.</p>")
    return kpis + table + note


def section(num: str, title: str, inner: str) -> str:
    return (f"<section><h2><span class='n'>{esc(num)}</span>{esc(title)}</h2>"
            f"<div class='sec-body'>{inner}</div></section>")


# ── page shell ────────────────────────────────────────────────────────────────

_PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{{TITLE}}</title>
<style>
:root{--bg:#0f1117;--card:#1a1f29;--ink:#e7ebf0;--muted:#9aa4b2;--acc:#5b9dff;--line:#2a3140}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto}
header{padding:28px 22px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,#141925,#0f1117)}
header h1{margin:0;font-size:20px}header p{margin:6px 0 0;color:var(--muted);font-size:13px}
main{max-width:1000px;margin:0 auto;padding:18px 22px 80px}
section{margin:22px 0;background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden}
section h2{margin:0;padding:14px 18px;font-size:16px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:10px;background:#151b26}
section h2 .n{display:inline-grid;place-items:center;width:26px;height:26px;border-radius:8px;background:var(--acc);color:#08101f;font-size:13px;font-weight:800}
.sec-body{padding:16px 18px}
.muted{color:var(--muted)} .err{color:#ff8080}
code{background:#0c0f16;padding:1px 6px;border-radius:5px;font-size:12.5px;color:#cfe3ff}
pre{background:#0c0f16;border:1px solid var(--line);border-radius:10px;padding:12px;overflow:auto;font-size:12.5px;max-height:420px}
blockquote.goal{margin:0;padding:14px 16px;border-left:4px solid var(--acc);background:#0c0f16;border-radius:8px;font-size:16px}
.dag{overflow:auto;background:#0c0f16;border:1px solid var(--line);border-radius:10px;padding:8px}
.dag svg text{fill:#1a1f29}
.legend{display:flex;flex-wrap:wrap;gap:14px;margin-top:10px;color:var(--muted);font-size:12px}
.legend i{display:inline-block;width:11px;height:11px;border-radius:3px;margin-right:5px;vertical-align:-1px}
table{border-collapse:collapse;width:100%;margin:6px 0;font-size:13.5px}
th,td{border:1px solid var(--line);padding:7px 9px;text-align:left;vertical-align:top}
th{background:#151b26;color:#cfe3ff}
table.cmp td:first-child{font-weight:600}
tr.tot td{font-weight:700;background:#101521}
.ladder{display:flex;flex-wrap:wrap;gap:10px;margin:10px 0}
.step{flex:1 1 150px;min-width:150px;border:1px solid var(--line);border-radius:10px;padding:10px;background:#0c0f16;opacity:.6}
.step.chosen{opacity:1;border-color:var(--acc);box-shadow:0 0 0 1px var(--acc) inset}
.step-h{font-weight:700;text-transform:capitalize;margin-bottom:4px}
.step-b{font-size:12px;color:var(--muted)}
.tag{font-size:10px;padding:1px 6px;border-radius:20px;font-weight:700}
.tag.hit{background:var(--acc);color:#08101f}.tag.esc{background:#3a2f17;color:#f0c674}.tag.skip{background:#222;color:#777}
.kpi{background:#0c0f16;border:1px solid var(--line);border-radius:8px;padding:8px 12px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:14px}
.card{background:#0c0f16;border:1px solid var(--line);border-radius:12px;padding:14px;text-align:center}
.card .num{font-size:26px;font-weight:800;color:var(--acc)}.card div:last-child{color:var(--muted);font-size:12px}
.shots{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px}
.shot{margin:0;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:#0c0f16}
.shot img{width:100%;display:block;border-bottom:1px solid var(--line)}
.shot figcaption{padding:8px 10px;font-size:12.5px;color:#cfe3ff;font-weight:600}
.shot details{padding:0 10px 10px}.shot summary{cursor:pointer;color:var(--muted);font-size:12px}
details summary{cursor:pointer}
pre.extract{max-height:300px}
</style></head><body>
<header><h1>Browser Comparison Agent — Replay</h1>
<p>Self-contained trace generated by <code>replay_viewer.py</code> from the persisted session. The orchestrator was not modified.</p></header>
<main>{{BODY}}</main></body></html>"""


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--list":
        for p in sorted(SESSIONS_ROOT.glob("*")) if SESSIONS_ROOT.exists() else []:
            if p.is_dir():
                print(p.name)
        return 0
    sid = args[0] if args else _latest_session()
    if not sid:
        print("replay_viewer: no sessions found under state/sessions/", file=sys.stderr)
        return 2
    out = build_report(sid)
    print(f"replay_viewer: wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
