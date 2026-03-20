"""
replay/serve.py

Tiny self-contained HTTP server that serves a web UI for browsing
recorded session files and their generated playbooks.

Usage:
    replay serve [--port 7842] [--dir ./sessions]

No external dependencies — uses only stdlib http.server.
The UI is a single-page app that loads session .txt/.yml files
from the sessions directory and renders them with syntax highlighting.
"""
from __future__ import annotations
import http.server
import json
import os
import socket
import threading
import urllib.parse
import webbrowser
from pathlib import Path
from datetime import datetime


_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>replay — session browser</title>
  <style>
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    :root {
      --bg:       #0d1117;
      --surface:  #161b22;
      --border:   #30363d;
      --text:     #c9d1d9;
      --muted:    #8b949e;
      --accent:   #58a6ff;
      --green:    #3fb950;
      --yellow:   #d29922;
      --red:      #f85149;
      --purple:   #bc8cff;
    }
    body { background: var(--bg); color: var(--text); font-family: 'Segoe UI', system-ui, sans-serif; display: flex; height: 100vh; overflow: hidden; }
    #sidebar {
      width: 280px; min-width: 200px; background: var(--surface);
      border-right: 1px solid var(--border);
      display: flex; flex-direction: column;
      overflow: hidden;
    }
    #sidebar-header {
      padding: 1rem; border-bottom: 1px solid var(--border);
      font-weight: 700; font-size: 1rem; color: var(--accent);
    }
    #sidebar-header span { font-size: 0.75rem; color: var(--muted); font-weight: 400; display: block; }
    #session-list { overflow-y: auto; flex: 1; }
    .session-item {
      padding: 0.75rem 1rem; cursor: pointer; border-bottom: 1px solid var(--border);
      transition: background 0.1s;
    }
    .session-item:hover { background: #1c2129; }
    .session-item.active { background: #1d2d3e; border-left: 3px solid var(--accent); }
    .session-item .s-host { font-weight: 600; font-size: 0.88rem; }
    .session-item .s-meta { font-size: 0.75rem; color: var(--muted); margin-top: 0.2rem; }
    #main { flex: 1; display: flex; flex-direction: column; overflow: hidden; }
    #toolbar {
      padding: 0.6rem 1rem; border-bottom: 1px solid var(--border);
      display: flex; gap: 0.5rem; align-items: center; background: var(--surface);
    }
    .btn {
      padding: 0.35rem 0.85rem; background: #21262d;
      border: 1px solid var(--border); color: var(--text);
      border-radius: 6px; cursor: pointer; font-size: 0.83rem;
      transition: background 0.15s;
    }
    .btn:hover { background: #30363d; }
    .btn.active { background: #1d3a5e; border-color: var(--accent); color: var(--accent); }
    #format-label { margin-left: auto; font-size: 0.8rem; color: var(--muted); }
    select.btn { cursor: pointer; }
    #content-area {
      flex: 1; display: flex; overflow: hidden;
    }
    #commands-pane, #output-pane {
      flex: 1; overflow-y: auto; padding: 1rem;
    }
    #commands-pane { border-right: 1px solid var(--border); }
    #pane-title { font-size: 0.75rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 0.75rem; font-weight: 600; }
    .cmd-row {
      display: flex; align-items: flex-start; gap: 0.5rem;
      padding: 0.4rem 0.6rem; border-radius: 5px;
      font-family: 'Consolas', 'Monaco', monospace; font-size: 0.83rem;
      margin-bottom: 0.25rem; cursor: pointer; transition: background 0.1s;
    }
    .cmd-row:hover { background: #161b22; }
    .cmd-row.skipped { opacity: 0.35; }
    .cmd-row.mapped   { color: var(--green); }
    .cmd-row.manual   { color: var(--yellow); }
    .cmd-icon { width: 16px; text-align: center; flex-shrink: 0; margin-top: 0.05rem; }
    .cmd-text { word-break: break-all; }
    pre {
      font-family: 'Consolas', 'Monaco', monospace;
      font-size: 0.82rem; line-height: 1.55;
      white-space: pre-wrap; word-break: break-all;
      color: var(--text);
    }
    pre .k  { color: var(--accent); }    /* yaml keys */
    pre .s  { color: var(--green); }     /* strings */
    pre .c  { color: var(--muted); font-style: italic; } /* comments */
    pre .h  { color: var(--purple); font-weight: bold; } /* headers */
    #empty-state { padding: 3rem; text-align: center; color: var(--muted); }
    #empty-state h2 { font-size: 1.1rem; margin-bottom: 0.5rem; }
    .badge { display: inline-block; padding: 0.15rem 0.4rem; border-radius: 4px; font-size: 0.7rem; font-weight: 700; text-transform: uppercase; margin-left: 0.4rem; }
    .badge-mapped   { background: #0a2d16; color: var(--green); }
    .badge-manual   { background: #2d2a0a; color: var(--yellow); }
    .badge-skipped  { background: #21262d; color: var(--muted); }
    #stats-bar { padding: 0.4rem 1rem; font-size: 0.78rem; color: var(--muted); border-bottom: 1px solid var(--border); display: flex; gap: 1.5rem; }
    #stats-bar span { font-weight: 600; }
    #stats-bar .s-green { color: var(--green); }
    #stats-bar .s-yellow { color: var(--yellow); }
    #stats-bar .s-muted { color: var(--muted); }
    .copy-btn { float: right; font-size: 0.72rem; padding: 0.15rem 0.4rem; margin-top: -0.1rem; }
    .loading { color: var(--muted); padding: 1rem; font-style: italic; }
  </style>
</head>
<body>
  <div id="sidebar">
    <div id="sidebar-header">
      🎬 replay
      <span>session browser</span>
    </div>
    <div id="session-list" class="loading">Loading sessions…</div>
  </div>

  <div id="main">
    <div id="toolbar">
      <button class="btn" id="btn-refresh" onclick="loadSessions()">↻ Refresh</button>
      <button class="btn active" id="btn-ansible" onclick="setFormat('ansible')">Ansible</button>
      <button class="btn" id="btn-shell"   onclick="setFormat('shell')">Shell</button>
      <button class="btn" id="btn-tf"      onclick="setFormat('terraform')">Terraform</button>
      <span id="format-label">Output format</span>
      <button class="btn" id="btn-copy" onclick="copyOutput()" style="margin-left:auto">📋 Copy</button>
    </div>
    <div id="stats-bar">
      <span>Select a session from the left</span>
    </div>
    <div id="content-area">
      <div id="commands-pane">
        <div id="empty-state">
          <h2>No session selected</h2>
          <p>Choose a session from the sidebar to view commands and generate a playbook.</p>
        </div>
      </div>
      <div id="output-pane">
        <pre id="output-pre" class="loading">Output will appear here…</pre>
      </div>
    </div>
  </div>

  <script>
    let sessions = [];
    let activeIdx = -1;
    let activeFormat = 'ansible';

    async function loadSessions() {
      const r = await fetch('/api/sessions');
      sessions = await r.json();
      const list = document.getElementById('session-list');
      if (!sessions.length) {
        list.innerHTML = '<div style="padding:1rem;color:var(--muted);font-size:0.85rem">No session files found.<br>Run: <code>replay --file cmds.txt</code></div>';
        return;
      }
      list.innerHTML = sessions.map((s, i) => `
        <div class="session-item${i===activeIdx?' active':''}" onclick="selectSession(${i})">
          <div class="s-host">${s.host}</div>
          <div class="s-meta">${s.user || '?'}  ·  ${s.count} commands  ·  ${s.filename}</div>
        </div>
      `).join('');
    }

    async function selectSession(idx) {
      activeIdx = idx;
      loadSessions();  // refresh active highlight
      const s = sessions[idx];

      // Load commands
      const r = await fetch(`/api/commands?file=${encodeURIComponent(s.path)}`);
      const data = await r.json();

      const bar = document.getElementById('stats-bar');
      bar.innerHTML = `
        <span class="s-green">✅ <span>${data.mapped}</span> mapped</span>
        <span class="s-yellow">⚠ <span>${data.manual}</span> manual review</span>
        <span class="s-muted">⏭ <span>${data.skipped}</span> skipped</span>
        <span style="margin-left:auto;color:var(--muted)">from ${s.filename}</span>
      `;

      const pane = document.getElementById('commands-pane');
      pane.innerHTML = '<div id="pane-title">Commands</div>';
      data.commands.forEach(cmd => {
        const div = document.createElement('div');
        div.className = `cmd-row ${cmd.status}`;
        div.innerHTML = `
          <span class="cmd-icon">${{mapped:'✅', manual:'⚠️', skipped:'⏭'}[cmd.status]||'·'}</span>
          <span class="cmd-text">${escHtml(cmd.raw)}</span>
        `;
        pane.appendChild(div);
      });

      generateOutput(s.path);
    }

    async function generateOutput(path) {
      const pre = document.getElementById('output-pre');
      pre.textContent = 'Generating…';
      const r = await fetch(`/api/generate?file=${encodeURIComponent(path)}&format=${activeFormat}`);
      const data = await r.json();
      pre.innerHTML = highlight(data.output);
    }

    function setFormat(fmt) {
      activeFormat = fmt;
      ['ansible','shell','tf'].forEach(f => {
        document.getElementById(`btn-${f}`).classList.remove('active');
      });
      document.getElementById(`btn-${fmt}`).classList.add('active');
      if (activeIdx >= 0) generateOutput(sessions[activeIdx].path);
    }

    function copyOutput() {
      const text = document.getElementById('output-pre').innerText;
      navigator.clipboard.writeText(text).then(() => {
        const btn = document.getElementById('btn-copy');
        btn.textContent = '✅ Copied!';
        setTimeout(() => btn.textContent = '📋 Copy', 1500);
      });
    }

    function highlight(code) {
      return code
        .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
        .replace(/^(#.*)$/gm, '<span class="c">$1</span>')
        .replace(/^(---)/gm, '<span class="h">$1</span>')
        .replace(/^(\s+- name:.*)/gm, '<span class="k">$1</span>')
        .replace(/(ansible\.\w+\.\w+|community\.\w+\.\w+|ansible\.posix\.\w+)/g, '<span class="s">$1</span>');
    }

    function escHtml(t) {
      return t.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
    }

    loadSessions();
  </script>
</body>
</html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    sessions_dir: Path = Path(".")

    def log_message(self, *args):
        pass  # suppress default request logging

    def do_GET(self):
        parsed  = urllib.parse.urlparse(self.path)
        path    = parsed.path
        params  = dict(urllib.parse.parse_qsl(parsed.query))

        if path == "/":
            self._respond(200, "text/html", _HTML.encode())
        elif path == "/api/sessions":
            self._respond_json(self._list_sessions())
        elif path == "/api/commands":
            f = params.get("file", "")
            self._respond_json(self._get_commands(f))
        elif path == "/api/generate":
            f   = params.get("file", "")
            fmt = params.get("format", "ansible")
            self._respond_json(self._generate(f, fmt))
        else:
            self._respond(404, "text/plain", b"Not found")

    def _respond(self, code: int, content_type: str, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _respond_json(self, data):
        body = json.dumps(data, default=str).encode()
        self._respond(200, "application/json", body)

    def _list_sessions(self) -> list[dict]:
        result = []
        for ext in ("*.txt", "*.log", "*.cmds"):
            for p in sorted(self.sessions_dir.glob(ext)):
                try:
                    lines = [l.strip() for l in p.read_text(errors="replace").splitlines()
                             if l.strip() and not l.startswith("#")]
                    result.append({
                        "filename": p.name,
                        "path":     str(p),
                        "host":     p.stem,
                        "user":     "",
                        "count":    len(lines),
                        "modified": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                    })
                except Exception:
                    pass
        return result

    def _get_commands(self, file_path: str) -> dict:
        import sys, os
        sys.path.insert(0, str(Path(__file__).parent.parent))
        try:
            from replay.mappers import map_command
            from replay.generator import _should_skip, _is_interesting
        except ImportError:
            return {"commands": [], "mapped": 0, "manual": 0, "skipped": 0}

        try:
            lines = Path(file_path).read_text(errors="replace").splitlines()
        except Exception:
            return {"commands": [], "mapped": 0, "manual": 0, "skipped": 0}

        commands = []
        mapped = manual = skipped = 0

        for line in lines:
            raw = line.strip()
            if not raw or raw.startswith("#"):
                continue
            if _should_skip(raw):
                commands.append({"raw": raw, "status": "skipped"})
                skipped += 1
            elif map_command(raw):
                commands.append({"raw": raw, "status": "mapped"})
                mapped += 1
            elif _is_interesting(raw):
                commands.append({"raw": raw, "status": "manual"})
                manual += 1
            else:
                commands.append({"raw": raw, "status": "skipped"})
                skipped += 1

        return {"commands": commands, "mapped": mapped,
                "manual": manual, "skipped": skipped}

    def _generate(self, file_path: str, fmt: str) -> dict:
        try:
            from replay.session import Session, CapturedCommand
            lines = [l.strip() for l in Path(file_path).read_text(errors="replace").splitlines()
                     if l.strip() and not l.startswith("#")]
            session = Session(
                host=Path(file_path).stem,
                user=os.environ.get("USER", ""),
                commands=[CapturedCommand(raw=l) for l in lines],
            )

            if fmt == "ansible":
                from replay.generator import generate
                output = generate(session)
            elif fmt == "shell":
                from replay.formatters.shell import generate_shell
                output = generate_shell(session)
            elif fmt == "terraform":
                from replay.formatters.terraform import generate_terraform
                output = generate_terraform(session)
            else:
                output = "Unknown format"

            return {"output": output, "format": fmt}
        except Exception as e:
            return {"output": f"Error: {e}", "format": fmt}


def serve(port: int = 7842, sessions_dir: Path = Path("."),
          open_browser: bool = True) -> None:
    """Start the replay web UI server."""
    _Handler.sessions_dir = sessions_dir

    server = http.server.HTTPServer(("0.0.0.0", port), _Handler)

    try:
        from rich.console import Console
        c = Console()
        c.print()
        c.print(f"[bold cyan]🎬 replay serve[/bold cyan]")
        c.print(f"   [green]→[/green] http://localhost:{port}")
        c.print(f"   [dim]Sessions directory: {sessions_dir.resolve()}[/dim]")
        c.print(f"   [dim]Press Ctrl+C to stop[/dim]")
        c.print()
    except ImportError:
        print(f"[replay] Serving at http://localhost:{port} — Ctrl+C to stop")

    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(f"http://localhost:{port}")).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[replay] Server stopped.")
