# web/routers/radar.py
"""觀點雷達 API：選標的目錄、跨標的最新評等變動、個股總覽、事件時間軸、單券商歷程。

從 web/server.py 拆出（第三步）。路由都是純讀取、零 LLM，依賴的服務函式
（SessionFactory、fetch_*、list_radar_instruments）一律走 web.deps，故測試 patch
web.deps.X 即可涵蓋本模組——不需改測試。純 builder（build_*）與 schema 由來源
模組直接匯入（不經 mock）。
"""
import logging
import time
from collections import Counter

from fastapi import APIRouter, HTTPException, Query

from app.config import get_settings
from app.profile import get_profile
from app.services.radar import (
    build_broker_history,
    build_events_page,
    build_instrument_slim,
    build_overview,
    build_rating_changes,
)
from app.services.radar.scale import rating_bucket
from app.services.radar.schemas import (
    ApiErrorResponse,
    BrokerHistoryResponse,
    CatalogSort,
    Market,
    RadarEventsResponse,
    RadarInstrumentItem,
    RadarInstrumentsResponse,
    RadarOverviewResponse,
    RatingChangesResponse,
    StanceFilter,
    Window,
)
from web import deps
from web.market_scope import check_market_filter
from web.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

router = APIRouter()


# 目錄回應快取：key 是整組查詢參數，值是組好的回應物件（pydantic model，唯讀使用）。
# 快取整份回應而不是個別查詢，是因為最貴的那條路徑（帶 stance：全量取回＋全部算共識）
# 貴在 Python 端的聚合，只快取 SQL 結果省不到它。理由與數字見 app/config.py。
# 256 格：使用者在搜尋框逐字輸入時每個前綴各佔一格，上限讓它不會無止境長大。
_CATALOG_CACHE = TTLCache(
    ttl=get_settings().radar_catalog_cache_ttl, max_entries=256, name="radar_catalog"
)
# 市場 facets 只隨 q 變，而目錄回應的鍵還含市場、排序與分頁：同一個 q 換市場或翻頁時
# 回應快取撲空，facets 卻是同一份。另存一格，省掉那次重跑的三層聚合（同一個 TTL）。
_FACETS_CACHE = TTLCache(
    ttl=get_settings().radar_catalog_cache_ttl, max_entries=256, name="radar_catalog_facets"
)
# 最新評等變動：每次要對整張 report_signal 開一次 window（devdb 一萬三千列約 60 ms），而研報庫
# 首頁是預設落地頁。資料與目錄同一個更新頻率，所以共用同一個 TTL 旋鈕；鍵只有 limit。
_RATING_CHANGES_CACHE = TTLCache(
    ttl=get_settings().radar_catalog_cache_ttl, max_entries=20, name="radar_rating_changes"
)


def _stance_of(consensus) -> str | None:
    """精簡共識 → 立場三桶；無共識（尚未擷取／窗期空）→ None。"""
    if consensus is None:
        return None
    return rating_bucket(consensus.stance.rating)


