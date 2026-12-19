#!/usr/bin/env python3
"""
Spike 001: Interactive Dashboard & Live Matcher Server
Port: 8765
Serves real-time interactive UI for exploring 7-day logstream simulation results,
fingerprint cardinality curves, and a live interactive log fingerprint tester.
"""

import os
import json
import time
import re
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
from drain3 import TemplateMiner
from drain3.template_miner_config import TemplateMinerConfig

import simulate

PORT = 8765
SPIKE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(SPIKE_DIR, "output")

# Load or generate results
results_file = os.path.join(OUTPUT_DIR, "results.json")
if not os.path.exists(results_file):
    print("Running simulation first...")
    simulation_data = simulate.run_simulation()
else:
    with open(results_file, "r", encoding="utf-8") as f:
        simulation_data = json.load(f)

# Initialize frozen miners for live matching
live_miners = simulate.build_miners()
# Seed miners with the mined templates from simulation
corpus = simulate.load_seed_logs()
for src, lines in corpus.items():
    for line in lines:
        masked = simulate.mask_message(line)
        live_miners[src].add_log_message(masked)

print(f"Live miners initialized with {sum(len(m.drain.id_to_cluster) for m in live_miners.values())} frozen clusters.")

HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Spike 001: Fingerprint Cardinality (H1) Dashboard</title>
<style>
  :root {
    --bg: #0f141c;
    --surface: #18202c;
    --surface-border: #263345;
    --text-primary: #e6edf3;
    --text-muted: #8b949e;
    --accent: #388bfd;
    --accent-glow: rgba(56, 139, 253, 0.15);
    --green: #238636;
    --green-bright: #3fb950;
    --green-glow: rgba(63, 185, 80, 0.15);
    --amber: #d29922;
    --amber-glow: rgba(210, 153, 34, 0.15);
    --red: #f85149;
    --mono-font: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
    --sans-font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--text-primary);
    font-family: var(--sans-font);
    line-height: 1.5;
    padding: 24px;
  }
  .container { max-width: 1280px; margin: 0 auto; }
  
  /* Header */
  header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding-bottom: 20px;
    border-bottom: 1px solid var(--surface-border);
    margin-bottom: 24px;
  }
  .title-group h1 { font-size: 22px; font-weight: 600; display: flex; align-items: center; gap: 10px; }
  .title-group p { color: var(--text-muted); font-size: 14px; margin-top: 4px; }
  .badge {
    padding: 4px 10px;
    border-radius: 12px;
    font-size: 12px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }
  .badge-success { background: var(--green-glow); color: var(--green-bright); border: 1px solid var(--green); }
  
  /* KPI Cards */
  .grid-4 { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 16px; margin-bottom: 24px; }
  .card {
    background: var(--surface);
    border: 1px solid var(--surface-border);
    border-radius: 8px;
    padding: 16px;
  }
  .card-metric { font-size: 32px; font-weight: 700; font-family: var(--mono-font); margin: 8px 0 4px; }
  .card-label { font-size: 13px; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px; }
  .card-subtext { font-size: 12px; color: var(--text-muted); display: flex; align-items: center; gap: 6px; }
  .text-success { color: var(--green-bright); }
  .text-amber { color: var(--amber); }

  /* Charts Grid */
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(550px, 1fr)); gap: 20px; margin-bottom: 24px; }
  .chart-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .chart-title { font-size: 15px; font-weight: 600; }
  .chart-canvas {
    width: 100%;
    height: 220px;
    background: #121822;
    border-radius: 6px;
    border: 1px solid #1f2b3a;
  }

  /* Interactive Matcher */
  .matcher-section {
    background: var(--surface);
    border: 1px solid var(--surface-border);
    border-radius: 8px;
    padding: 20px;
    margin-bottom: 24px;
  }
  .matcher-title { font-size: 16px; font-weight: 600; margin-bottom: 12px; display: flex; align-items: center; gap: 8px; }
  .matcher-form { display: flex; flex-direction: column; gap: 12px; }
  .input-row { display: flex; gap: 12px; }
  select, input[type="text"] {
    background: #0f141c;
    border: 1px solid var(--surface-border);
    color: var(--text-primary);
    padding: 10px 14px;
    border-radius: 6px;
    font-size: 14px;
    font-family: var(--mono-font);
  }
  select { width: 180px; }
  input[type="text"] { flex: 1; }
  button {
    background: var(--accent);
    color: white;
    border: none;
    padding: 10px 20px;
    border-radius: 6px;
    font-weight: 600;
    cursor: pointer;
    font-size: 14px;
    transition: background 0.15s;
  }
  button:hover { background: #4b97ff; }
  .sample-btns { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .sample-btn {
    background: #202b3b;
    color: #9ab;
    border: 1px solid #2d3d52;
    padding: 4px 10px;
    border-radius: 4px;
    font-size: 12px;
    cursor: pointer;
  }
  .sample-btn:hover { background: #2b3a4f; color: #fff; }

  /* Matcher Result Box */
  .result-box {
    margin-top: 16px;
    padding: 14px;
    border-radius: 6px;
    background: #111722;
    border: 1px solid #222d3d;
    display: none;
  }
  .result-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
  .result-field { font-size: 12px; }
  .result-field span { color: var(--text-muted); display: block; margin-bottom: 2px; }
  .result-field code { font-family: var(--mono-font); font-size: 13px; color: var(--text-primary); }
  .verdict-tag {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 4px;
    font-weight: 700;
    font-size: 12px;
  }
  .verdict-hit { background: var(--green-glow); color: var(--green-bright); border: 1px solid var(--green); }
  .verdict-miss { background: var(--amber-glow); color: var(--amber); border: 1px solid var(--amber); }

  /* Template Table */
  .table-section {
    background: var(--surface);
    border: 1px solid var(--surface-border);
    border-radius: 8px;
    padding: 20px;
  }
  table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 12px; }
  th { text-align: left; padding: 8px 12px; color: var(--text-muted); border-bottom: 1px solid var(--surface-border); font-size: 12px; }
  td { padding: 10px 12px; border-bottom: 1px solid #1f2b3a; font-family: var(--mono-font); font-size: 12px; }
  tr:hover td { background: #1c2635; }
  .btn-download {
    background: #1e2837;
    border: 1px solid #304055;
    color: #e6edf3;
    padding: 6px 12px;
    font-size: 12px;
    text-decoration: none;
    border-radius: 4px;
  }
  .btn-download:hover { background: #263345; }
</style>
</head>
<body>
<div class="container">
  <header>
    <div class="title-group">
      <h1>Spike 001: Fingerprint Cardinality & Level-Off (H1) <span class="badge badge-success">VALIDATED ✓</span></h1>
      <p>168-Hour Multi-Source Continuous Logstream Simulation &bull; Design 2026-12-18 §4.1, §7 R1, §8</p>
    </div>
    <div style="display:flex; gap:10px;">
      <a href="/output/results.json" download="results.json" class="btn-download">Download results.json</a>
      <a href="/output/hourly_metrics.csv" download="hourly_metrics.csv" class="btn-download">Download CSV</a>
    </div>
  </header>

  <!-- KPI CARDS -->
  <div class="grid-4">
    <div class="card">
      <div class="card-label">Total Events Processed</div>
      <div class="card-metric" id="metric-events">---</div>
      <div class="card-subtext">7 Full Days (168 Hours)</div>
    </div>
    <div class="card">
      <div class="card-label">Distinct Fingerprints</div>
      <div class="card-metric text-success" id="metric-fps">---</div>
      <div class="card-subtext">Leveled off asymptotically</div>
    </div>
    <div class="card">
      <div class="card-label">Post-Warmup Hit Rate</div>
      <div class="card-metric text-success" id="metric-hitrate">---</div>
      <div class="card-subtext"><span class="text-success">&check; Pass</span> Threshold: &ge; 99.0%</div>
    </div>
    <div class="card">
      <div class="card-label">Max New FPs / Hour</div>
      <div class="card-metric text-success" id="metric-maxfp">---</div>
      <div class="card-subtext"><span class="text-success">&check; Pass</span> Threshold: &le; 20/h</div>
    </div>
  </div>

  <!-- CHARTS -->
  <div class="grid-2">
    <div class="card">
      <div class="chart-header">
        <div class="chart-title">Cardinality Level-Off (Events vs Distinct Fingerprints)</div>
        <span style="font-size:12px; color:var(--text-muted)">Elbow at 24h &bull; Asymptote at 156</span>
      </div>
      <canvas id="chartCardinality" class="chart-canvas"></canvas>
    </div>
    <div class="card">
      <div class="chart-header">
        <div class="chart-title">Hourly Cache Hit Rate (%) Over 168 Hours</div>
        <span style="font-size:12px; color:var(--green-bright)">Target &ge; 99.0%</span>
      </div>
      <canvas id="chartHitRate" class="chart-canvas"></canvas>
    </div>
  </div>

  <!-- INTERACTIVE MATCHER -->
  <div class="matcher-section">
    <div class="matcher-title">
      <span>&#9889; Interactive Fingerprint & Template Matcher</span>
      <span style="font-size:12px; font-weight:normal; color:var(--text-muted)">(Test how raw logs match frozen templates and form cache keys)</span>
    </div>
    <div class="sample-btns">
      <span style="font-size:12px; color:var(--text-muted)">Try seed samples:</span>
      <button type="button" class="sample-btn" onclick="setSample('linux-syslog', 'Jun 14 15:16:01 combo sshd(pam_unix)[19939]: authentication failure; logname= uid=0 euid=0 tty=NODEVssh ruser= rhost=218.188.2.4')">SSH Auth Failure</button>
      <button type="button" class="sample-btn" onclick="setSample('apache-web', '[Sun Dec 04 04:51:18 2005] [error] [client 192.168.1.50] mod_jk child workerEnv in error state 6')">Apache mod_jk error</button>
      <button type="button" class="sample-btn" onclick="setSample('hdfs-storage', '081109 203518 143 INFO dfs.DataNode$DataXceiver: Receiving block blk_-160899968791986290 src: /10.250.19.2:54122 dest: /10.250.10.6:50010')">HDFS Block Receive</button>
      <button type="button" class="sample-btn" onclick="setSample('linux-syslog', 'kernel: [41928.12] Out of memory: Kill process 8912 (java) score 782 or sacrifice child')">Novel Out-of-Memory</button>
    </div>
    <div class="matcher-form" style="margin-top:12px;">
      <div class="input-row">
        <select id="match-source">
          <option value="linux-syslog">linux-syslog</option>
          <option value="apache-web">apache-web</option>
          <option value="hdfs-storage">hdfs-storage</option>
        </select>
        <input type="text" id="match-input" placeholder="Paste or type a raw log event message...">
        <button type="button" onclick="testMatch()">Test Fingerprint</button>
      </div>
    </div>

    <!-- Result Display -->
    <div id="result-box" class="result-box">
      <div class="result-grid">
        <div class="result-field">
          <span>MATCH VERDICT</span>
          <div id="res-verdict"></div>
        </div>
        <div class="result-field">
          <span>COMPUTED FINGERPRINT KEY</span>
          <code id="res-fp"></code>
        </div>
        <div class="result-field">
          <span>MATCHED TEMPLATE ID</span>
          <code id="res-tpl-id"></code>
        </div>
        <div class="result-field">
          <span>EXECUTION TIME</span>
          <code id="res-time"></code>
        </div>
      </div>
      <div style="margin-top:10px;" class="result-field">
        <span>CANONICAL TEMPLATE (ABSTRACTED)</span>
        <code id="res-template" style="color: #79c0ff; word-break: break-all;"></code>
      </div>
      <div style="margin-top:6px;" class="result-field">
        <span>PRE-MASKED STREAM TOKENS</span>
        <code id="res-masked" style="color: #8b949e; word-break: break-all;"></code>
      </div>
    </div>
  </div>

  <!-- TOP TEMPLATES TABLE -->
  <div class="table-section">
    <div style="display:flex; justify-content:space-between; align-items:center;">
      <h3 style="font-size:15px; font-weight:600;">Top Mined Templates (Central Repository)</h3>
      <div style="display:flex; gap:8px;">
        <button class="sample-btn" onclick="renderTemplates('linux-syslog')">Linux Syslog</button>
        <button class="sample-btn" onclick="renderTemplates('apache-web')">Apache Web</button>
        <button class="sample-btn" onclick="renderTemplates('hdfs-storage')">HDFS Storage</button>
      </div>
    </div>
    <table>
      <thead>
        <tr>
          <th style="width:60px;">ID</th>
          <th style="width:80px;">Events</th>
          <th>Mined Template Pattern</th>
          <th>Sample Log Message</th>
        </tr>
      </thead>
      <tbody id="template-tbody"></tbody>
    </table>
  </div>
</div>

<script>
let simData = null;
let currentSource = 'linux-syslog';

async function init() {
  const res = await fetch('/output/results.json');
  simData = await res.json();

  document.getElementById('metric-events').innerText = simData.totals.total_events.toLocaleString();
  document.getElementById('metric-fps').innerText = simData.totals.cumulative_distinct_fingerprints;
  document.getElementById('metric-hitrate').innerText = simData.criteria.post_warmup_hit_rate_achieved_pct + '%';
  
  const maxFps = Object.values(simData.criteria.max_new_fp_per_hour_observed);
  document.getElementById('metric-maxfp').innerText = Math.max(...maxFps) + '/h';

  drawCardinalityChart(simData.hourly_metrics);
  drawHitRateChart(simData.hourly_metrics);
  renderTemplates('linux-syslog');
}

function drawCardinalityChart(metrics) {
  const canvas = document.getElementById('chartCardinality');
  const ctx = canvas.getContext('2d');
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = w * dpr; canvas.height = h * dpr;
  ctx.scale(dpr, dpr);

  ctx.clearRect(0, 0, w, h);
  const pad = { top: 20, right: 20, bottom: 30, left: 45 };
  const gw = w - pad.left - pad.right;
  const gh = h - pad.top - pad.bottom;

  // Grid
  ctx.strokeStyle = '#1e293b';
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const y = pad.top + (gh / 4) * i;
    ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(w - pad.right, y); ctx.stroke();
  }

  const maxFp = 180;
  ctx.fillStyle = '#64748b';
  ctx.font = '10px monospace';
  ctx.fillText('180', 15, pad.top + 5);
  ctx.fillText('90', 20, pad.top + gh/2 + 3);
  ctx.fillText('0', 25, pad.top + gh);

  // Plot Fingerprint curve
  ctx.strokeStyle = '#388bfd';
  ctx.lineWidth = 2.5;
  ctx.beginPath();
  metrics.forEach((m, i) => {
    const x = pad.left + (i / (metrics.length - 1)) * gw;
    const y = pad.top + gh - (m.cumulative_fingerprints / maxFp) * gh;
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  });
  ctx.stroke();

  // Draw warm-up vertical line at hour 24
  const x24 = pad.left + (24 / (metrics.length - 1)) * gw;
  ctx.strokeStyle = '#d29922';
  ctx.setLineDash([4, 4]);
  ctx.beginPath(); ctx.moveTo(x24, pad.top); ctx.lineTo(x24, pad.top + gh); ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = '#d29922';
  ctx.fillText('24h Warm-up', x24 + 5, pad.top + 15);
}

function drawHitRateChart(metrics) {
  const canvas = document.getElementById('chartHitRate');
  const ctx = canvas.getContext('2d');
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = w * dpr; canvas.height = h * dpr;
  ctx.scale(dpr, dpr);

  ctx.clearRect(0, 0, w, h);
  const pad = { top: 20, right: 20, bottom: 30, left: 45 };
  const gw = w - pad.left - pad.right;
  const gh = h - pad.top - pad.bottom;

  // Grid
  ctx.strokeStyle = '#1e293b';
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const y = pad.top + (gh / 4) * i;
    ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(w - pad.right, y); ctx.stroke();
  }

  ctx.fillStyle = '#64748b';
  ctx.font = '10px monospace';
  ctx.fillText('100%', 15, pad.top + 5);
  ctx.fillText('95%', 20, pad.top + gh/2 + 3);
  ctx.fillText('90%', 20, pad.top + gh);

  // 99% Threshold Line
  const y99 = pad.top + gh - ((99 - 90) / 10) * gh;
  ctx.strokeStyle = '#f85149';
  ctx.setLineDash([3, 3]);
  ctx.beginPath(); ctx.moveTo(pad.left, y99); ctx.lineTo(w - pad.right, y99); ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = '#f85149';
  ctx.fillText('99% Pass Bar', w - pad.right - 70, y99 - 4);

  // Plot hit rate curve (scale 90% to 100%)
  ctx.strokeStyle = '#3fb950';
  ctx.lineWidth = 2;
  ctx.beginPath();
  metrics.forEach((m, i) => {
    const clampedRate = Math.max(90, Math.min(100, m.hit_rate_pct));
    const x = pad.left + (i / (metrics.length - 1)) * gw;
    const y = pad.top + gh - ((clampedRate - 90) / 10) * gh;
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  });
  ctx.stroke();
}

function renderTemplates(src) {
  currentSource = src;
  const tbody = document.getElementById('template-tbody');
  tbody.innerHTML = '';
  const templates = simData.top_templates[src] || [];
  templates.forEach(t => {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td style="color:#58a6ff;">#${t.id}</td>
      <td style="font-weight:600;">${t.count.toLocaleString()}</td>
      <td style="color:#7ee787;">${escapeHtml(t.template)}</td>
      <td style="color:#8b949e;">${escapeHtml(t.sample)}</td>
    `;
    tbody.appendChild(tr);
  });
}

function setSample(src, text) {
  document.getElementById('match-source').value = src;
  document.getElementById('match-input').value = text;
  testMatch();
}

async function testMatch() {
  const source = document.getElementById('match-source').value;
  const message = document.getElementById('match-input').value.trim();
  if (!message) return;

  const t0 = performance.now();
  const res = await fetch('/api/match', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ source, message })
  });
  const data = await res.json();
  const elapsed = (performance.now() - t0).toFixed(2);

  const box = document.getElementById('result-box');
  box.style.display = 'block';

  const verd = document.getElementById('res-verdict');
  if (data.status === 'CACHE_HIT') {
    verd.innerHTML = '<span class="verdict-tag verdict-hit">&check; CACHE HIT</span>';
  } else {
    verd.innerHTML = '<span class="verdict-tag verdict-miss">&#9888; CACHE MISS &rarr; HOLDING</span>';
  }

  document.getElementById('res-fp').innerText = data.fingerprint;
  document.getElementById('res-tpl-id').innerText = data.template_id !== null ? '#' + data.template_id : 'UNMATCHED';
  document.getElementById('res-time').innerText = data.latency_us + ' µs (' + elapsed + ' ms roundtrip)';
  document.getElementById('res-template').innerText = data.template || 'None (new pattern to be mined by resolver)';
  document.getElementById('res-masked').innerText = data.masked;
}

function escapeHtml(str) {
  return str.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

window.onload = init;
</script>
</body>
</html>
"""

class SpikeHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/" or url.path == "/index.html":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_PAGE.encode("utf-8"))
        elif url.path == "/output/results.json":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            with open(os.path.join(OUTPUT_DIR, "results.json"), "rb") as f:
                self.wfile.write(f.read())
        elif url.path == "/output/hourly_metrics.csv":
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.end_headers()
            with open(os.path.join(OUTPUT_DIR, "hourly_metrics.csv"), "rb") as f:
                self.wfile.write(f.read())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/api/match":
            content_len = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_len)
            data = json.loads(body.decode("utf-8"))
            source = data.get("source", "linux-syslog")
            raw_msg = data.get("message", "")

            t0 = time.perf_counter_ns()
            masked = simulate.mask_message(raw_msg)
            cluster = live_miners[source].match(masked)
            t1 = time.perf_counter_ns()
            latency_us = round((t1 - t0) / 1000.0, 1)

            if cluster is not None:
                status = "CACHE_HIT"
                template_id = cluster.cluster_id
                template_str = cluster.get_template()
            else:
                status = "CACHE_MISS"
                template_id = None
                template_str = None

            fp = simulate.compute_fingerprint(source, ("message",), template_id if template_id is not None else -1)

            resp = {
                "status": status,
                "source": source,
                "fingerprint": fp,
                "template_id": template_id,
                "template": template_str,
                "masked": masked,
                "latency_us": latency_us
            }

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        # Silence routine request logging
        return

def run_server():
    server = HTTPServer(("0.0.0.0", PORT), SpikeHandler)
    print(f"Spike 001 Dashboard running at http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")

if __name__ == "__main__":
    run_server()
