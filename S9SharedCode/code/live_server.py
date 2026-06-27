"""Session 9 — interactive live console.

A tiny stdlib HTTP app that lets you type a comparison query, runs the
UNMODIFIED orchestrator as a subprocess, and watches the run unfold in real
time: the Planner DAG grows, browser actions stream in, screenshots appear,
the comparison table fills, and the cost ledger ticks up.

It touches nothing in the orchestrator. It (1) launches `flow.py` via the
`_live_runner.py` wrapper with a known session id, and (2) polls the persisted
`state/sessions/<sid>/` directory + the gateway ledger, rendering with the
same functions `replay_viewer.py` uses. Pure consumer of the trace.

    uv run python live_server.py            # serves http://localhost:8110

Requires the V9 gateway on :8109 (cd ../../llm_gatewayV9 && uv run python main.py).
"""
from __future__ import annotations

import html
import json
import subprocess
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import replay_viewer as rv

ROOT = Path(__file__).parent
PORT = 8110
LOG_DIR = ROOT / "state" / "live_logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# sid -> {"proc": Popen, "query": str, "log": Path, "started": float}
RUNS: dict[str, dict] = {}
EXAMPLES = [
    "Compare the top 3 Hugging Face text-generation models sorted by most likes. For each give the model name, number of likes, and number of downloads, then state which is most popular. Present the result as a markdown table.",
    "Compare the top 3 most-downloaded text-to-image models on Hugging Face. Give model name and download count as a markdown table.",
    "Compare the 3 trending Python repositories on GitHub this week by stars. Give repo name, stars, and one-line description as a markdown table.",
]


# ── run control ───────────────────────────────────────────────────────────────

def start_run(query: str) -> str:
    sid = f"s8-{uuid.uuid4().hex[:8]}"
    log = LOG_DIR / f"{sid}.log"
    fh = open(log, "w")
    # Use the same interpreter running this server (the synced venv), so the
    # subprocess sees flow.py's full dependency set without needing uv on PATH.
    proc = subprocess.Popen(
        [sys.executable, "_live_runner.py", sid, query],
        cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT,
    )
    RUNS[sid] = {"proc": proc, "query": query, "log": log,
                 "started": time.time(), "fh": fh}
    return sid


def run_status(sid: str) -> str:
    r = RUNS.get(sid)
    if not r:
        # A completed session we no longer track but that exists on disk.
        return "done" if (rv.SESSIONS_ROOT / sid).exists() else "unknown"
    code = r["proc"].poll()
    return "running" if code is None else "done"


def log_tail(sid: str, n: int = 4000) -> str:
    r = RUNS.get(sid)
    p = r["log"] if r else (LOG_DIR / f"{sid}.log")
    if not p.exists():
        return ""
    txt = p.read_text(errors="replace")
    return txt[-n:]


# ── live fragment rendering (reuses replay_viewer functions) ──────────────────

def _shots_fragment(sdir: Path, sid: str) -> str:
    arts = rv._browser_artifacts(sdir)
    if not arts:
        return "<p class='muted'>No screenshots yet (extract takes none; a11y/vision do).</p>"
    cells = []
    for rec in arts:
        kind = "marked" if rec.get("marked") else "raw"
        cells.append(
            f"<figure class='shot'><img loading='lazy' "
            f"src='/shot?sid={sid}&layer={rec['layer']}&turn={rec['turn']}&kind={kind}'/>"
            f"<figcaption>{rv.esc(rec['layer'])} · turn {rv.esc(rec['turn'])}</figcaption></figure>")
    return "<div class='shots'>" + "".join(cells) + "</div>"