@router.get("/api/radar/instruments", response_model=RadarInstrumentsResponse)
async def radar_instruments(
    market: Market | None = Query(None, max_length=16),
    q: str | None = Query(None, max_length=64),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    sort: CatalogSort = Query("latest"),
    stance: StanceFilter | None = Query(None),
    with_consensus: bool = Query(True),
):
    """觀點雷達「選標的」目錄：有可展示訊號的標的清單（獨立頁選單資料源）。

    with_consensus=True（預設）時，當頁每檔附精簡共識預覽（立場/分佈/淨變動/目標價），
    以單次批次查詢計算，避免逐檔 N+1。

    **兩條取數路徑，差別只在 stance 有沒有帶**：

    - 無 stance（常態）：SQL 直接分頁，另跑一次 facets 聚合。當頁才算共識。
    - 有 stance：立場是 `build_instrument_slim()` 的中位數，SQL 算不出來。要讓「偏多」
      這個篩選跨分頁正確（第 2 頁不能出現第 1 頁該被濾掉的東西），只能先取回全部符合
      q 的列、對**全部**算共識、篩完之後才在 Python 分頁。市場條件也一併移到 Python，
      否則 facets 會變成「已經被市場濾過的市場筆數」＝恆等於當前市場。

    兩條路徑回同一個形狀；`with_consensus=false` 與 stance 併用時，stance 仍會強制算共識
    （不算就沒有東西可篩），這是刻意的——回一份沒被篩過的清單比多算一次更糟。
    """
    check_market_filter(market)
    t0 = time.monotonic()
    cache_key = (market, q, limit, offset, sort, stance, with_consensus)
    cached = _CATALOG_CACHE.get(cache_key)
    if cached is not None:
        logger.info(
            "radar instruments total=%d q=%s market=%s sort=%s stance=%s consensus=%s cache=hit elapsed_ms=%.1f",
            cached.total, q, market, sort, stance, with_consensus, (time.monotonic() - t0) * 1000,
        )
        return cached
    async with deps.SessionFactory() as session:
        if stance is None:
            page = await deps.list_radar_instruments(
                session, market=market, q=q, limit=limit, offset=offset, sort=sort
            )
            facets = _FACETS_CACHE.get(q)
            if facets is None:
                facets = await deps.fetch_catalog_facets(session, q=q)
                _FACETS_CACHE.put(q, facets)
            rows = page.items
            total = page.total
            latest_overall = page.latest_report_date
            signals_by_key: dict[tuple[str, str], list] = {}
            if with_consensus and rows:
                keys = [(r.market, r.instrument_code) for r in rows]
                signals_by_key = await deps.fetch_signals_for_instruments(session, keys)
            consensus_by_key = {
                key: build_instrument_slim(sigs) for key, sigs in signals_by_key.items()
            }
        else:
            page = await deps.list_radar_instruments(
                session, market=None, q=q, limit=None, offset=0, sort=sort
            )
            all_rows = page.items
            signals_by_key = (
                await deps.fetch_signals_for_instruments(
                    session, [(r.market, r.instrument_code) for r in all_rows]
                )
                if all_rows
                else {}
            )
            consensus_by_key = {
                key: build_instrument_slim(sigs) for key, sigs in signals_by_key.items()
            }
            kept = [
                r
                for r in all_rows
                if _stance_of(consensus_by_key.get((r.market, r.instrument_code))) == stance
            ]
            facets = Counter(r.market for r in kept)
            if market:
                kept = [r for r in kept if r.market == market]
            total = len(kept)
            dates = [r.latest_report_date for r in kept if r.latest_report_date]
            latest_overall = max(dates) if dates else None
            rows = kept[offset : offset + limit]
    items = [
        RadarInstrumentItem(
            market=r.market,
            market_display=get_profile().markets.display_names.get(r.market),
            instrument_code=r.instrument_code,
            instrument_name=r.instrument_name,
            broker_count=r.broker_count,
            report_count=r.report_count,
            latest_report_date=r.latest_report_date.isoformat() if r.latest_report_date else None,
            coverage_state=r.coverage_state,
            consensus=consensus_by_key.get((r.market, r.instrument_code)),
        )
        for r in rows
    ]
    logger.info(
        "radar instruments total=%d q=%s market=%s sort=%s stance=%s consensus=%s cache=miss elapsed_ms=%.1f",
        total, q, market, sort, stance, with_consensus, (time.monotonic() - t0) * 1000,
    )
    next_offset = offset + len(items)
    has_more = next_offset < total
    response = RadarInstrumentsResponse(
        total=total,
        limit=limit,
        offset=offset,
        has_more=has_more,
        next_offset=next_offset if has_more else None,
        items=items,
        facets=dict(facets),
        latest_report_date=latest_overall.isoformat() if latest_overall else None,
    )
    _CATALOG_CACHE.put(cache_key, response)
    return response


@router.get("/api/radar/rating-changes", response_model=RatingChangesResponse)
async def radar_rating_changes(limit: int = Query(4, ge=1, le=20)):
    """跨標的的最新評等變動（研報庫首頁）：每筆是某券商對某標的、與它前一份訊號相比的調升或調降。

    比對語意與個股總覽的近期事件相同（見 `queries._recent_rating_changes_sql`），
    回應只有評等，不含目標價。
    """
    t0 = time.monotonic()
    cached = _RATING_CHANGES_CACHE.get(limit)
    if cached is not None:
        return cached
    async with deps.SessionFactory() as session:
        rows = await deps.fetch_recent_rating_changes(session, limit=limit)
    response = build_rating_changes(rows)
    logger.info(
        "radar rating changes limit=%d items=%d elapsed_ms=%.1f",
        limit, len(response.items), (time.monotonic() - t0) * 1000,
    )
    _RATING_CHANGES_CACHE.put(limit, response)
    return response


