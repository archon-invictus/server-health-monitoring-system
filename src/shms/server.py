"""Status page and JSON API on the standard library.

Two routes that matter: ``/api/status`` for machines and ``/`` for humans. The page
polls the API, so there is one source of truth and no server-side templating.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from shms.health import evaluate, health_score, worst_state
from shms.store import Store

__all__ = ["create_server", "HealthServer", "INDEX_HTML"]

INDEX_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Server Health</title>
<style>
 :root{--bg:#0b0f14;--panel:#121a23;--line:#223040;--text:#d7e2ee;--muted:#7f93a8;
       --ok:#4ade80;--warn:#ffd166;--crit:#ff4d6d;--accent:#4fc3f7}
 *{box-sizing:border-box}
 body{margin:0;background:var(--bg);color:var(--text);
      font:14px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
 header{display:flex;align-items:center;gap:14px;padding:16px 24px;
        border-bottom:1px solid var(--line);background:var(--panel)}
 h1{font-size:16px;margin:0}
 .spacer{flex:1}
 main{padding:20px 24px;display:grid;gap:18px}
 .kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px}
 .card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px}
 .label{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.8px}
 .value{font-size:30px;font-weight:650;margin-top:6px;font-variant-numeric:tabular-nums}
 table{width:100%;border-collapse:collapse}
 th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.7px;
    color:var(--muted);padding:8px 10px;border-bottom:1px solid var(--line)}
 td{padding:9px 10px;border-bottom:1px solid #1a2531;font-variant-numeric:tabular-nums}
 .pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11px;font-weight:650}
 .bar{height:8px;border-radius:4px;background:#1a2531;overflow:hidden;min-width:120px}
 .bar>i{display:block;height:100%}
 footer{color:var(--muted);font-size:11px;padding:0 24px 24px}
</style></head><body>
<header><span id="dot">●</span><h1>Server Health</h1>
<span class="label" id="host">connecting…</span><span class="spacer"></span>
<span class="label" id="updated"></span></header>
<main>
 <section class="kpis" id="kpis"></section>
 <section class="card"><h2 class="label">Metrics</h2>
  <table><thead><tr><th>Metric</th><th>Value</th><th>State</th><th>Usage</th><th>Threshold</th></tr></thead>
  <tbody id="rows"></tbody></table></section>
</main>
<footer>Hysteresis keeps alerts from flapping: a metric must fall clearly below a
threshold before the alert clears.</footer>
<script>
const COLOR={OK:"var(--ok)",WARNING:"var(--warn)",CRITICAL:"var(--crit)",UNKNOWN:"var(--muted)"};
const el=(t,a,...k)=>{const n=document.createElement(t);Object.assign(n,a||{});
  for(const c of k)n.append(c);return n};
function pill(s){const p=el("span",{className:"pill",textContent:s});
  p.style.background=COLOR[s]+"22";p.style.color=COLOR[s];
  p.style.border="1px solid "+COLOR[s]+"55";return p}
function bar(v,warn,crit){
  const pct=Math.max(2,Math.min(100,v));
  const fill=el("i");fill.style.width=pct+"%";
  fill.style.background=v>=crit?"var(--crit)":v>=warn?"var(--warn)":"var(--accent)";
  return el("div",{className:"bar"},fill)}
async function refresh(){
  try{
    const r=await fetch("/api/status");const d=await r.json();
    document.getElementById("host").textContent=d.host;
    document.getElementById("updated").textContent="updated "+new Date().toLocaleTimeString();
    document.getElementById("dot").style.color=COLOR[d.worst]||"var(--muted)";
    const k=document.getElementById("kpis");k.replaceChildren();
    k.append(el("div",{className:"card"},
      el("div",{className:"label",textContent:"Health"}),
      el("div",{className:"value",textContent:d.health.score+" / 100"}),
      el("div",{className:"label",textContent:d.health.grade})));
    const rows=document.getElementById("rows");rows.replaceChildren();
    for(const m of d.metrics){
      const pct=m.crit?Math.min(100,(m.value/m.crit)*100):0;
      rows.append(el("tr",{},
        el("td",{textContent:m.name}),
        el("td",{textContent:m.value.toFixed(2)+m.unit}),
        el("td",{},pill(m.state)),
        el("td",{},bar(pct, m.warn&&m.crit?(m.warn/m.crit)*100:50,100)),
        el("td",{textContent:(m.warn??"-")+" / "+(m.crit??"-")})));
    }
  }catch(e){document.getElementById("host").textContent="disconnected"}
}
refresh();setInterval(refresh,5000);
</script></body></html>
"""


class HealthServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], store: Store, host_label: str,
                 *, quiet: bool = True) -> None:
        super().__init__(address, _Handler)
        self.store = store
        self.host_label = host_label
        self.quiet = quiet


def create_server(store: Store, host_label: str, host: str = "127.0.0.1",
                  port: int = 8080, *, quiet: bool = True) -> HealthServer:
    return HealthServer((host, port), store, host_label, quiet=quiet)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: HealthServer

    def log_message(self, *args):  # noqa: ANN002
        if not getattr(self.server, "quiet", True):
            super().log_message(*args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)

        if parsed.path in ("/", "/index.html"):
            self._send(200, INDEX_HTML.encode(), "text/html; charset=utf-8")
            return

        if parsed.path == "/api/status":
            self._status()
            return

        if parsed.path == "/api/history":
            limit = int(parse_qs(parsed.query).get("limit", ["50"])[0] or 50)
            samples = self.server.store.recent_samples(limit=limit, host=self.server.host_label)
            payload = [s.to_dict() for s in samples]
            self._send(200, json.dumps(payload).encode(), "application/json")
            return

        self._send(404, json.dumps({"error": "not found"}).encode(), "application/json")

    def _status(self) -> None:
        store = self.server.store
        sample = store.latest_sample(host=self.server.host_label)
        if sample is None:
            self._send(200, json.dumps({"host": self.server.host_label, "health": {
                "score": 0, "grade": "unknown", "components": {}}, "metrics": [],
                "worst": "UNKNOWN"}).encode(), "application/json")
            return

        previous = store.get_states(self.server.host_label)
        states = evaluate(sample.metrics, previous)
        score = health_score(sample.metrics)
        payload = {
            "host": sample.host,
            "ts": sample.ts,
            "health": {"score": score.total, "grade": score.grade,
                       "components": score.components},
            "metrics": [s.to_dict() for s in states],
            "worst": worst_state(states).label,
        }
        self._send(200, json.dumps(payload).encode(), "application/json")
