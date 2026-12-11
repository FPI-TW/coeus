"""外資公開研報下載：本機小網頁（綁 127.0.0.1，不經 Coeus 登入）。

啟動::

    uv run python scripts/public_research_ui.py
    # 瀏覽器開 http://127.0.0.1:8101/

可選 ``--port``／``--host``（預設只綁 loopback）。UI 與 CLI 共用
``scripts._public_research.run_download``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import queue
import sys
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts._public_research import (  # noqa: E402
    SOURCES,
    RunOptions,
    cloakbrowser_available,
    list_landed_files,
    list_sources,
    run_download,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "public_research"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8101

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


class StartBody(BaseModel):
    sources: list[str] = Field(min_length=1)
    limit: int | None = Field(default=None, ge=1)
    delay: float = Field(default=1.0, ge=0)
    dry_run: bool = False
    enrich_titles: bool = False
    force: bool = False
    browser: bool = False
    headed: bool = False
    since: str | None = None
    until: str | None = None
    out_dir: str | None = None


class JobState:
    """單一背景下載工作（同時間只跑一輪）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.cancel_flag = False
        self.summary: dict[str, Any] | None = None
        self.error: str | None = None
        self._log_q: queue.Queue[str | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._subscribers: list[queue.Queue[str | None]] = []

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "summary": self.summary,
                "error": self.error,
                "cloakbrowser": cloakbrowser_available(),
            }

    def subscribe(self) -> queue.Queue[str | None]:
        q: queue.Queue[str | None] = queue.Queue()
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str | None]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _broadcast(self, line: str | None) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(line)
            except queue.Full:
                pass

    def start(self, opts: RunOptions) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("已有下載在進行")
            self.running = True
            self.cancel_flag = False
            self.summary = None
            self.error = None

        def worker() -> None:
            def log(line: str) -> None:
                self._broadcast(line)

            def cancel() -> bool:
                return self.cancel_flag

            try:
                summary = run_download(opts, log=log, cancel=cancel)
                with self._lock:
                    self.summary = asdict(summary)
            except Exception as exc:  # 背景執行緒：記錯誤後結束
                with self._lock:
                    self.error = str(exc)
                self._broadcast(f"致命錯誤：{exc}")
            finally:
                with self._lock:
                    self.running = False
                self._broadcast(None)  # 串流結束哨兵

        self._thread = threading.Thread(target=worker, name="public-research-dl", daemon=True)
        self._thread.start()

    def request_cancel(self) -> bool:
        with self._lock:
            if not self.running:
                return False
            self.cancel_flag = True
            return True


def create_app(*, default_out: Path = DEFAULT_OUT) -> FastAPI:
    app = FastAPI(title="公開研報下載", docs_url=None, redoc_url=None)
    job = JobState()
    app.state.job = job
    app.state.default_out = default_out.resolve()

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return _PAGE_HTML

    @app.get("/api/meta")
    def meta() -> dict[str, Any]:
        return {
            "sources": [{"id": sid, "label": label} for sid, label in list_sources()],
            "default_out": str(app.state.default_out),
            "cloakbrowser": cloakbrowser_available(),
            "source_ids": list(SOURCES),
        }

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        return job.status()

    @app.get("/api/files")
    def files(limit: int = 100) -> dict[str, Any]:
        limit = max(1, min(limit, 500))
        rows = list_landed_files(app.state.default_out, limit=limit)
        return {"out_dir": str(app.state.default_out), "files": rows}

    @app.post("/api/run")
    def start_run(body: StartBody) -> dict[str, Any]:
        unknown = [s for s in body.sources if s not in SOURCES]
        if unknown:
            raise HTTPException(400, detail=f"未知來源：{', '.join(unknown)}")
        if body.headed and not body.browser:
            raise HTTPException(400, detail="headed 需搭配 browser")
        if body.browser and not cloakbrowser_available():
            raise HTTPException(
                400,
                detail="未安裝 cloakbrowser；請先：uv sync --group browser",
            )
        out = Path(body.out_dir).expanduser() if body.out_dir else app.state.default_out
        opts = RunOptions(
            sources=list(dict.fromkeys(body.sources)),
            out_dir=out,
            limit=body.limit,
            delay=body.delay,
            dry_run=body.dry_run,
            enrich_titles=body.enrich_titles,
            force=body.force,
            browser=body.browser,
            headed=body.headed,
            since=(body.since or "").strip() or None,
            until=(body.until or "").strip() or None,
        )
        try:
            job.start(opts)
        except RuntimeError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return {"ok": True, "running": True}

    @app.post("/api/cancel")
    def cancel_run() -> dict[str, Any]:
        ok = job.request_cancel()
        return {"ok": ok, "running": job.status()["running"]}

    @app.get("/api/events")
    async def events() -> StreamingResponse:
        q = job.subscribe()

        async def gen():
            try:
                yield "event: hello\ndata: {}\n\n"
                while True:
                    try:
                        line = await asyncio.to_thread(q.get, True, 15.0)
                    except queue.Empty:
                        yield ": ping\n\n"
                        continue
                    if line is None:
                        yield "event: done\ndata: {}\n\n"
                        break
                    payload = json.dumps({"line": line}, ensure_ascii=False)
                    yield f"event: log\ndata: {payload}\n\n"
            finally:
                job.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream", headers=_SSE_HEADERS)

    return app