@router.get(
    "/api/instrument/{code:path}/radar/events",
    response_model=RadarEventsResponse,
    responses={404: {"model": ApiErrorResponse}},
)
async def instrument_radar_events(
    code: str,
    market: Market = Query(..., min_length=1, max_length=16),
    window: Window = Query("90"),
    limit: int = Query(12, ge=1, le=50),
    offset: int = Query(0, ge=0),
):
    """與總覽同源的完整近期事件，提供穩定 offset 分頁。"""
    code = code.strip()
    if not code or len(code) > 16:
        raise HTTPException(status_code=422, detail="code 非法")
    t0 = time.monotonic()
    async with deps.SessionFactory() as session:
        coverage = await deps.fetch_coverage_counts(session, market, code)
        if not coverage.has_reports:
            raise HTTPException(status_code=404, detail="instrument not found")
        signals = await deps.fetch_instrument_signals(session, market, code)
    resp = build_events_page(
        signals,
        market=market,
        code=code,
        window=window,
        limit=limit,
        offset=offset,
    )
    logger.info(
        "radar events code=%s market=%s window=%s total=%d offset=%d limit=%d elapsed_ms=%.1f",
        code, market, window, resp.total, offset, limit,
        (time.monotonic() - t0) * 1000,
    )
    return resp


@router.get("/api/instrument/{code:path}/radar", response_model=RadarOverviewResponse)
async def instrument_radar(
    code: str,
    market: Market = Query(..., min_length=1, max_length=16),
    window: Window = Query("90"),
):
    """跨券商總覽：共識快照 + 四維論點 + 近期事件 + 券商清單（讀取不呼叫 LLM）。"""
    code = code.strip()
    if not code or len(code) > 16:
        raise HTTPException(status_code=422, detail="code 非法")
    t0 = time.monotonic()
    async with deps.SessionFactory() as session:
        coverage = await deps.fetch_coverage_counts(session, market, code)
        # 完全無研報 → 404；有研報但尚未擷取訊號 → 200 pending_extraction 空狀態
        if not coverage.has_reports:
            raise HTTPException(status_code=404, detail="instrument not found")
        signals = await deps.fetch_instrument_signals(session, market, code)
    resp = build_overview(signals, coverage, window=window)
    logger.info(
        "radar overview code=%s market=%s window=%s signals=%d state=%s events=%d elapsed_ms=%.1f",
        code, market, window, len(signals), resp.coverage.state,
        resp.recent_events_total, (time.monotonic() - t0) * 1000,
    )
    return resp


@router.get(
    "/api/instrument/{code:path}/radar/brokers/{broker:path}",
    response_model=BrokerHistoryResponse,
    responses={404: {"model": ApiErrorResponse}},
)
async def instrument_radar_broker(
    code: str,
    broker: str,
    market: Market = Query(..., min_length=1, max_length=16),
    window: Window = Query("90"),
):
    """單券商歷程（延遲載入，展開券商列才請求）：全歷程快照 + 相鄰差異。"""
    code, broker = code.strip(), broker.strip()
    if not code or len(code) > 16 or not broker or len(broker) > 64:
        raise HTTPException(status_code=422, detail="參數非法")
    t0 = time.monotonic()
    async with deps.SessionFactory() as session:
        coverage = await deps.fetch_broker_coverage_counts(session, market, code, broker)
        if coverage.instrument_reports_available == 0:
            raise HTTPException(status_code=404, detail="instrument not found")
        if coverage.broker_reports_available == 0:
            raise HTTPException(status_code=404, detail="broker not found")
        signals = await deps.fetch_broker_signals(session, market, code, broker)
    resp = build_broker_history(
        signals, market=market, code=code, broker=broker, window=window
    )
    logger.info(
        "radar broker code=%s market=%s broker=%s window=%s snapshots=%d elapsed_ms=%.1f",
        code, market, broker, window, resp.report_count, (time.monotonic() - t0) * 1000,
    )
    return resp
