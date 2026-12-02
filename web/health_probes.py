# web/health_probes.py
"""物件儲存與來源主機信標的探測狀態：`/healthz/storage`、`/healthz/feed` 與管理端點共用的那兩段。

端點與「為什麼各自另開一支」在 `web/routers/health.py`；這裡放的是不只一支 router 要讀的探測結論：

- 物件儲存：`storage_state()`（`/healthz/storage`，過期就重探）與 `storage_snapshot()`
  （`/api/admin/diagnostics`，只讀上一次的結論、不觸發探測）。
- 來源主機信標：`feed_reading()`（`/healthz/feed` 與 `/api/admin/ops/remote-hosts` 共用同一份快取）。

放在 router 之外是因為 router 之間不互相 import（`tests/test_router_imports.py` 守）。探測結論是行程內狀態
（`_storage`、`_FEED_CACHE`），測試的 patch 點是本模組物件。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import NamedTuple

from app.config import get_settings
from app.services import host_beacon
from app.services.object_storage import get_object_storage
from web.ttl_cache import TTLCache

logger = logging.getLogger(__name__)


class _StorageState(NamedTuple):
    state: str  # unknown（尚無完成的探測）｜ok｜degraded
    consecutive_failures: int
    expires_at: float


_STORAGE_OK_TTL = 300.0
_STORAGE_FAIL_TTL = 60.0
_STORAGE_FAILS_TO_DEGRADE = 2
_STORAGE_WAIT = 4.0
_STORAGE_INITIAL = _StorageState("unknown", 0, 0.0)
# /healthz/feed：結論快取（key 固定）與 R2 讀取的時限（探針的 curl 逾時是 10 秒）。
_FEED_TTL = 60.0
_FEED_WAIT = 8.0
_FEED_CACHE = TTLCache(ttl=_FEED_TTL, max_entries=1, name="healthz_feed")
_storage: _StorageState = _STORAGE_INITIAL
_storage_task: asyncio.Task | None = None


async def feed_reading() -> host_beacon.Reading:
    """監看中的主機信標的判讀（`_FEED_TTL` 秒快取）；`/healthz/feed` 與 `/api/admin/ops/remote-hosts` 共用。

    永不拋例外：沒設定是 disabled，逾時或任何失敗都是 unknown。讀取跑在執行緒裡、取消不了（boto 的連線逾時是
    5 秒、還會重試）；等不到就回 unknown 並照樣快取，下一次重試最快在 `_FEED_TTL` 秒後——不會每個請求堆一條執行緒。
    """
    cached = _FEED_CACHE.get("reading")
    if cached is not None:
        return cached
    settings = get_settings()
    name = settings.host_beacon_watch
    if not name:
        return host_beacon.Reading(name="", state=host_beacon.STATE_DISABLED)
    try:
        reading = await asyncio.wait_for(
            asyncio.to_thread(
                host_beacon.read, get_object_storage(), name,
                stale_minutes=settings.host_beacon_stale_minutes,
                feed_stale_hours=settings.host_beacon_feed_stale_hours,
            ),
            timeout=_FEED_WAIT,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        reading = host_beacon.Reading(name=name, state=host_beacon.STATE_UNKNOWN, error="R2 讀取逾時")
    except Exception:
        logger.warning("healthz 主機信標判讀失敗（視為 unknown）", exc_info=True)
        reading = host_beacon.Reading(name=name, state=host_beacon.STATE_UNKNOWN, error="判讀失敗，見 web 日誌")
    if reading.state in host_beacon.ALERT_STATES:
        logger.warning("來源主機信標告警 name=%s state=%s reasons=%s age=%ss", name, reading.state,
                       ",".join(reading.reasons), reading.age_seconds)
    elif reading.error:
        logger.info("來源主機信標判不出來 name=%s：%s", name, reading.error)
    _FEED_CACHE.put("reading", reading)
    return reading


async def _refresh_storage() -> None:
    """跑一次物件儲存探測並更新 `_storage`。永不拋例外（它是 fire-and-forget 的 task）。"""
    global _storage
    try:
        await asyncio.to_thread(get_object_storage().ping)
        _storage = _StorageState("ok", 0, time.monotonic() + _STORAGE_OK_TTL)
    except asyncio.CancelledError:
        raise
    except Exception:
        fails = _storage.consecutive_failures + 1
        # 細節只進日誌。單次失敗不翻成 degraded（boto 自己已重試 3 次，但一次網路抖動
        # 不該開一個事件）；連續兩次才算，且失敗後縮短重探間隔，讓第二次很快到。
        logger.warning("healthz 物件儲存探測失敗（連續第 %d 次）", fails, exc_info=True)
        state = "degraded" if fails >= _STORAGE_FAILS_TO_DEGRADE else _storage.state
        _storage = _StorageState(state, fails, time.monotonic() + _STORAGE_FAIL_TTL)


async def storage_state() -> str:
    """目前的物件儲存狀態；過期就在背景重探，最多等 `_STORAGE_WAIT` 秒。

    探測跑在執行緒裡、取消不了（boto 的連線逾時是 5 秒、還會重試），所以不直接 await：
    shield 住 task、等不到就回上一次的結論，task 跑完自己會更新。這支端點的呼叫端是
    本機探針，它的 curl 逾時只有 5 秒。
    """
    global _storage_task
    if not get_object_storage().enabled:
        return "disabled"
    if time.monotonic() >= _storage.expires_at:
        if _storage_task is None or _storage_task.done():
            _storage_task = asyncio.create_task(_refresh_storage(), name="healthz-storage-probe")
        try:
            await asyncio.wait_for(asyncio.shield(_storage_task), timeout=_STORAGE_WAIT)
        except asyncio.TimeoutError:
            pass
    return _storage.state


def storage_snapshot() -> dict:
    """物件儲存探測的**被動**讀取（給 `/api/admin/diagnostics`）：只讀上一次的結論，不觸發探測。

    每次探測是一個計費的 R2 list 操作，診斷頁不得多打。`last_probe_age_s` 由到期時刻反推
    （成功快取 `_STORAGE_OK_TTL`、失敗 `_STORAGE_FAIL_TTL`）；從未探測過為 None。
    """
    if not get_object_storage().enabled:
        return {"state": "disabled", "consecutive_failures": 0, "last_probe_age_s": None, "last_probe_ok": None}
    snap = _storage
    if snap.expires_at <= 0:
        return {"state": snap.state, "consecutive_failures": 0, "last_probe_age_s": None, "last_probe_ok": None}
    ttl = _STORAGE_FAIL_TTL if snap.consecutive_failures else _STORAGE_OK_TTL
    age = max(0.0, time.monotonic() - (snap.expires_at - ttl))
    return {
        "state": snap.state,
        "consecutive_failures": snap.consecutive_failures,
        "last_probe_age_s": round(age, 1),
        "last_probe_ok": snap.consecutive_failures == 0,
    }