_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>公開研報下載</title>
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin=""/>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Oxanium:wght@700&amp;display=swap"/>
<link rel="stylesheet"
 href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono&amp;family=Noto+Sans+TC&amp;display=swap"/>
<style>
  :root {
    --void: #e7f1f7;
    --ink: #123044;
    --glass: rgba(255, 255, 255, .86);
    --edge: rgba(11, 126, 168, .28);
    --text: #123044;
    --muted: #5c7386;
    --cyan: #0b7ea8;
    --amber: #e6a31a;
    --amber-deep: #a56b08;
    --ok: #0d8a55;
    --danger: #d64562;
    --well: #f7fbfd;
    color-scheme: light;
  }
  * { box-sizing: border-box; }
  html, body { min-height: 100%; }
  body {
    margin: 0;
    color: var(--text);
    font-family: "Noto Sans TC", "PingFang TC", "Microsoft JhengHei", sans-serif;
    background:
      radial-gradient(900px 420px at 8% -8%, rgba(11, 126, 168, .16), transparent 58%),
      radial-gradient(640px 320px at 100% 0%, rgba(230, 163, 26, .16), transparent 52%),
      linear-gradient(180deg, #f7fbfe 0%, var(--void) 46%, #d5e6f0 100%);
    line-height: 1.45;
  }
  body::before {
    content: "";
    position: fixed; inset: 0; pointer-events: none; z-index: 0;
    background-image:
      linear-gradient(rgba(11, 126, 168, .08) 1px, transparent 1px),
      linear-gradient(90deg, rgba(11, 126, 168, .07) 1px, transparent 1px);
    background-size: 48px 48px;
    mask-image: linear-gradient(180deg, #000 0%, transparent 78%);
  }
  body::after {
    content: "";
    position: fixed; left: -8%; right: -8%; bottom: -18%; height: 46vh;
    pointer-events: none; z-index: 0;
    background:
      linear-gradient(rgba(11, 126, 168, .18) 1px, transparent 1px),
      linear-gradient(90deg, rgba(11, 126, 168, .14) 1px, transparent 1px);
    background-size: 64px 64px;
    transform: perspective(420px) rotateX(68deg);
    transform-origin: center top;
    opacity: .55;
  }
  .shell { position: relative; z-index: 1; padding: 1.25rem 1.4rem 2.2rem; }
  header.mast {
    display: flex; flex-wrap: wrap; gap: 1rem;
    align-items: flex-end; justify-content: space-between;
    margin-bottom: 1.1rem;
  }
  .brand { display: flex; gap: .9rem; align-items: center; }
  .orb {
    width: 54px; height: 54px; border-radius: 16px; flex: none;
    background:
      radial-gradient(circle at 35% 30%, #fff 0 2px, transparent 3px),
      linear-gradient(145deg, #7af0ff, #126a86 42%, #071820 78%);
    box-shadow:
      0 1px 0 rgba(255,255,255,.8) inset,
      0 8px 0 #9ec4d6,
      0 14px 22px rgba(18, 48, 68, .22),
      0 0 18px rgba(11, 126, 168, .35);
    transform: rotateX(18deg) rotateZ(-8deg);
  }
  body.is-live .orb { animation: pulse 1.6s ease-in-out infinite; }
  @keyframes pulse {
    50% { box-shadow: 0 1px 0 #fff inset, 0 8px 0 #9ec4d6, 0 0 28px var(--cyan); }
  }
  h1 {
    margin: 0; font-family: Oxanium, "Noto Sans TC", sans-serif;
    font-size: 1.7rem; letter-spacing: .04em; font-weight: 700;
    color: var(--ink);
    text-shadow: 0 1px 0 #fff, 0 8px 18px rgba(11, 126, 168, .18);
  }
  .sub { color: var(--muted); font-size: .82rem; margin-top: .15rem; }
  .pills { display: flex; flex-wrap: wrap; gap: .5rem; }
  .badge {
    display: inline-flex; align-items: center; gap: .4rem;
    font-family: "IBM Plex Mono", ui-monospace, monospace;
    font-size: .72rem; letter-spacing: .04em;
    padding: .35rem .7rem; border-radius: 999px;
    color: var(--muted);
    background: linear-gradient(180deg, #ffffff, #e7f3f8);
    border: 1px solid rgba(11, 126, 168, .28);
    box-shadow: 0 4px 0 #c5dbe6, 0 8px 14px rgba(18, 48, 68, .12);
  }
  .badge.on { color: var(--ok); border-color: rgba(13, 138, 85, .45); }
  .badge.warn { color: #9a6a08; border-color: rgba(230, 163, 26, .7); }
  .dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: currentColor; box-shadow: 0 0 8px currentColor;
  }
  main.deck {
    display: grid; gap: 1rem;
    grid-template-columns: minmax(300px, 420px) minmax(0, 1fr);
    perspective: 1400px;
  }
  @media (max-width: 980px) { main.deck { grid-template-columns: 1fr; } }
  .card {
    position: relative;
    background: linear-gradient(165deg, #ffffff 0%, var(--glass) 46%, #e8f4fa 100%);
    border: 1px solid var(--edge);
    border-radius: 18px;
    padding: 1rem 1.05rem 1.1rem;
    box-shadow:
      0 1px 0 #fff inset,
      0 -14px 22px rgba(11, 126, 168, .06) inset,
      0 10px 0 #c9dde8,
      0 22px 36px rgba(18, 48, 68, .14);
    transform: translateZ(0) rotateX(1.2deg);
    transform-style: preserve-3d;
  }
  .card h2 {
    margin: 0 0 .7rem;
    font-family: Oxanium, "Noto Sans TC", sans-serif;
    font-size: .95rem; letter-spacing: .12em; text-transform: uppercase;
    color: var(--cyan);
  }
  .toolbar {
    display: flex; flex-wrap: wrap; gap: .5rem;
    align-items: center; justify-content: space-between; margin-bottom: .55rem;
  }
  .toolbar h2 { margin: 0; }
  .sources {
    display: grid; grid-template-columns: 1fr 1fr; gap: .55rem;
    max-height: 280px; overflow: auto; padding: .15rem .15rem .4rem;
  }
  @media (max-width: 640px) { .sources { grid-template-columns: 1fr; } }
  .src { position: relative; display: block; cursor: pointer; }
  .src input {
    position: absolute; inset: 0; z-index: 2;
    width: 100%; height: 100%; margin: 0; opacity: 0; cursor: pointer;
  }
  .src-face {
    display: flex; flex-direction: column; gap: .1rem;
    min-height: 58px; padding: .45rem .55rem .5rem;
    border-radius: 12px;
    background: linear-gradient(180deg, #ffffff, #e4f2f8);
    border: 1px solid rgba(11, 126, 168, .2);
    box-shadow: 0 5px 0 #c5dce8, 0 9px 14px rgba(18, 48, 68, .1);
    transition: transform .12s ease, box-shadow .12s ease, border-color .12s;
  }
  .src:hover .src-face { transform: translateY(-2px); }
  .src input:checked + .src-face {
    transform: translateY(4px);
    border-color: var(--cyan);
    background: linear-gradient(180deg, #e7f8ff, #c5e8f6);
    box-shadow: 0 1px 0 #8ec4d8, 0 0 0 3px rgba(11, 126, 168, .16);
  }
  .src input:focus-visible + .src-face { outline: 2px solid var(--amber); outline-offset: 2px; }
  .src-id {
    font-family: "IBM Plex Mono", ui-monospace, monospace;
    font-size: .72rem; color: var(--cyan);
  }
  .src-label { font-size: .75rem; color: var(--text); }
  .row { display: flex; flex-wrap: wrap; gap: .65rem .75rem; margin-top: .8rem; }
  .field { display: flex; flex-direction: column; gap: .28rem; font-size: .75rem; color: var(--muted); }
  .field input {
    background: #fff; color: var(--text);
    border: 1px solid rgba(11, 126, 168, .28);
    border-radius: 10px; padding: .45rem .55rem; min-width: 7.2rem;
    font-family: "IBM Plex Mono", ui-monospace, monospace; font-size: .82rem;
    box-shadow: 0 3px 0 #d5e6ef inset, 0 1px 0 #fff;
  }
  .field input:focus { outline: 2px solid var(--cyan); outline-offset: 1px; }
  .hint { margin: .55rem 0 0; font-size: .78rem; color: var(--muted); }
  .checks { display: flex; flex-wrap: wrap; gap: .45rem; margin-top: .85rem; }
  .checks label {
    display: flex; gap: .4rem; align-items: center; cursor: pointer;
    font-size: .8rem; padding: .35rem .55rem; border-radius: 999px;
    background: #fff;
    border: 1px solid rgba(11, 126, 168, .18);
    box-shadow: 0 3px 0 #d7e6ee;
  }
  .checks input { accent-color: var(--cyan); }
  .actions { display: flex; flex-wrap: wrap; gap: .55rem; margin-top: 1rem; }
  button {
    font-family: Oxanium, "Noto Sans TC", sans-serif;
    border: 0; cursor: pointer; border-radius: 12px;
    padding: .62rem 1rem; font-weight: 700; letter-spacing: .04em;
  }
  button:disabled { opacity: .42; cursor: not-allowed; }
  .btn-primary {
    color: #1a1204;
    background: linear-gradient(180deg, #ffe08a, var(--amber) 46%, #c48412);
    box-shadow:
      0 1px 0 rgba(255,255,255,.7) inset,
      0 6px 0 var(--amber-deep),
      0 12px 18px rgba(0,0,0,.4);
  }
  .btn-primary:hover:not(:disabled) { transform: translateY(-1px); }
  .btn-primary:active:not(:disabled) {
    transform: translateY(5px);
    box-shadow: 0 1px 0 #fff8 inset, 0 1px 0 var(--amber-deep);
  }
  .btn-danger {
    color: #fff;
    background: linear-gradient(180deg, #ff8ea3, var(--danger) 50%, #b42340);
    box-shadow: 0 1px 0 rgba(255,255,255,.35) inset, 0 5px 0 #6e1024;
  }
  .btn-ghost {
    color: var(--ink);
    background: linear-gradient(180deg, #ffffff, #e7f3f8);
    border: 1px solid rgba(11, 126, 168, .28);
    box-shadow: 0 4px 0 #c5dbe6;
  }
  .stack { display: flex; flex-direction: column; gap: 1rem; min-width: 0; }
  #log {
    font-family: "IBM Plex Mono", ui-monospace, monospace;
    font-size: .75rem; color: #1a4a62;
    background:
      linear-gradient(180deg, rgba(11, 126, 168, .06), transparent 28%),
      var(--well);
    border: 1px solid rgba(11, 126, 168, .22);
    border-radius: 14px;
    padding: .8rem .85rem;
    height: 320px; overflow: auto; white-space: pre-wrap; word-break: break-all;
    box-shadow: 0 8px 18px rgba(18, 48, 68, .08) inset, 0 1px 0 #fff;
  }
  .table-wrap { overflow: auto; max-height: 280px; border-radius: 12px; }
  table { width: 100%; border-collapse: collapse; font-size: .78rem; }
  th, td {
    text-align: left; padding: .5rem .4rem; vertical-align: top;
    border-bottom: 1px solid rgba(11, 126, 168, .14);
  }
  th {
    color: var(--cyan); font-weight: 500; letter-spacing: .06em;
    font-family: Oxanium, sans-serif; font-size: .72rem;
  }
  td.path {
    font-family: "IBM Plex Mono", ui-monospace, monospace;
    font-size: .7rem; color: var(--muted);
  }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation: none !important; transition: none !important;
    }
  }
</style>
</head>
<body>
<div class="shell">
<header class="mast">
  <div class="brand">
    <div class="orb" aria-hidden="true"></div>
    <div>
      <h1>公開研報下載</h1>
      <div class="sub">本機艙 · loopback · 已選 <span id="selCount">0</span> 個來源</div>
    </div>
  </div>
  <div class="pills">
    <span id="statusBadge" class="badge"><span class="dot"></span>閒置</span>
    <span id="browserBadge" class="badge">CloakBrowser …</span>
  </div>
</header>
<main class="deck">
  <section class="card">
    <h2>來源與參數</h2>
    <div class="sources" id="sources"></div>
    <div class="row">
      <label class="field">起始日（含）
        <input type="date" id="since" value="2026-08-06"/>
      </label>
      <label class="field">迄日（含）
        <input type="date" id="until"/>
      </label>
      <label class="field">每來源上限
        <input type="number" id="limit" min="1" placeholder="不限" value=""/>
      </label>
      <label class="field">間隔（秒）
        <input type="number" id="delay" min="0" step="0.1" value="1"/>
      </label>
    </div>
    <p class="hint">
      有填起始／迄日時，會先盡量發現再依報告日期篩選（無日期的篇會略過）；
      上限是篩完後每來源最多下幾篇。
    </p>
    <div class="checks">
      <label><input type="checkbox" id="browser"/> CloakBrowser</label>
      <label><input type="checkbox" id="headed"/> 顯示視窗</label>
      <label><input type="checkbox" id="dryRun"/> 只探清單</label>
      <label><input type="checkbox" id="force"/> 忽略狀態檔</label>
      <label><input type="checkbox" id="enrich"/> 大和補標題</label>
    </div>
    <p class="hint" id="outHint"></p>
    <div class="actions">
      <button type="button" class="btn-primary" id="btnStart">開始下載</button>
      <button type="button" class="btn-danger" id="btnCancel" disabled>取消</button>
      <button type="button" class="btn-ghost" id="btnAll">全選</button>
      <button type="button" class="btn-ghost" id="btnNone">全不選</button>
    </div>
  </section>
  <div class="stack">
    <section class="card">
      <div class="toolbar">
        <h2>進度</h2>
        <button type="button" class="btn-ghost" id="btnClearLog">清除日誌</button>
      </div>
      <div id="log"></div>
    </section>
    <section class="card">
      <div class="toolbar">
        <h2>已落地檔案</h2>
        <button type="button" class="btn-ghost" id="btnRefresh">重新整理</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>來源</th><th>標題</th><th>路徑</th><th>大小</th></tr></thead>
          <tbody id="files"></tbody>
        </table>
      </div>
    </section>
  </div>
</main>
</div>
<script>
const $ = (id) => document.getElementById(id);
const logEl = $("log");
let es = null;
let running = false;

function appendLog(line) {
  logEl.textContent += line + "\\n";
  logEl.scrollTop = logEl.scrollHeight;
}

function setRunning(on) {
  running = on;
  document.body.classList.toggle("is-live", on);
  $("btnStart").disabled = on;
  $("btnCancel").disabled = !on;
  const b = $("statusBadge");
  b.innerHTML = '<span class="dot"></span>' + (on ? "下載中" : "閒置");
  b.className = "badge" + (on ? " on" : "");
}
function refreshSel() {
  const n = document.querySelectorAll("#sources input:checked").length;
  const el = $("selCount");
  if (el) el.textContent = String(n);
}

function fmtBytes(n) {
  if (n < 1024) return n + " B";
  if (n < 1048576) return (n/1024).toFixed(1) + " KB";
  return (n/1048576).toFixed(1) + " MB";
}

async function loadMeta() {
  const r = await fetch("/api/meta");
  const m = await r.json();
  $("outHint").textContent = "落地目錄：" + m.default_out;
  const bb = $("browserBadge");
  if (m.cloakbrowser) {
    bb.textContent = "CloakBrowser 可用";
    bb.className = "badge on";
  } else {
    bb.textContent = "未裝 CloakBrowser";
    bb.className = "badge warn";
  }
  const box = $("sources");
  box.innerHTML = "";
  for (const s of m.sources) {
    const id = "src_" + s.id;
    const lab = document.createElement("label");
    lab.className = "src";
    lab.innerHTML =
      `<input type="checkbox" id="${id}" value="${s.id}"/>` +
      `<span class="src-face">` +
      `<span class="src-id">${s.id}</span>` +
      `<span class="src-label">${s.label}</span></span>`;
    box.appendChild(lab);
    const defaults = ["goldman_sachs","dir","nomura_holdings","bofa_institute"];
    if (defaults.includes(s.id)) {
      lab.querySelector("input").checked = true;
    }
  }
}

async function loadFiles() {
  const r = await fetch("/api/files?limit=80");
  const data = await r.json();
  const tb = $("files");
  tb.innerHTML = "";
  if (!data.files.length) {
    tb.innerHTML = '<tr><td colspan="4" style="color:var(--muted)">尚無 PDF</td></tr>';
    return;
  }
  for (const f of data.files) {
    const tr = document.createElement("tr");
    tr.innerHTML =
      `<td>${f.source||""}</td>` +
      `<td>${escapeHtml(f.title||"—")}</td>` +
      `<td class="path">${escapeHtml(f.path)}</td>` +
      `<td>${fmtBytes(f.bytes)}</td>`;
    tb.appendChild(tr);
  }
}

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function selectedSources() {
  return [...document.querySelectorAll("#sources input:checked")].map(el => el.value);
}

function connectEvents() {
  return new Promise((resolve, reject) => {
    if (es) es.close();
    es = new EventSource("/api/events");
    const timer = setTimeout(() => reject(new Error("SSE 連線逾時")), 8000);
    es.addEventListener("hello", () => {
      clearTimeout(timer);
      resolve();
    });
    es.addEventListener("log", (ev) => {
      try { appendLog(JSON.parse(ev.data).line); }
      catch { appendLog(ev.data); }
    });
    es.addEventListener("done", () => {
      setRunning(false);
      loadFiles();
      pollStatus();
      if (es) { es.close(); es = null; }
    });
    es.onerror = () => {
      /* 串流正常結束後瀏覽器也可能觸發 error；已 close 則忽略 */
    };
  });
}

async function pollStatus() {
  const r = await fetch("/api/status");
  const s = await r.json();
  setRunning(!!s.running);
  if (s.summary && !s.running) {
    const sum = s.summary;
    const cancelled = sum.cancelled ? "（已取消）" : "";
    appendLog(
      `— 摘要 landed=${sum.landed} skipped=${sum.skipped} ` +
      `failed=${sum.failed}` + cancelled
    );
  }
  if (s.error) appendLog("錯誤：" + s.error);
}

$("btnStart").onclick = async () => {
  const sources = selectedSources();
  if (!sources.length) { appendLog("請至少選一個來源"); return; }
  const limitRaw = $("limit").value.trim();
  const body = {
    sources,
    limit: limitRaw ? Number(limitRaw) : null,
    delay: Number($("delay").value) || 1,
    dry_run: $("dryRun").checked,
    force: $("force").checked,
    enrich_titles: $("enrich").checked,
    browser: $("browser").checked,
    headed: $("headed").checked,
    since: $("since").value || null,
    until: $("until").value || null,
  };
  appendLog("—— 開始 ——");
  try {
    await connectEvents();
  } catch (e) {
    appendLog("無法訂閱進度：" + e);
    return;
  }
  const r = await fetch("/api/run", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  if (!r.ok) {
    const err = await r.json().catch(() => ({}));
    appendLog("無法啟動：" + (err.detail || r.status));
    if (es) { es.close(); es = null; }
    return;
  }
  setRunning(true);
};

$("btnCancel").onclick = async () => {
  await fetch("/api/cancel", { method: "POST" });
  appendLog("（已送出取消）");
};
$("btnClearLog").onclick = () => { logEl.textContent = ""; };
$("btnRefresh").onclick = () => loadFiles();
$("btnAll").onclick = () => document.querySelectorAll("#sources input").forEach(el => el.checked = true);
$("btnNone").onclick = () => document.querySelectorAll("#sources input").forEach(el => el.checked = false);

$("browser").addEventListener("change", () => {
  if ($("browser").checked && $("browserBadge").textContent.includes("未裝")) {
    appendLog("提示：請先 uv sync --group browser");
  }
});

$("sources").addEventListener("change", refreshSel);
$("btnAll").addEventListener("click", () => setTimeout(refreshSel, 0));
$("btnNone").addEventListener("click", () => setTimeout(refreshSel, 0));
loadMeta().then(() => { refreshSel(); return loadFiles(); }).then(pollStatus);
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="外資公開研報下載本機 UI（127.0.0.1）")
    p.add_argument("--host", default=DEFAULT_HOST, help=f"綁定位址（預設 {DEFAULT_HOST}）")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"埠號（預設 {DEFAULT_PORT}）")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"落地目錄（預設 {DEFAULT_OUT}）")
    args = p.parse_args(argv)

    if args.host not in ("127.0.0.1", "localhost", "::1") and args.host != "0.0.0.0":
        # 允許明確綁 0.0.0.0，但預設警告；仍啟動
        print(f"警告：綁定 {args.host}（非 loopback），請確認網路環境", file=sys.stderr)

    import uvicorn

    app = create_app(default_out=args.out)
    print(f"公開研報下載 UI → http://{args.host}:{args.port}/", flush=True)
    print(f"落地目錄：{args.out.resolve()}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
