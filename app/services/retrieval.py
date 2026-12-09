"""混合檢索：dense（BGE-M3 cosine）+ 字面（pg_trgm LIKE）雙路召回與融合排序。

融合策略：tier 硬性分層 + 加分後的分數排序——
  tier 2：片段正規化後包含完整查詢片語（如 "ai伺服器"）        bonus 0.25
  tier 1：包含全部查詢詞（≥2 詞，如同時含 "ai" 與 "伺服器"）   bonus 0.15
  tier 0：其他                                                bonus 0.05 × 覆蓋率
  fused = min(0.999, dense_sim + bonus)；排序鍵 = (tier, fused) DESC。
tier 是硬保證：字面全中永遠排在純語意命中之前，不靠 bonus 大小賭。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.entitlement import Entitlement
from app.services.store import (
    pick_title_lead_term,
    search_chunks_lexical,
    search_chunks_meta,
)
from app.services.textnorm import norm_for_match

logger = logging.getLogger(__name__)

W_PHRASE = 0.25
W_ALL = 0.15
W_PARTIAL = 0.05
# 問答/研報共用的 tier 契約：hybrid_search 產出、select_reports 門檻消費
# （TIER_ALL_TERMS 以上＝字面命中一律放行）。與搜尋頁 BAND_WIDTH 無關，禁止合流。
TIER_SEMANTIC = 0
TIER_ALL_TERMS = 1
TIER_PHRASE = 2
DENSE_SCAN_MIN = 120
LEX_LIMIT = 200
LEX_CAP = 2000

# 連續英數段 / 連續 CJK 段（已 NFKC 正規化，全形字母會先轉半形）
_RE_RUN = re.compile(r"[a-z0-9]+|[㐀-䶿一-鿿]+")
_LIKE_ESC = str.maketrans({"%": r"\%", "_": r"\_", "\\": r"\\"})


def extract_terms(q: str) -> tuple[str, list[str]]:
    """查詢 → (正規化片語, 查詢詞列表)。

    "AI伺服器" / "AI 伺服器" / "ＡＩ伺服器" → ("ai伺服器", ["ai", "伺服器"])
    """
    phrase = norm_for_match(q)
    terms = list(dict.fromkeys(_RE_RUN.findall(phrase)))
    return phrase, terms


# 純中文重探的候選詞長度範圍。2 起跳＝多數台股標的名的最短長度；6 封頂＝再長就
# 不是名字而是句子片段，重探必然落空。
# 「沒觸發重探」與「觸發了但挑不出詞」在遙測上必須分得出來，故用哨兵而非 None。
_UNSET = object()

_CJK_AFFIX_MIN = 2
_CJK_AFFIX_MAX = 6
# 只有「明顯比名字長」的純中文詞才需要重探：長度 4 以下的詞（「兆勁」「台積電」）
# 本來就已經是可用的查詢詞，落空代表語料真的沒有，再切一次只會製造雜訊。
_CJK_RUN_MIN = 4


def _is_cjk_run(t: str) -> bool:
    return bool(t) and all("\u3400" <= c <= "\u9fff" for c in t)


def cjk_affix_candidates(terms: list[str]) -> list[str]:
    """純中文查詢詞 → 前後綴候選（依長度由短到長，前綴先於後綴）。

    **這是為了補上「中文不斷詞」這個缺口。** `_RE_RUN` 只在英數↔CJK 交界切開，所以
    一整串中文會變成單一查詢詞：「分析兆勁」送進字面路就是
    `content_norm LIKE '%分析兆勁%'`，語料裡當然沒有，**字面召回於是整條失效、只剩
    dense 一路**（2026-08-21 實測：查「分析兆勁」0 個 chunk 命中，查「兆勁」30 個，
    正確那篇 tier 2、fused 0.86 排第一）。中文問句把動詞或助詞黏在標的名旁邊是常態，
    加空格也繞不過去——`norm_for_match` 會把 CJK 之間的空白吃掉。

    切法刻意只取**前後綴**而非全部子字串：中文問句的主語幾乎都在句首（「勝一的獲利
    表現怎麼樣」）或緊接在一個框架動詞之後（「分析兆勁」），兩端各取幾個長度就涵蓋得到，
    候選數也才維持在個位數。挑哪一個由 `store.pick_title_lead_term` 依語料標題決定，
    這裡只負責產生候選、不做任何判斷。
    """
    out: list[str] = []
    for t in terms:
        if not _is_cjk_run(t) or len(t) < _CJK_RUN_MIN:
            continue
        for n in range(_CJK_AFFIX_MIN, min(_CJK_AFFIX_MAX, len(t) - 1) + 1):
            out.append(t[:n])
            out.append(t[len(t) - n:])
    return list(dict.fromkeys(out))


def classify_match(phrase: str, terms: list[str], content: str) -> tuple[int, float]:
    """content 相對 (phrase, terms) 的字面命中分層與融合加成 → (tier, bonus)。

    hybrid_search 逐候選呼叫。
    """
    nc = norm_for_match(content)
    hit_phrase = bool(phrase) and phrase in nc
    coverage = (sum(t in nc for t in terms) / len(terms)) if terms else 0.0
    if hit_phrase:
        return TIER_PHRASE, W_PHRASE
    if coverage == 1.0 and len(terms) >= 2:
        return TIER_ALL_TERMS, W_ALL
    return TIER_SEMANTIC, W_PARTIAL * coverage


def _score_rows(rows: list, phrase, terms) -> tuple[list[tuple[int, float, tuple]], int]:
    """去重＋融合計分（純 CPU、不碰 session）；回 (未排序的 scored, 跳過的 NULL 向量列數)。"""
    seen: set[str] = set()
    scored: list[tuple[int, float, tuple]] = []
    skipped_null_distance = 0
    for row in rows:
        chunk_id = row.chunk_id
        if chunk_id in seen:
            continue
        seen.add(chunk_id)
        if row.distance is None:
            # 縱深防禦第二層。`embedding` 允許 NULL，而 `NULL <=> vector` 回 NULL ⇒
            # 下面那行 `float(None)` 會 TypeError ⇒ **整個查詢 500**。第一層是兩條
            # SQL 的 `embedding IS NOT NULL`（store.py），這裡接住任何繞過它的路徑
            # （新查詢、手改 SQL、未來的 UNION 分支）。
            # 刻意「跳過並記數」而非拋例外：少一列候選是可接受的降級，整頁 500 不是。
            # 但**必須留下訊號**——靜默跳過會讓「ingest 中途被砍」變成永遠查不出的
            # 召回缺口。計數走 stats（進 qa_log）與 logger 各一份。
            skipped_null_distance += 1
            continue
        dense_sim = 1.0 - float(row.distance)
        tier, bonus = classify_match(phrase, terms, row.content)
        fused = min(0.999, round(dense_sim + bonus, 4))
        scored.append((tier, fused, row))
    return scored, skipped_null_distance


async def hybrid_search(
    session: AsyncSession,
    q: str,
    query_embedding: list[float],
    *,
    k: int = 10,
    market: Optional[str] = None,
    instrument_type: Optional[str] = None,
    relates_stock: Optional[bool] = None,
    relates_futures: Optional[bool] = None,
    report_type: Optional[str] = None,
    dense_scan: Optional[int] = None,
    lex_limit: Optional[int] = None,
    lex_cap: Optional[int] = None,
    lex_per_report: bool = False,
    lex_unlimited: bool = False,
    stats: dict | None = None,
    entitlement: Entitlement | None = None,
) -> list[tuple[int, float, tuple]]:
    """雙路召回 + 去重 + 融合排序。

    回傳 [(tier, fused_score, row), ...]，依 (tier, fused) 由高到低排序。
    row 結構同 store._meta_columns + distance（首欄 chunk_id）。

    `stats` 給定時填入字面路的召回遙測（`lex_hits`／`lex_cap`／`lex_truncated`）與
    兩路的分段耗時（`dense_ms`／`lex_ms`，毫秒；字面路未執行時 `lex_ms` 為 0）。
    **刻意用「傳入的 dict 由本函式填寫」而不是多回一個值**：hybrid_search 的回傳型別
    被四個生產呼叫端與數十個測試 fake 依賴，改成 tuple 會讓每個 fake 都得跟著改（本
    專案已有三次「fake 簽章漂移 → TypeError 被吞 → 靜默走錯路徑」的紀錄）。遙測是可
    選的旁路資訊，不該讓主契約為它變形。

    `entitlement`（API 用戶端的研報 allowlist）原樣交給 dense 與字面兩路（含純中文重探
    那一次），由 store 拼進各自的 WHERE：過濾必須在 SQL 內，事後在 Python 過濾會讓
    `scan`／`cap` 名額被不可見的研報吃掉。`None`＝不限，送出的 SQL 與現況逐字相同。
    重探挑詞的 `pick_title_lead_term` 只回一個詞、不回研報，刻意不帶 entitlement。
    """
    phrase, terms = extract_terms(q)
    filters = dict(
        market=market,
        instrument_type=instrument_type,
        relates_stock=relates_stock,
        relates_futures=relates_futures,
        report_type=report_type,
        entitlement=entitlement,
    )
    scan = dense_scan if dense_scan is not None else max(DENSE_SCAN_MIN, k * 8)
    _t = time.monotonic()
    dense_rows = await search_chunks_meta(session, query_embedding, scan=scan, **filters)
    dense_ms = int((time.monotonic() - _t) * 1000)
    lex_rows = []
    lex_hits = 0
    # 0 而非 None：字面路未執行時 log 會印 `lex_ms=0`，與「遙測沒填」可區分。
    lex_ms = 0
    cap = lex_cap if lex_cap is not None else LEX_CAP
    lex_row_limit = None if lex_unlimited else (
        lex_limit if lex_limit is not None else LEX_LIMIT
    )
    lex_fallback: str | None | object = _UNSET
    if terms:
        patterns = ["%" + t.translate(_LIKE_ESC) + "%" for t in terms]
        _t = time.monotonic()
        lex_rows, lex_hits = await search_chunks_lexical(
            session,
            query_embedding,
            patterns,
            limit=lex_row_limit,
            cap=cap,
            per_report=lex_per_report,
            **filters,
        )
        lex_ms = int((time.monotonic() - _t) * 1000)

    # 純中文重探：字面路完全落空、且查詢詞是一整串中文時，改用語料標題挑出來的
    # 標的名再探一次（見 cjk_affix_candidates / store.pick_title_lead_term）。
    #
    # **只在 lex_rows 為空時才跑**——有命中就代表原查詢詞本來就有用，重探只會加雜訊。
    # 挑中之後 `phrase`／`terms` 一併換成那個詞：原本的整串片語既然一個 chunk 都沒
    # 命中，拿它算 tier 對每一列都是 0，換掉不損失任何東西，卻能讓真正提到該標的的
    # chunk 升到 TIER_PHRASE——**只補召回不補排序等於沒補**，撈回來的列會跟雜訊同層。
    if terms and not lex_rows:
        candidates = cjk_affix_candidates(terms)
        if candidates:
            _t = time.monotonic()
            picked = await pick_title_lead_term(session, candidates)
            if picked:
                lex_rows, lex_hits = await search_chunks_lexical(
                    session,
                    query_embedding,
                    ["%" + picked.translate(_LIKE_ESC) + "%"],
                    limit=lex_row_limit,
                    cap=cap,
                    per_report=lex_per_report,
                    **filters,
                )
                phrase, terms = picked, [picked]
            lex_ms += int((time.monotonic() - _t) * 1000)
            lex_fallback = picked
    if stats is not None:
        stats["lex_hits"] = lex_hits
        stats["lex_cap"] = cap
        stats["dense_ms"] = dense_ms
        stats["lex_ms"] = lex_ms
        # 重探用了哪個詞（None＝沒挑到、缺鍵＝沒觸發重探）。三態刻意可分辨：
        # 「沒觸發」與「觸發但語料標題挑不出詞」的處置完全不同。
        if lex_fallback is not _UNSET:
            stats["lex_fallback_term"] = lex_fallback
        # >= 而非 ==：cap 是 SQL LIMIT，理論上不會超過，但用 >= 讓「cap 改小後拿到舊
        # 計數」這類意外落在保守側（寧可誤報截斷，不可漏報）。
        stats["lex_truncated"] = bool(terms) and lex_hits >= cap

    # 逐列正規化＋比對是純 CPU（檢索分頁一次上千列、數十毫秒），web 是單一 worker：
    # 丟到執行緒，不卡其他請求的 SSE 串流。輸入輸出與原本逐字相同。
    scored, skipped_null_distance = await asyncio.to_thread(
        _score_rows, list(lex_rows) + list(dense_rows), phrase, terms
    )

    if skipped_null_distance:
        logger.warning(
            "檢索跳過 %s 列 embedding IS NULL 的 chunk——ingest 不完整，"
            "請跑 `make db-audit` 確認範圍",
            skipped_null_distance,
        )
    if stats is not None:
        stats["null_embedding_skipped"] = skipped_null_distance

    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
    return scored


BAND_WIDTH = 0.05
# 檢索分頁專用召回深度（與問答路徑的 k*8 脫鉤；見 hybrid_search 選用參數）
DENSE_SCAN_SEARCH = 600
LEX_LIMIT_SEARCH = 1000
LEX_CAP_SEARCH = 8000


@dataclass
class RankedReport:
    """一篇報告的聚合結果：代表性 tier/分數取最佳 chunk，passages 依 chunk 順序累積。"""

    report_id: str
    tier: int
    best_score: float
    report_date: object  # datetime.date | None
    meta_row: tuple
    passages: list = field(default_factory=list)  # list[tuple[float, tuple]]
    match_count: int = 0


def _date_ordinal(d) -> int:
    """日期 → 序數；None → 0（在反向排序中最小，故殿後）。"""
    return d.toordinal() if d is not None else 0


def rank_reports(scored, *, sort: str = "relevance") -> list[RankedReport]:
    """把 (tier, fused, row) chunk 清單分組成報告並排序。

    scored 已依 (tier, fused) 由高到低排序，故每篇首見 chunk 即其最佳 tier/分數。
    - relevance：(tier, band, 日期, fused) 由高到低——相關度分層內最新優先（band=0.05）。
    - date_desc：全召回報告依日期新→舊（None 殿後）。
    - date_asc：全召回報告依日期舊→新（None 殿後）。
    report_id 作為最終 tiebreak，確保分頁切片穩定、不跨頁重複。
    """
    groups: dict[str, RankedReport] = {}
    for tier, fused, row in scored:
        rid = row.report_id
        g = groups.get(rid)
        if g is None:
            g = RankedReport(
                report_id=rid,
                tier=tier,
                best_score=fused,
                report_date=row.report_date,
                meta_row=row,
            )
            groups[rid] = g
        g.match_count += 1
        g.passages.append((fused, row))

    reports = list(groups.values())
    if sort == "date_desc":
        reports.sort(
            key=lambda g: (_date_ordinal(g.report_date), g.best_score, g.report_id),
            reverse=True,
        )
    elif sort == "date_asc":
        reports.sort(
            key=lambda g: (
                g.report_date is None,  # False(0) 在前、None(True=1) 殿後
                _date_ordinal(g.report_date),
                -g.best_score,
                g.report_id,
            )
        )
    else:  # relevance：相關度分層內最新優先
        reports.sort(
            key=lambda g: (
                g.tier,
                int(g.best_score / BAND_WIDTH + 1e-9),  # +eps 避開浮點邊界誤判
                _date_ordinal(g.report_date),
                g.best_score,
                g.report_id,
            ),
            reverse=True,
        )
    return reports
