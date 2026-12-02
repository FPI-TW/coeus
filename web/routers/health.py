# web/routers/health.py
"""存活探測：`GET /healthz`（**免認證**，回報 DB 可用性）。

## 為什麼需要它

本站的認證是 deny-by-default middleware，且**登入路徑完全不碰 DB**
（`web/auth.py` 無任何 DB 相依）。於是 DB 掛掉時的故障型態是最糟的一種
「假活著」：站台開得起來、登入還會成功、每一個查詢 500。

而在此之前**沒有任何探測能分辨**——`/healthz` 與 `/zzz-nonexistent` 都回 302
（被 auth middleware 導向 /login），外部監控看到的都是「有回應」。`/api/stats`
在 auth 之後且經 TTL 快取，也代替不了。

## 設計上的取捨（這是唯一免認證且對外可達的資料端點）

- **不洩漏任何資訊**：只回 `{"status": "ok"|"degraded"}`。不含 DB 版本、錯誤訊息、
  主機名、堆疊。探測失敗的細節只進 server 日誌。
- **抗打**：探測結果快取 `_TTL` 秒。免認證端點會被掃描器與監控同時打，沒有快取
  等於把 DB 往返暴露給任何人。快取讓最壞情況是每 `_TTL` 秒一次 `SELECT 1`。
- **有界**：探測包 `asyncio.timeout`，DB hang 住時回 degraded 而不是把連線耗在這裡。
- **語意正確**：健康 200、DB 不可用 **503**，讓 uptime 監控與負載平衡器能正確動作
  （回 200 帶 degraded 欄位的話，多數監控預設仍判定為健康）。

## `/healthz/storage`：物件儲存探測為什麼是另一支端點

`OBJECT_STORAGE_MODE=r2` 時 `has_file` 只認 object key、缺 key 即 503 不回退；bucket 或憑證
出問題時原檔與 PDF 全壞，而 `/healthz` 照樣綠。在這支端點之前，唯一的偵測是每週一次的
對帳 timer，最壞延遲七天。

不併進 `/healthz` 有兩個理由：

- **`/healthz` 的狀態碼是給外部監控與負載平衡器看的**。R2 掛掉時檢索、問答、雷達、簡報都
  還活著，回 503 會讓它們把一個活著的站判成死的。
- **`/healthz` 的回應只有 `status` 一個鍵是釘死的不變量**（對外免認證端點不洩漏任何資訊）。

所以另開一支、而且只回答**本機直連**的請求（`dev_mode.is_direct_loopback`：對端 loopback、
無代理 header、Host 是本機）。經邊緣進來的請求一律 404，與不存在的路由無從分辨——它在
auth 白名單裡，但對外等於不存在。消費端是 `scripts/check_web_health.sh`（本來就打 127.0.0.1）。

抗打的方式與上面相同但時間尺度不同：成功快取 5 分鐘（每次探測是一個計費的 R2 list 操作，
每月約 8,600 次），失敗快取 60 秒並要求連續兩次才翻 degraded。探測狀態與這幾個時間常數在 `web/health_probes.py`
（`/api/admin/diagnostics` 被動讀同一份結論）。

## `/healthz/llm`：LLM 帳號（金鑰、端點、額度）

同樣的理由另開、同樣只回答本機直連（其餘 404）、同樣在白名單裡：問答與批次的 LLM 段全靠同一個供應商，
額度用完或 401 時問答每題失敗而 `/healthz` 照樣綠。回應只有 `{"llm": state}`。狀態、快取、額度閂鎖與主答設定
錯誤（`misconfigured`）的判定都在 `app/services/llm_health.py`；消費端是探針（只認 503，退出碼 8）。

## `/healthz/security`：安全事件的狀態型告警（Admin v2）

同樣另開、同樣只回答本機直連（其餘 404）、同樣在白名單裡。回應只有 `{"security": state}`，**不回任何事件細節**
（計數與帳號在 `/api/admin/security/alerts`，要登入＋`audit.read`）。判斷是 `security_ops.evaluate_alerts`：
`SECURITY_WINDOW_MINUTES`（15）分鐘內全站登入失敗（含被限流擋下的請求）達 `SECURITY_LOGIN_FAILURE_THRESHOLD`（20）、
同一帳號「上次登入成功之後」連續失敗達 `SECURITY_ACCOUNT_FAILURE_THRESHOLD`（5）、權限提升失敗達
`SECURITY_ELEVATE_FAILURE_THRESHOLD`（3）、稽核鏈驗證失敗（結果快取 `AUDIT_VERIFY_CACHE_SECONDS`）。
state：`ok`（200）、`unknown`（判不出來，200）、`audit_chain_broken`／`elevate_failures`／`account_failures`／
`login_failures`（503；多項同時成立回最前面那一個）。結論快取 `_SECURITY_TTL` 秒、整個判斷最多 `_SECURITY_WAIT` 秒
（逾時＝unknown）。每次重算前順手把到期的限流彙總落庫（探針每 2 分鐘打一次，等於彙總的定期 flush）。
消費端是 `scripts/check_security_health.sh`（接 P5 instance `report-mark-security-incident`）：只送狀態型告警
（開場／升級／恢復），不為每筆登入事件發 webhook（使用者定案 9）。

## `/healthz/feed`：新檔來源主機的信標（另一台主機的 NAS → R2 inbox 這一段）

同樣另開、同樣只回答本機直連（其餘 404）、同樣在白名單裡。回應只有 `{"feed": state}`。這台主機的新研報若來自
另一台主機推到 R2 `inbox/` 的檔（EC2 的 `SYNC_SOURCE=r2-inbox`），來源那台停機、sync 沒在跑、NAS 掛不上或推送失敗時，
這裡看到的只是「inbox 沒有新檔」——自己的 sync 與 `/healthz` 照樣綠。來源那台每 10 分鐘把服務狀態與來源段結果
發布成信標（`beacons/<名稱>.json`），這支端點讀 `HOST_BEACON_WATCH` 指定的那一個並判讀；詞彙、規則與「不信任
發布端時鐘」的做法都在 `app/services/host_beacon.py`。state：`ok`、`disabled`（沒設定要監看）、`unknown`（R2 讀不到或
逾時——那是 `/healthz/storage` 的事，這裡不重複告警）回 200；`host_beacon.ALERT_STATES` 回 503。讀取跑在執行緒裡，
最多等 `_FEED_WAIT` 秒；結論快取 `_FEED_TTL` 秒（每次重算是一個 R2 GET）。細節（哪幾條成立、那台的服務清單）在
`GET /api/admin/ops/remote-hosts`（登入＋`ops.read`），與這裡共用同一份快取（`web/health_probes.py` 的 `feed_reading`，
兩個常數也在那裡）。
消費端是 `scripts/check_feed_health.sh`（接 P5 instance `report-mark-feed-incident`）。

## `/readyz`：就緒探測（免認證，容器部署用）

`/healthz` 是存活探測，只回答 DB；容器部署（docs/CONTAINER_DEPLOYMENT.md）的 compose healthcheck 與負載平衡器
另外需要「可以導流量了嗎」：DB、嵌入模型（已載入或權重在本機）、profile、LLM 設定（不呼叫 LLM）四項全過才 200
`{"status": "ok"}`，否則 503 `{"status": "not_ready"}`。回應同樣只有 `status` 一鍵，哪一項沒過只進日誌；判斷在
`app/services/readiness.py`。結論快取 `_TTL` 秒（`_READY_CACHE`）。對外可達（不限本機直連），所以不比 `/healthz`
多洩漏任何東西。

## `/api/status`：給一般使用者的粗粒度系統狀態（需登入）

主平台的小燈號用。**任何登入使用者可讀**（不在免登入白名單、不限管理員），所以回應只有
`{"status": "ok"|"degraded"|"unknown", "message": 一句中文}`，刻意不含服務清單、主機名、環境、
錯誤細節——那些只在 `/api/admin/ops/*`（管理員＋`ops.read`）。判斷順序：

1. DB 探測（與 `/healthz` 共用同一份 5 秒快取）失敗 → `degraded`。
2. 問維運代理的 `list`（逾時壓到 `_STATUS_AGENT_TIMEOUT`）：代理不可用、拒絕或格式不符 → `unknown`
   （fail-open：回 200，不是錯誤；細節只進日誌）。
3. 只看 `tier = critical` 的服務：任一 `failed`／`not_found`／`idle`（核心服務都是常駐的，停著就是壞了，
   例如 Docker 重啟後停在 Exited 的 nginx）→ `degraded`；否則任一 `unknown` → `unknown`；
   其餘（`running`／`transitioning`）→ `ok`。important／supporting 層不影響使用者看到的燈號。

代理那一段的結論以 `web.ttl_cache` 快取 `_STATUS_TTL` 秒（每個使用者的每一頁都會打，不能每次都問代理；
conftest 每題前後 `reset_all()`）。狀態碼一律 200：這是資訊，不是探活。
"""
import asyncio
import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.services import host_beacon, llm_health, readiness, security_ops
from web import deps, dev_mode, health_probes, ops_client
from web.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