def build_fragments(sid: str) -> dict:
    sdir = rv.SESSIONS_ROOT / sid
    graph = rv._load_graph(sdir)
    states = rv._load_nodestates(sdir)
    cost = rv._fetch_cost(sid)
    browsers = rv._find_nodes(graph, "browser")
    distillers = rv._find_nodes(graph, "distiller")
    formatters = rv._find_nodes(graph, "formatter")

    # path + actions
    path_html, act_html, total_actions = [], [], 0
    for nid, n in browsers:
        out = rv._result_output(n)
        res = n.get("result") or {}
        chosen = out.get("path") or ("blocked" if res.get("error_code") == "gateway_blocked" else "—")
        meta = n.get("metadata") or {}
        path_html.append(
            f"<p><b>{rv.esc(nid)}</b> path <span class='pill'>{rv.esc(chosen)}</span> · "
            f"final <code>{rv.esc(out.get('final_url', '') or meta.get('url', ''))}</code></p>")
        acts = out.get("actions") or []
        rows = []
        for a in acts:
            inner = a.get("actions") or []
            total_actions += sum(1 for x in inner if x.get("type") != "done")
            rows.append(f"<tr><td>{rv.esc(a.get('turn'))}</td>"
                        f"<td>{rv.esc('; '.join(rv._fmt_action(x) for x in inner))}</td>"
                        f"<td>{rv.esc(a.get('outcome'))}</td></tr>")
        if rows:
            act_html.append("<table><thead><tr><th>turn</th><th>action(s)</th><th>outcome</th>"
                            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>")
    if not path_html:
        path_html = ["<p class='muted'>Waiting for the browser node…</p>"]
    if not act_html:
        act_html = ["<p class='muted'>No actions yet.</p>"]

    # extracted / distilled
    ext = []
    for nid, n in browsers:
        c = rv._result_output(n).get("content")
        if c:
            ext.append(f"<details open><summary>{rv.esc(nid)} raw extract ({len(c)} chars)</summary>"
                       f"<pre>{rv.esc(c[:2500])}</pre></details>")
    for nid, n in distillers:
        o = rv._result_output(n)
        if o:
            ext.append(f"<details open><summary>{rv.esc(nid)} distilled fields</summary>"
                       f"<pre>{rv.esc(json.dumps(o, indent=1)[:2500])}</pre></details>")
    if not ext:
        ext = ["<p class='muted'>No extracted data yet.</p>"]

    final = ""
    for nid, n in formatters:
        fa = rv._result_output(n).get("final_answer")
        if isinstance(fa, str) and fa.strip():
            final = fa

    return {
        "dag": rv._render_dag(graph),
        "path": "".join(path_html),
        "actions": "".join(act_html),
        "shots": _shots_fragment(sdir, sid),
        "extracted": "".join(ext),
        "final": rv._md_to_html(final),
        "cost": rv._cost_section(graph, states, cost, total_actions),
        "n_nodes": len(graph["nodes"]),
        "n_actions": total_actions,
    }


# ── HTTP handler ──────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):            # quiet
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/api/state":
            sid = (q.get("sid") or [""])[0]
            if not sid:
                return self._send(400, json.dumps({"error": "sid required"}))
            try:
                frags = build_fragments(sid)
            except Exception as e:               # noqa: BLE001
                frags = {"error": f"{type(e).__name__}: {e}"}
            return self._send(200, json.dumps({
                "sid": sid, "status": run_status(sid),
                "log": log_tail(sid), **frags,
            }))
        if u.path == "/live":
            return self._serve_live(q)
        if u.path == "/shot":
            return self._serve_shot(q)
        if u.path == "/replay":
            sid = (q.get("sid") or [""])[0]
            try:
                out = rv.build_report(sid)
                return self._send(200, out.read_text(encoding="utf-8"),
                                  "text/html; charset=utf-8")
            except Exception as e:               # noqa: BLE001
                return self._send(404, f"<p>replay error: {html.escape(str(e))}</p>",
                                  "text/html")
        return self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/run":
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            query = (body.get("query") or "").strip()
            if not query:
                return self._send(400, json.dumps({"error": "query required"}))
            sid = start_run(query)
            return self._send(200, json.dumps({"sid": sid}))
        return self._send(404, json.dumps({"error": "not found"}))

    def _serve_live(self, q):
        sid = (q.get("sid") or [""])[0]
        live = rv.SESSIONS_ROOT / sid / "browser" / "_live.png"
        if not live.exists():
            return self._send(404, b"no live frame", "text/plain")
        body = live.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_shot(self, q):
        sid = (q.get("sid") or [""])[0]
        layer = (q.get("layer") or [""])[0]
        turn = (q.get("turn") or [""])[0]
        kind = (q.get("kind") or ["raw"])[0]
        bdir = rv.SESSIONS_ROOT / sid / "browser"
        try:
            turn_i = int(turn)
        except ValueError:
            return self._send(400, b"bad turn", "text/plain")
        match = None
        if bdir.exists():
            for p in bdir.rglob(f"turn_{turn_i:02d}_{kind}.png"):
                if p.parent.name == layer:
                    match = p
                    break
        if not match or not match.exists():
            return self._send(404, b"no shot", "text/plain")
        self._send(200, match.read_bytes(), "image/png")


PAGE = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Browser Comparison Agent — Live Console</title>
<style>
:root{--bg:#0f1117;--card:#1a1f29;--ink:#e7ebf0;--muted:#9aa4b2;--acc:#5b9dff;--line:#2a3140;--ok:#1f8a4c}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14.5px/1.5 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto}
header{padding:18px 22px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,#141925,#0f1117)}
header h1{margin:0;font-size:18px}header p{margin:4px 0 0;color:var(--muted);font-size:12.5px}
main{max-width:1180px;margin:0 auto;padding:16px 20px 80px}
.bar{display:flex;gap:10px;align-items:flex-start;margin-bottom:8px}
textarea{flex:1;background:#0c0f16;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px 12px;font:14px ui-sans-serif,system-ui;resize:vertical;min-height:56px}
button{background:var(--acc);color:#08101f;border:0;border-radius:10px;padding:0 20px;font-weight:800;font-size:14px;cursor:pointer;min-height:56px}
button:disabled{opacity:.5;cursor:default}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
.chip{background:#141a26;border:1px solid var(--line);color:var(--muted);border-radius:20px;padding:5px 12px;font-size:12px;cursor:pointer}
.chip:hover{border-color:var(--acc);color:var(--ink)}
.status{display:flex;gap:14px;align-items:center;margin:6px 0 14px;font-size:13px;color:var(--muted)}
.badge{padding:3px 12px;border-radius:20px;font-weight:800;font-size:12px}
.badge.running{background:#3a2f17;color:#f0c674}.badge.done{background:#13311f;color:#5fd08a}.badge.idle{background:#222;color:#888}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:880px){.grid{grid-template-columns:1fr}}
section{background:var(--card);border:1px solid var(--line);border-radius:13px;overflow:hidden}
section.wide{grid-column:1/-1}
h2{margin:0;padding:11px 15px;font-size:14px;border-bottom:1px solid var(--line);background:#151b26;display:flex;gap:9px;align-items:center}
h2 .n{display:inline-grid;place-items:center;width:22px;height:22px;border-radius:7px;background:var(--acc);color:#08101f;font-size:12px;font-weight:800}
.b{padding:13px 15px}
.muted{color:var(--muted)}code{background:#0c0f16;padding:1px 5px;border-radius:5px;font-size:12px;color:#cfe3ff}
.pill{background:var(--acc);color:#08101f;border-radius:20px;padding:1px 9px;font-weight:800;font-size:11px}
pre{background:#0c0f16;border:1px solid var(--line);border-radius:9px;padding:10px;overflow:auto;font-size:12px;max-height:280px;margin:6px 0}
table{border-collapse:collapse;width:100%;font-size:12.5px;margin:4px 0}
th,td{border:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}th{background:#151b26;color:#cfe3ff}
table.cmp td:first-child{font-weight:600}tr.tot td{font-weight:700;background:#101521}
.dag{overflow:auto;background:#0c0f16;border:1px solid var(--line);border-radius:9px;padding:6px}.dag svg text{fill:#1a1f29}
.legend{display:flex;flex-wrap:wrap;gap:12px;margin-top:8px;color:var(--muted);font-size:11px}.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:4px}
.shots{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.shot{margin:0;border:1px solid var(--line);border-radius:9px;overflow:hidden;background:#0c0f16}.shot img{width:100%;display:block;border-bottom:1px solid var(--line)}.shot figcaption{padding:6px 8px;font-size:11.5px;color:#cfe3ff;font-weight:600}
section.live h2{background:#2a1620}#liveimg{width:100%;max-width:760px;display:none;border:1px solid var(--line);border-radius:9px;margin:0 auto}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px;margin-bottom:10px}.card{background:#0c0f16;border:1px solid var(--line);border-radius:11px;padding:11px;text-align:center}.card .num{font-size:22px;font-weight:800;color:var(--acc)}.card div:last-child{color:var(--muted);font-size:11px}
.console{background:#06080d;border:1px solid var(--line);border-radius:11px;padding:11px;font:12px ui-monospace,Menlo,monospace;white-space:pre-wrap;max-height:240px;overflow:auto;color:#bcd}
details summary{cursor:pointer;color:var(--muted)}
a.replay{color:var(--acc);font-weight:700}
</style></head><body>
<header><h1>🛰️ Browser Comparison Agent — Live Console</h1>
<p>Type a comparison task → the unmodified orchestrator runs as a subprocess → watch the DAG, browser actions, screenshots, table & cost update in real time.</p></header>
<main>
<div class="bar">
  <textarea id="q" placeholder="Describe a comparison task…"></textarea>
  <button id="run">Run ▶</button>
</div>
<div class="chips" id="chips"></div>
<div class="status">
  <span>session <code id="sid">—</code></span>
  <span class="badge idle" id="badge">idle</span>
  <span id="kpi"></span>
  <a class="replay" id="replayLink" style="display:none" target="_blank">open full replay.html ↗</a>
</div>
<div class="grid">
  <section class="wide live"><h2>🔴 Live page view <span class="muted" id="liveurl" style="font-weight:400;font-size:11px"></span></h2><div class=b><img id=liveimg alt="live browser view appears here while the agent drives the page"/><p class=muted id=livehint>The live browser stream appears here while the agent is filtering / sorting.</p></div></section>
  <section class="wide"><h2><span class=n>2</span>Planner DAG</h2><div class=b id=dag><p class=muted>Run a task to see the graph grow.</p></div></section>
  <section><h2><span class=n>3</span>Browser path chosen</h2><div class=b id=path></div></section>
  <section><h2><span class=n>4</span>Browser actions taken</h2><div class=b id=actions></div></section>
  <section class="wide"><h2><span class=n>5</span>Screenshots / page-state</h2><div class=b id=shots></div></section>
  <section><h2><span class=n>6</span>Extracted data</h2><div class=b id=extracted></div></section>
  <section><h2><span class=n>7</span>Final comparison table</h2><div class=b id=final></div></section>
  <section class="wide"><h2><span class=n>8</span>Turn count & cost summary</h2><div class=b id=cost></div></section>
  <section class="wide"><h2>›_ Orchestrator log</h2><div class=b><div class=console id=log>(idle)</div></div></section>
</div>
</main>
<script>
const $=id=>document.getElementById(id);
let sid=null, timer=null, liveTimer=null, doneTicks=0;

function refreshLive(){
  if(!sid) return;
  const img=$('liveimg'); const probe=new Image();
  probe.onload=()=>{img.src=probe.src; img.style.display='block'; $('livehint').style.display='none';};
  probe.src='/live?sid='+sid+'&t='+Date.now();
}
const examples=__EXAMPLES__;
const chips=$('chips');
examples.forEach(t=>{const c=document.createElement('span');c.className='chip';c.textContent=t.slice(0,70)+(t.length>70?'…':'');c.title=t;c.onclick=()=>{$('q').value=t};chips.appendChild(c)});
$('q').value=examples[0];

async function poll(){
  if(!sid) return;
  let r; try{ r=await (await fetch('/api/state?sid='+sid)).json(); }catch(e){ return; }
  $('badge').className='badge '+(r.status==='running'?'running':r.status==='done'?'done':'idle');
  $('badge').textContent=r.status;
  if(r.error){ $('dag').innerHTML='<p class=muted>'+r.error+'</p>'; }
  else{
    $('dag').innerHTML=r.dag; $('path').innerHTML=r.path; $('actions').innerHTML=r.actions;
    $('shots').innerHTML=r.shots; $('extracted').innerHTML=r.extracted;
    $('final').innerHTML=r.final; $('cost').innerHTML=r.cost;
    $('kpi').textContent='· '+r.n_nodes+' nodes · '+r.n_actions+' page actions';
  }
  $('log').textContent=r.log||'(no output yet)'; $('log').scrollTop=$('log').scrollHeight;
  if(r.status==='done'){
    doneTicks++;
    $('replayLink').style.display=''; $('replayLink').href='/replay?sid='+sid;
    if(doneTicks>=2){
      clearInterval(timer); timer=null;
      if(liveTimer){clearInterval(liveTimer); liveTimer=null;}
      $('run').disabled=false; $('run').textContent='Run ▶';
    }
  }
}
$('run').onclick=async()=>{
  const query=$('q').value.trim(); if(!query) return;
  $('run').disabled=true; $('run').textContent='Running…'; doneTicks=0;
  const r=await (await fetch('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query})})).json();
  sid=r.sid; $('sid').textContent=sid; $('replayLink').style.display='none';
  $('liveimg').style.display='none'; $('livehint').style.display='';
  if(timer) clearInterval(timer); timer=setInterval(poll,1500); poll();
  if(liveTimer) clearInterval(liveTimer); liveTimer=setInterval(refreshLive,600); refreshLive();
};
</script></body></html>"""
PAGE = PAGE.replace("__EXAMPLES__", json.dumps(EXAMPLES))


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"live console → http://localhost:{PORT}  (gateway must be on :8109)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
