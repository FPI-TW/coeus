r"""外資公開研報下載：本機小工具網頁（只綁 loopback，不經 Coeus 登入）。

啟動::

    # NAS 研報匯入資料夾的可寫掛載（同步用的 /mnt/nas-research 是唯讀，不能共用）
    sudo mkdir -p /mnt/nas-research-rw
    sudo mount -t drvfs '\\192.168.1.100\投資研究處\02.研究資源\研報自動匯入' /mnt/nas-research-rw \
        -o uid=1000,gid=1000

    uv run python scripts/public_research_ui.py
    # 瀏覽器開 http://127.0.0.1:8101/；檔案落在 /mnt/nas-research-rw/外資公開研究/<來源>/

流程：勾來源 → 搜尋（預覽清單，標出已下載過的）→ 勾要的 → 下載到 NAS 落地目錄，之後由既有的
NAS 同步照常入庫。另有每日排程的增量收錄（工具開著時才會跑；要常駐請改用 CLI 的
``--incremental`` 掛 cron／systemd timer）與各來源健康度。

落地目錄只在啟動時決定（``--out`` 或 ``PUBLIC_RESEARCH_OUT``），請求不能改；沒有登入，
所以只准綁 127.0.0.1／localhost／::1，並檢查 Host 與 Origin 擋 DNS rebinding 與跨站請求。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import queue
import sys
import threading
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts._public_research import (  # noqa: E402
    DEFAULT_STATE_DIR,
    SOURCES,
    Candidate,
    CloakBrowserSession,
    HttpClient,
    RunSummary,
    _summarize,
    candidate_id,
    check_out_dir,
    cloakbrowser_available,
    default_out_dir,
    discover_sources,
    download_by_source,
    list_landed_files,
    parse_ymd,
    preview_item,
    record_discovery_health,
    run_incremental,
)
from scripts._public_research_state import (  # noqa: E402
    RunLog,
    ScheduleSettings,
    ScheduleStore,
    StateStore,
    validate_schedule_time,
)

PAGE_PATH = Path(__file__).with_name("public_research_ui.html")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8101
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SCHEDULER_TICK_SECONDS = 30.0
LOG_BUFFER_LINES = 600

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


class DiscoverBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[str] = Field(min_length=1)
    since: str | None = None
    until: str | None = None
    limit: int | None = Field(default=None, ge=1, le=800)
    enrich_titles: bool = False
    browser: bool = False
    headed: bool = False


class DownloadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[str] = Field(min_length=1)
    force: bool = False


class ScheduleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    time: str
    sources: list[str]
    lookback_days: int = Field(ge=1, le=365)
    limit_per_source: int = Field(ge=1, le=500)


class Job:
    """同一時間只跑一個工作（搜尋、下載、增量收錄），排程與手動共用。"""

    def __init__(self, run_log: RunLog) -> None:
        self._lock = threading.Lock()
        self._run_log = run_log
        self.running = False
        self.kind: str | None = None
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.summary: dict[str, Any] | None = None
        self.error: str | None = None
        self.cancel_flag = False
        self.lines: deque[str] = deque(maxlen=LOG_BUFFER_LINES)
        self._subscribers: list[queue.Queue[dict[str, Any] | None]] = []
        # 最近一次搜尋的結果：id → Candidate，以及搜尋時的參數（下載沿用瀏覽器選項）。
        self.preview: dict[str, Candidate] = {}
        self.preview_meta: dict[str, Any] | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "kind": self.kind,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "summary": self.summary,
                "error": self.error,
            }

    def subscribe(self) -> tuple[queue.Queue[dict[str, Any] | None], list[str]]:
        q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        with self._lock:
            self._subscribers.append(q)
            backlog = list(self.lines)
        return q, backlog

    def unsubscribe(self, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _emit(self, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            q.put_nowait(event)

    def log(self, line: str) -> None:
        with self._lock:
            self.lines.append(line)
        self._run_log.write(line)
        self._emit({"event": "log", "line": line})

    def start(self, kind: str, work: Callable[[Callable[[str], None], Callable[[], bool]], RunSummary]) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("已有工作在進行")
            self.running = True
            self.kind = kind
            self.cancel_flag = False
            self.summary = None
            self.error = None
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = None
            self.lines.clear()
        self._emit({"event": "status"})

        def worker() -> None:
            try:
                summary = work(self.log, lambda: self.cancel_flag)
                with self._lock:
                    self.summary = asdict(summary)
            except Exception as exc:  # 背景執行緒：記錯誤後結束
                with self._lock:
                    self.error = str(exc)
                self.log(f"致命錯誤：{exc}")
            finally:
                with self._lock:
                    self.running = False
                    self.finished_at = datetime.now().isoformat(timespec="seconds")
                self._emit({"event": "status"})

        threading.Thread(target=worker, name=f"public-research-{kind}", daemon=True).start()

    def request_cancel(self) -> bool:
        with self._lock:
            if not self.running:
                return False
            self.cancel_flag = True
            return True


def _hostname(host_header: str) -> str:
    if host_header.startswith("["):
        return host_header[1:].split("]", 1)[0]
    return host_header.rsplit(":", 1)[0] if host_header.count(":") == 1 else host_header


def create_app(
    *,
    out_dir: Path | None = None,
    state_dir: Path = DEFAULT_STATE_DIR,
    scheduler: bool = True,
) -> FastAPI:
    out_dir = (out_dir or default_out_dir()).expanduser().resolve()
    state_dir = state_dir.expanduser().resolve()
    run_log = RunLog(state_dir)
    schedules = ScheduleStore(state_dir)
    job = Job(run_log)
    stop = threading.Event()

    def scheduler_loop() -> None:
        while not stop.wait(SCHEDULER_TICK_SECONDS):
            try:
                settings = schedules.load()
                if settings.due_slot(datetime.now()) is None or job.status()["running"]:
                    continue
                start_incremental(scheduled=True)
            except Exception as exc:  # 排程執行緒不能死
                run_log.write(f"排程錯誤：{exc}")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):  # noqa: ANN202
        if scheduler:
            threading.Thread(target=scheduler_loop, name="public-research-scheduler", daemon=True).start()
        yield
        stop.set()

    app = FastAPI(title="外資公開研究下載", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.job = job
    app.state.out_dir = out_dir
    app.state.state_dir = state_dir
    app.state.schedules = schedules

    def store() -> StateStore:
        return StateStore(state_dir, legacy_out_dir=out_dir)

    @app.middleware("http")
    async def loopback_only(request: Request, call_next):  # noqa: ANN001, ANN202
        if _hostname(request.headers.get("host", "")) not in LOOPBACK_HOSTS:
            return JSONResponse({"detail": "只接受本機位址"}, status_code=403)
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).hostname not in LOOPBACK_HOSTS:
                return JSONResponse({"detail": "拒絕跨站請求"}, status_code=403)
        return await call_next(request)

    def validate_sources(sources: list[str]) -> list[str]:
        unknown = [s for s in sources if s not in SOURCES]
        if unknown:
            raise HTTPException(400, detail=f"未知來源：{', '.join(unknown)}")
        return list(dict.fromkeys(sources))

    def schedule_payload(settings: ScheduleSettings) -> dict[str, Any]:
        nxt = settings.next_run(datetime.now())
        return {**asdict(settings), "next_run": nxt.isoformat(timespec="minutes") if nxt else None}

    def incremental_work(settings: ScheduleSettings) -> Callable[..., RunSummary]:
        def work(log: Callable[[str], None], cancel: Callable[[], bool]) -> RunSummary:
            return run_incremental(
                settings.sources,
                out_dir=out_dir,
                state_dir=state_dir,
                lookback_days=settings.lookback_days,
                limit_per_source=settings.limit_per_source,
                log=log,
                cancel=cancel,
            )
        return work

    def start_incremental(*, scheduled: bool) -> None:
        settings = schedules.load()
        if not settings.sources:
            raise HTTPException(400, detail="排程沒有選來源")
        inner = incremental_work(settings)

        def work(log: Callable[[str], None], cancel: Callable[[], bool]) -> RunSummary:
            log("排程增量收錄開始" if scheduled else "增量收錄開始")
            summary = inner(log, cancel)
            latest = schedules.load()
            if scheduled:
                latest.last_run_at = datetime.now().isoformat(timespec="seconds")
            latest.last_result = {
                **asdict(summary),
                "errors": summary.errors[:20],
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "scheduled": scheduled,
            }
            schedules.save(latest)
            return summary

        job.start("scheduled" if scheduled else "incremental", work)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return PAGE_PATH.read_text(encoding="utf-8")

    @app.get("/api/meta")
    def meta() -> dict[str, Any]:
        return {
            "sources": [
                {"id": sid, "name": m["name"], "label": m["label"], "code": m["code"]}
                for sid, m in SOURCES.items()
            ],
            "out_dir": str(out_dir),
            "out_dir_problem": check_out_dir(out_dir),
            "state_dir": str(state_dir),
            "cloakbrowser": cloakbrowser_available(),
        }

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        st = store()
        return {
            "job": job.status(),
            "health": {sid: st.health_of(sid).to_public() for sid in SOURCES},
            "schedule": schedule_payload(schedules.load()),
            "preview_count": len(job.preview),
        }

    @app.post("/api/discover")
    def discover(body: DiscoverBody) -> dict[str, Any]:
        sources = validate_sources(body.sources)
        if body.headed and not body.browser:
            raise HTTPException(400, detail="顯示視窗需搭配瀏覽器模式")
        if body.browser and not cloakbrowser_available():
            raise HTTPException(400, detail="未安裝 cloakbrowser；請先：uv sync --group browser")
        try:
            since = parse_ymd(body.since, label="起日")
            until = parse_ymd(body.until, label="迄日")
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        if since and until and since > until:
            raise HTTPException(400, detail="起日不可晚於迄日")
        params = {**body.model_dump(), "sources": sources, "since": since, "until": until}

        def work(log: Callable[[str], None], cancel: Callable[[], bool]) -> RunSummary:
            st = store()
            browser = CloakBrowserSession(headless=not body.headed) if body.browser else None
            try:
                with HttpClient(browser=browser) as http:
                    results, cancelled = discover_sources(
                        http, sources, since=since, until=until, limit=body.limit,
                        enrich_titles=body.enrich_titles, log=log, cancel=cancel,
                    )
            finally:
                if browser is not None:
                    browser.close()
            record_discovery_health(st, results)
            found = {candidate_id(c): c for r in results for c in r.candidates}
            job.preview = found
            job.preview_meta = {**params, "at": datetime.now().isoformat(timespec="seconds")}
            errors = [f"{r.source}: {r.error}" for r in results if r.error]
            new = sum(1 for c in found.values() if not st.is_done(c.key))
            log(f"搜尋完成：{len(found)} 篇，其中 {new} 篇未下載")
            return RunSummary(rc=0 if found or not errors else 1, errors=errors, cancelled=cancelled)

        try:
            job.start("discover", work)
        except RuntimeError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return {"ok": True}

    @app.get("/api/preview")
    def preview() -> dict[str, Any]:
        st = store()
        items = [preview_item(c, st) for c in job.preview.values()]
        items.sort(key=lambda it: (str(it["report_date"] or ""), str(it["title"])), reverse=True)
        return {"meta": job.preview_meta, "items": items}

    @app.post("/api/download")
    def download(body: DownloadBody) -> dict[str, Any]:
        missing = [i for i in body.ids if i not in job.preview]
        if missing:
            raise HTTPException(400, detail="清單已過期，請重新搜尋")
        problem = check_out_dir(out_dir)
        if problem:
            raise HTTPException(400, detail=problem)
        picked = [job.preview[i] for i in dict.fromkeys(body.ids)]
        params = job.preview_meta or {}
        use_browser = bool(params.get("browser")) and any(c.needs_browser for c in picked)

        def work(log: Callable[[str], None], cancel: Callable[[], bool]) -> RunSummary:
            st = store()
            browser = CloakBrowserSession(headless=not params.get("headed")) if use_browser else None
            try:
                with HttpClient(browser=browser) as http:
                    totals = download_by_source(
                        http, picked, out_dir, store=st, force=body.force, log=log, cancel=cancel,
                    )
            finally:
                if browser is not None:
                    browser.close()
            return _summarize(totals, log=log, discovery_errors=[])

        try:
            job.start("download", work)
        except RuntimeError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return {"ok": True, "count": len(picked)}

    @app.post("/api/cancel")
    def cancel_run() -> dict[str, Any]:
        return {"ok": job.request_cancel()}

    @app.get("/api/schedule")
    def get_schedule() -> dict[str, Any]:
        return schedule_payload(schedules.load())

    @app.put("/api/schedule")
    def put_schedule(body: ScheduleBody) -> dict[str, Any]:
        sources = validate_sources(body.sources)
        try:
            at = validate_schedule_time(body.time)
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        if body.enabled and not sources:
            raise HTTPException(400, detail="啟用排程至少要選一個來源")
        current = schedules.load()
        changed_time = at != current.time
        current.enabled = body.enabled
        current.time = at
        current.sources = sources
        current.lookback_days = body.lookback_days
        current.limit_per_source = body.limit_per_source
        if changed_time or (body.enabled and not current.active_since):
            # 新設定或改時間：從現在起算，不立刻補跑今天已過的時刻。
            current.active_since = datetime.now().isoformat(timespec="seconds")
        schedules.save(current)
        return schedule_payload(current)

    @app.post("/api/schedule/run")
    def run_schedule_now() -> dict[str, Any]:
        problem = check_out_dir(out_dir)
        if problem:
            raise HTTPException(400, detail=problem)
        try:
            start_incremental(scheduled=False)
        except RuntimeError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return {"ok": True}

    @app.get("/api/files")
    def files(limit: int = 200) -> dict[str, Any]:
        limit = max(1, min(limit, 1000))
        return {"out_dir": str(out_dir), "files": list_landed_files(store(), out_dir, limit=limit)}

    @app.get("/api/events")
    async def events() -> StreamingResponse:
        q, backlog = job.subscribe()

        async def gen():  # noqa: ANN202
            try:
                yield "event: hello\ndata: {}\n\n"
                for line in backlog:
                    yield f"event: log\ndata: {json.dumps({'line': line}, ensure_ascii=False)}\n\n"
                while True:
                    try:
                        item = await asyncio.to_thread(q.get, True, 15.0)
                    except queue.Empty:
                        yield ": ping\n\n"
                        continue
                    if item is None:
                        break
                    if item["event"] == "log":
                        payload = json.dumps({"line": item["line"]}, ensure_ascii=False)
                        yield f"event: log\ndata: {payload}\n\n"
                    else:
                        yield "event: status\ndata: {}\n\n"
            finally:
                job.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream", headers=_SSE_HEADERS)

    return app


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="外資公開研究下載小工具（只綁本機）")
    p.add_argument("--host", default=DEFAULT_HOST, help=f"綁定位址，只接受本機位址（預設 {DEFAULT_HOST}）")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"埠號（預設 {DEFAULT_PORT}）")
    p.add_argument(
        "--out", type=Path, default=None,
        help="落地目錄（預設 PUBLIC_RESEARCH_OUT，沒設則是 /mnt/nas-research-rw/外資公開研究）",
    )
    p.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="下載紀錄、健康度、排程設定")
    p.add_argument("--no-scheduler", action="store_true", help="不跑排程（只手動）")
    args = p.parse_args(argv)

    if args.host not in LOOPBACK_HOSTS:
        print(f"拒絕綁定 {args.host}：本工具沒有登入，只能綁本機位址", file=sys.stderr)
        return 2

    import uvicorn

    app = create_app(out_dir=args.out, state_dir=args.state_dir, scheduler=not args.no_scheduler)
    problem = check_out_dir(app.state.out_dir)
    print(f"外資公開研究下載 → http://{args.host}:{args.port}/", flush=True)
    print(f"落地目錄：{app.state.out_dir}" + (f"（{problem}）" if problem else ""), flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