router = APIRouter()

# 探測快取：免認證端點必須假設會被高頻打。TTL 內共用同一次探測結果。
_TTL = 5.0
_PROBE_TIMEOUT = 3.0
_cache: tuple[float, bool] = (0.0, False)


# /api/status：代理那一段的結論快取（key 固定）；代理逾時壓短，別讓主平台的小燈號等 20 秒。
_STATUS_TTL = 30.0
_STATUS_AGENT_TIMEOUT = 3.0
_STATUS_CACHE = TTLCache(ttl=_STATUS_TTL, max_entries=1, name="api_status_ops")
_STATUS_MESSAGES = {
    "ok": "系統運作正常",
    "degraded": "部分核心服務異常，檢索或問答可能暫時受影響",
    "unknown": "暫時無法取得完整的系統狀態",
}
_DB_DEGRADED_MESSAGE = "資料庫連線異常，檢索或問答可能暫時無法使用"
# 核心服務停著（idle）也算壞：catalog 的 critical 層都是常駐服務。
_CRITICAL_BAD = frozenset({"failed", "not_found", "idle"})
# /healthz/security：結論快取（key 固定）與整個判斷的時限（探針的 curl 逾時是 10 秒）。
_SECURITY_TTL = 30.0
_SECURITY_WAIT = 8.0
_SECURITY_CACHE = TTLCache(ttl=_SECURITY_TTL, max_entries=1, name="healthz_security")
# /readyz：結論快取（key 固定），與 /healthz 的 DB 探測同一個 TTL。
_READY_CACHE = TTLCache(ttl=_TTL, max_entries=1, name="readyz")


async def _probe_db() -> bool:
    """`SELECT 1` 探測；任何例外或逾時皆視為不健康（不外洩原因）。"""
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            async with deps.SessionFactory() as session:
                await session.execute(text("SELECT 1"))
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        # 細節只進日誌,不進回應——這是對外免認證端點
        logger.warning("healthz DB 探測失敗", exc_info=True)
        return False


async def _db_ok() -> bool:
    """DB 探測結果（`_TTL` 秒快取）；`/healthz` 與 `/api/status` 共用。"""
    global _cache
    now = time.monotonic()
    ts, ok = _cache
    if now - ts >= _TTL:
        ok = await _probe_db()
        _cache = (now, ok)
    return ok


async def _critical_services_state() -> str:
    """問維運代理、只看 critical 層，回 ok／degraded／unknown。永不拋例外（fail-open）。"""
    cached = _STATUS_CACHE.get("critical")
    if cached is not None:
        return cached
    state = "unknown"
    try:
        client = ops_client.default_client()
        client.timeout = min(client.timeout, _STATUS_AGENT_TIMEOUT)
        result = await client.request("list")
        summaries = [
            item.get("summary") for item in result.get("items", [])
            if isinstance(item, dict) and item.get("tier") == "critical"
        ]
        if any(s in _CRITICAL_BAD for s in summaries):
            state = "degraded"
        elif summaries and all(s in ("running", "transitioning") for s in summaries):
            state = "ok"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # 代理不可用、拒絕、格式不符：都只是「不知道」，細節只進日誌
        logger.info("/api/status 取不到維運代理狀態：%s", exc)
    _STATUS_CACHE.put("critical", state)
    return state


async def _security_state() -> str:
    """安全事件的狀態字串（`security_ops.HEALTH_STATES`）。永不拋例外：逾時或任何失敗都是 unknown。"""
    cached = _SECURITY_CACHE.get("state")
    if cached is not None:
        return cached
    try:
        async with asyncio.timeout(_SECURITY_WAIT):
            await security_ops.flush_tallies(deps.accounts)
            ev = await security_ops.evaluate_alerts(deps.accounts.verify_audit_chain)
        state = ev.state
        if ev.triggered:
            # 只有計數與門檻（沒有 IP、帳號）：P5 的通知只說「哪一條」，細節到安全頁看。
            logger.warning(
                "安全告警 state=%s triggered=%s window=%smin login_failures=%s/%s accounts_over=%s "
                "elevate_failures=%s/%s audit_chain=%s",
                state, ",".join(ev.triggered), ev.window_minutes, ev.login_failures, ev.login_failure_threshold,
                len(ev.accounts_over), ev.elevate_failures, ev.elevate_failure_threshold, ev.audit_chain.state,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("healthz 安全狀態判斷失敗或逾時（視為 unknown）", exc_info=True)
        state = security_ops.STATE_UNKNOWN
    _SECURITY_CACHE.put("state", state)
    return state


@router.get("/healthz")
async def healthz() -> JSONResponse:
    """存活探測。健康 200 `{"status":"ok"}`；DB 不可用 503 `{"status":"degraded"}`。"""
    if await _db_ok():
        return JSONResponse({"status": "ok"})
    return JSONResponse({"status": "degraded"}, status_code=503)


@router.get("/readyz")
async def readyz() -> JSONResponse:
    """就緒探測（免認證）。就緒 200 `{"status":"ok"}`；任一項不過 503 `{"status":"not_ready"}`。

    四項判斷與理由在 `app/services/readiness.py`；哪一項不過只進日誌，回應只有 `status` 一鍵。
    """
    failed = _READY_CACHE.get("failed")
    if failed is None:
        failed = tuple(await readiness.failed_checks(_db_ok))
        _READY_CACHE.put("failed", failed)
        if failed:
            logger.warning("readyz 未就緒：%s", "、".join(failed))
    if failed:
        return JSONResponse({"status": "not_ready"}, status_code=503)
    return JSONResponse({"status": "ok"})


@router.get("/healthz/storage")
async def healthz_storage(request: Request) -> JSONResponse:
    """物件儲存（R2）可達性。**只回答本機直連的請求**，其餘一律 404。

    回 `{"storage": "disabled"|"unknown"|"ok"|"degraded"}`；只有 degraded 回 503。
    由 `scripts/check_web_health.sh` 消費（退出碼 6）。設計理由見模組 docstring。
    """
    if not dev_mode.is_direct_loopback(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    state = await health_probes.storage_state()
    return JSONResponse({"storage": state}, status_code=503 if state == "degraded" else 200)


@router.get("/healthz/llm")
async def healthz_llm(request: Request) -> JSONResponse:
    """LLM 帳號可用性。**只回答本機直連的請求**，其餘一律 404。

    回 `{"llm": state}`（詞彙見 `app/services/llm_health.py`）；exhausted／auth_failed／unreachable／
    indeterminate／misconfigured（問答主答解析到白名單外名稱）回 503。由 `scripts/check_web_health.sh`
    消費（503 為退出碼 8）。
    """
    if not dev_mode.is_direct_loopback(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    state, status = await llm_health.report()
    return JSONResponse({"llm": state}, status_code=status)


@router.get("/healthz/security")
async def healthz_security(request: Request) -> JSONResponse:
    """安全事件的狀態。**只回答本機直連的請求**，其餘一律 404。

    回 `{"security": state}`；告警狀態（`security_ops.ALERT_STATES`）回 503，ok／unknown 回 200。
    由 `scripts/check_security_health.sh` 消費（audit_chain_broken 為退出碼 1、其餘告警為 2、判不出來為 3）。
    """
    if not dev_mode.is_direct_loopback(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    state = await _security_state()
    return JSONResponse({"security": state}, status_code=503 if state in security_ops.ALERT_STATES else 200)


@router.get("/healthz/feed")
async def healthz_feed(request: Request) -> JSONResponse:
    """新檔來源主機的信標狀態。**只回答本機直連的請求**，其餘一律 404。

    回 `{"feed": state}`；告警狀態（`host_beacon.ALERT_STATES`）回 503，ok／disabled／unknown 回 200。
    由 `scripts/check_feed_health.sh` 消費（missing／stale 為退出碼 1、其餘告警為 2、判不出來為 3、disabled 為 4）。
    """
    if not dev_mode.is_direct_loopback(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    reading = await health_probes.feed_reading()
    return JSONResponse({"feed": reading.state}, status_code=503 if reading.state in host_beacon.ALERT_STATES else 200)


@router.get("/api/status")
async def system_status() -> JSONResponse:
    """一般使用者看的粗粒度系統狀態（需登入）。只回 `{status, message}`；規則見模組 docstring。"""
    if not await _db_ok():
        status, message = "degraded", _DB_DEGRADED_MESSAGE
    else:
        status = await _critical_services_state()
        message = _STATUS_MESSAGES[status]
    return JSONResponse({"status": status, "message": message}, headers={"Cache-Control": "no-store"})
