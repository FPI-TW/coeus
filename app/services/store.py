"""向量入庫：依 file_hash 去重 upsert（先刪後插），寫入報告 + 分塊向量。"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Optional, Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.doc_types import doc_type_enabled_sql, legacy_is_research
from app.services.entitlement import Entitlement
from app.services.rows import ChunkRow
from app.services.visibility import visible_report_sql


@dataclass
class ReportRow:
    file_hash: str
    file_name: str
    file_path: str
    market: Optional[str]
    # 文件類型（revision 0012）。舊欄位 is_research 不在這裡：upsert_report 由 doc_type 推得，兩欄不會分岔。
    doc_type: str
    confidence: Optional[float]
    source_object_key: Optional[str] = None
    stock_code: Optional[str] = None
    company_name: Optional[str] = None
    source: Optional[str] = None
    report_date: Optional[date] = None
    report_type: Optional[str] = None
    language: Optional[str] = None
    instrument_types: Optional[list[str]] = None
    relates_stock: Optional[bool] = None
    relates_futures: Optional[bool] = None
    stock_targets: Optional[list[str]] = None
    futures_targets: Optional[list[str]] = None
    full_text: Optional[str] = None
    # ── E1b 抽取層欄位（全部可省，舊呼叫端不動）──
    extractor: Optional[str] = None
    extraction_version: Optional[str] = None
    quality_score: Optional[float] = None
    quality_flags: Optional[dict] = None
    page_count: Optional[int] = None
    pages_failed: Optional[list[int]] = None
    needs_review: bool = False
    # metadata 側檔給了標題時直接寫入（title_source='metadata'）；標題批次只挑 title IS NULL，就不再呼叫 LLM。
    title: Optional[str] = None
    title_source: Optional[str] = None


# extraction_log.stopped_at 的封閉詞彙。**與 db/schema.sql 的 CHECK 逐字一致**
# （tests/test_extraction_log.py 釘住）；改一邊要一起改，而且 CHECK 在既有庫是 no-op，
# 得另外寫 ALTER（見 db/expected_constraints.txt 檔頭）。
STOPPED_AT = ("ingested", "skip_admin", "scanned", "not_research", "extract_error")


@dataclass
class ExtractionLogRow:
    file_hash: str
    file_name: str  # 單一檔名；同 hash 的其他檔名由 upsert 併進 file_names 陣列
    extractor: str
    extraction_version: str
    stopped_at: str
    page_count: Optional[int] = None
    pages_failed: Optional[list[int]] = None
    char_count: Optional[int] = None
    quality_score: Optional[float] = None
    quality_flags: Optional[dict] = None


# needs_review 的旗標門檻（v4）。quality_score 是加權平均，單一嚴重缺陷會被其他滿分項稀釋
# （coverage 0.3 的檔分數仍有 0.89），所以除了總分還逐項看：
# - layout_coverage：抽樣 50 份的分布 p5 0.38–0.46、p25 0.60–0.69、中位 0.72；圖多的頁面
#   覆蓋率天生偏低，門檻取在 p5 之下，標到的才是「整塊漏抽」而不是「圖多」。
# - garbled_ratio：v3 全庫 >2% 只有 27 篇，且集中在把 PUA 項目符號算成亂碼的凱基 Takeaway
#   版型；2% 是「真的有問題才過線」的位置。
REVIEW_MIN_COVERAGE = 0.30
REVIEW_MAX_GARBLED = 0.02


# 要人看的原因（封閉詞彙；前端 lib/reviewSchemas.ts 逐字鏡像）。順序即判定順序。
REVIEW_REASONS = ("pages_failed", "low_score", "low_coverage", "garbled")


def review_reasons(
    quality_score: Optional[float],
    pages_failed: Optional[Sequence[int]],
    review_min: float,
    flags: Optional[dict] = None,
    *,
    min_coverage: float = REVIEW_MIN_COVERAGE,
    max_garbled: float = REVIEW_MAX_GARBLED,
) -> list[str]:
    """這一篇為什麼要人看——`needs_review` 的判定本體，回傳成立的原因（可多個）。

    分數低於門檻、有任何頁級失敗、coverage 低於 `min_coverage`、亂碼率高於 `max_garbled`，
    都算。分數或旗標為 None（pypdf 路徑、沒 render）不算低分——沒量到不是壞。

    獨立成函式是因為「要不要看」與「為什麼要看」必須是同一份邏輯：待複核佇列要把原因列出來，
    而全庫實測被標到的研報分數多在 0.87–0.93（是 coverage 或亂碼率過線，不是分數低）——
    只顯示分數的話，使用者看到的是一排不低的分數、完全看不出為什麼要複核。
    """
    reasons: list[str] = []
    if pages_failed:
        reasons.append("pages_failed")
    if quality_score is not None and quality_score < review_min:
        reasons.append("low_score")
    if flags:
        cov = flags.get("layout_coverage")
        if isinstance(cov, (int, float)) and not isinstance(cov, bool) and cov < min_coverage:
            reasons.append("low_coverage")
        g = flags.get("garbled_ratio")
        if isinstance(g, (int, float)) and not isinstance(g, bool) and g > max_garbled:
            reasons.append("garbled")
    return reasons


def needs_review(
    quality_score: Optional[float],
    pages_failed: Optional[Sequence[int]],
    review_min: float,
    flags: Optional[dict] = None,
    *,
    min_coverage: float = REVIEW_MIN_COVERAGE,
    max_garbled: float = REVIEW_MAX_GARBLED,
) -> bool:
    """品質閘的判定：只標記不擋。任一原因成立即為 True（原因見 `review_reasons`）。"""
    return bool(
        review_reasons(
            quality_score, pages_failed, review_min, flags,
            min_coverage=min_coverage, max_garbled=max_garbled,
        )
    )


async def upsert_extraction_log(session: AsyncSession, row: ExtractionLogRow) -> None:
    """每個進過管線的 file_hash 寫一列；同 hash 再來時覆寫落點與品質欄位、**檔名累加不覆蓋**。

    呼叫端要自己 commit（多半與 research_report 同一個交易）。"""
    if row.stopped_at not in STOPPED_AT:
        raise ValueError(f"stopped_at 不在封閉詞彙內：{row.stopped_at!r}")
    await session.execute(
        text(
            """
            INSERT INTO research.extraction_log
                (file_hash, file_names, extractor, extraction_version, page_count, pages_failed,
                 char_count, quality_score, quality_flags, stopped_at, updated_at)
            VALUES
                (:file_hash, ARRAY[:file_name]::text[], :extractor, :extraction_version, :page_count,
                 CAST(:pages_failed AS int[]), :char_count, :quality_score,
                 CAST(:quality_flags AS jsonb), :stopped_at, now())
            ON CONFLICT (file_hash) DO UPDATE SET
                file_names = (
                    SELECT array_agg(DISTINCT n ORDER BY n)
                    FROM unnest(research.extraction_log.file_names || EXCLUDED.file_names) AS n
                ),
                extractor = EXCLUDED.extractor,
                extraction_version = EXCLUDED.extraction_version,
                page_count = EXCLUDED.page_count,
                pages_failed = EXCLUDED.pages_failed,
                char_count = EXCLUDED.char_count,
                quality_score = EXCLUDED.quality_score,
                quality_flags = EXCLUDED.quality_flags,
                stopped_at = EXCLUDED.stopped_at,
                updated_at = now()
            """
        ),
        {
            "file_hash": row.file_hash,
            "file_name": row.file_name,
            "extractor": row.extractor,
            "extraction_version": row.extraction_version,
            "page_count": row.page_count,
            "pages_failed": list(row.pages_failed) if row.pages_failed else None,
            "char_count": row.char_count,
            "quality_score": row.quality_score,
            "quality_flags": json.dumps(row.quality_flags or {}, ensure_ascii=False),
            "stopped_at": row.stopped_at,
        },
    )


async def replace_report_extraction(
    session: AsyncSession,
    report_id: str,
    *,
    full_text: str,
    language: Optional[str],
    chunks: list[str],
    embeddings: list[list[float]],
    fields: dict,
) -> None:
    """回填（E1d）：**原地**換掉一份既有研報的全文、chunk 與抽取欄位，report_id 不變。

    刻意不用 upsert_report——那條路徑是 DELETE 再 INSERT 新 id，report_takeaway／
    report_signal 以 FK CASCADE 掛在舊 id 上，會被連帶清空。這裡只動 report_chunk
    （重切重嵌）與 research_report 的欄位。呼叫端自己 commit（與重錨定同一個交易）。"""
    await session.execute(
        text("DELETE FROM research.report_chunk WHERE report_id = :rid"), {"rid": report_id}
    )
    if chunks:
        await session.execute(
            text(
                """
                INSERT INTO research.report_chunk (id, report_id, chunk_index, content, embedding)
                VALUES (:id, :report_id, :chunk_index, :content, CAST(:embedding AS vector))
                """
            ),
            [
                {
                    "id": str(uuid.uuid4()),
                    "report_id": report_id,
                    "chunk_index": i,
                    "content": c,
                    "embedding": _vec_literal(e),
                }
                for i, (c, e) in enumerate(zip(chunks, embeddings))
            ],
        )
    await session.execute(
        text(
            """
            UPDATE research.research_report SET
                full_text = :full_text,
                language = :language,
                extractor = :extractor,
                extraction_version = :extraction_version,
                quality_score = :quality_score,
                quality_flags = CAST(:quality_flags AS jsonb),
                page_count = :page_count,
                pages_failed = CAST(:pages_failed AS int[]),
                needs_review = :needs_review
            WHERE id = :rid
            """
        ),
        {
            "rid": report_id,
            "full_text": full_text,
            "language": language,
            "extractor": fields.get("extractor"),
            "extraction_version": fields.get("extraction_version"),
            "quality_score": fields.get("quality_score"),
            "quality_flags": json.dumps(fields.get("quality_flags") or {}, ensure_ascii=False),
            "page_count": fields.get("page_count"),
            "pages_failed": list(fields["pages_failed"]) if fields.get("pages_failed") else None,
            "needs_review": bool(fields.get("needs_review", False)),
        },
    )


async def mark_report_extraction(session: AsyncSession, report_id: str, fields: dict) -> None:
    """回填時新抽取器抽不出字：**保留舊全文與 chunk**，只更新版本與旗標，讓它不再被排進回填。"""
    await session.execute(
        text(
            """
            UPDATE research.research_report SET
                extractor = :extractor,
                extraction_version = :extraction_version,
                quality_flags = CAST(:quality_flags AS jsonb),
                needs_review = true
            WHERE id = :rid
            """
        ),
        {
            "rid": report_id,
            "extractor": fields.get("extractor"),
            "extraction_version": fields.get("extraction_version"),
            "quality_flags": json.dumps(fields.get("quality_flags") or {}, ensure_ascii=False),
        },
    )


async def reanchor_takeaways(session: AsyncSession, report_id: str, canonical: str) -> tuple[int, int]:
    """回填後把該研報既有摘錄的錨點對新正典文字重算（E1 共識第 3 條：不重跑 LLM）。

    `text_sha256` 一律換成新正典文字的 sha——它是「這些錨點是對哪一份文字算的」的驗章；
    錨不回的列 quote_start／anchor_method 置 NULL（後端本來就會收回這種錨點）。
    回傳 (總列數, 錨得回的列數)。"""
    import hashlib

    from app.services.reading.anchor import locate_quote

    rows = (
        await session.execute(
            text("SELECT id::text, quote FROM research.report_takeaway WHERE report_id = CAST(:rid AS uuid)"),
            {"rid": report_id},
        )
    ).all()
    sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    anchored = 0
    for tid, quote in rows:
        a = locate_quote(canonical, quote or "")
        if a is not None:
            anchored += 1
        await session.execute(
            text(
                """
                UPDATE research.report_takeaway
                SET quote_start = :qs, quote_end = :qe, anchor_method = :method, text_sha256 = :sha
                WHERE id = CAST(:tid AS uuid)
                """
            ),
            {
                "tid": tid,
                "qs": a.start if a else None,
                "qe": a.end if a else None,
                "method": a.method if a else None,
                "sha": sha,
            },
        )
    return len(rows), anchored


def _vec_literal(vec: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.7f}" for x in vec) + "]"


async def upsert_report(
    session: AsyncSession,
    report: ReportRow,
    chunks: list[str],
    embeddings: list[list[float]],
) -> str:
    """寫入單一報告與其分塊；同 file_hash 既有資料先刪除。回傳 report id。"""
    # 去重：刪掉舊報告（chunk 由 FK ON DELETE CASCADE 連帶刪）
    await session.execute(
        text("DELETE FROM research.research_report WHERE file_hash = :h"),
        {"h": report.file_hash},
    )

    report_id = str(uuid.uuid4())
    await session.execute(
        text(
            """
            INSERT INTO research.research_report
                (id, file_hash, file_name, file_path, source_object_key, market, doc_type, is_research,
                 confidence, stock_code, company_name, source, report_date,
                 report_type, language, instrument_types, relates_stock,
                 relates_futures, stock_targets, futures_targets, full_text,
                 extractor, extraction_version, quality_score, quality_flags,
                 page_count, pages_failed, needs_review, title, title_source)
            VALUES
                (:id, :file_hash, :file_name, :file_path, :source_object_key, :market, :doc_type, :is_research,
                 :confidence, :stock_code, :company_name, :source, :report_date,
                 :report_type, :language, CAST(:instrument_types AS text[]),
                 :relates_stock, :relates_futures,
                 CAST(:stock_targets AS text[]), CAST(:futures_targets AS text[]),
                 :full_text,
                 :extractor, :extraction_version, :quality_score, CAST(:quality_flags AS jsonb),
                 :page_count, CAST(:pages_failed AS int[]), :needs_review, :title, :title_source)
            """
        ),
        {
            "id": report_id,
            **report.__dict__,
            # 舊欄位由 doc_type 推得（revision 0012 的 CHECK 綁死兩欄），舊版程式與備份還原仍讀得懂。
            "is_research": legacy_is_research(report.doc_type),
            "quality_flags": (
                json.dumps(report.quality_flags, ensure_ascii=False) if report.quality_flags is not None else None
            ),
            "pages_failed": list(report.pages_failed) if report.pages_failed else None,
        },
    )

    chunk_rows = []
    for idx, (content, emb) in enumerate(zip(chunks, embeddings)):
        chunk_rows.append(
            {
                "id": str(uuid.uuid4()),
                "report_id": report_id,
                "chunk_index": idx,
                "content": content,
                "embedding": _vec_literal(emb),
            }
        )
    if chunk_rows:
        await session.execute(
            text(
                """
                INSERT INTO research.report_chunk
                    (id, report_id, chunk_index, content, embedding)
                VALUES
                    (:id, :report_id, :chunk_index, :content,
                     CAST(:embedding AS vector))
                """
            ),
            chunk_rows,
        )

    await session.commit()
    return report_id


async def upsert_report_metadata(
    session: AsyncSession, file_hash: str, *, connector: str, origin: str, metadata: dict
) -> None:
    """入庫時採用的 metadata 側檔寫進 `research.report_metadata`（以 file_hash 為鍵，同 hash 覆寫）。

    不 commit：`ingest_one` 在 `upsert_report` 之前呼叫，由它內部那次 commit 一起落庫（同一筆交易）。
    """
    await session.execute(
        text(
            "INSERT INTO research.report_metadata (file_hash, connector, origin, metadata) "
            "VALUES (:h, :c, :o, CAST(:m AS jsonb)) "
            "ON CONFLICT (file_hash) DO UPDATE SET connector = EXCLUDED.connector, origin = EXCLUDED.origin, "
            "metadata = EXCLUDED.metadata, updated_at = now()"
        ),
        {"h": file_hash, "c": connector, "o": origin[:1024], "m": json.dumps(metadata, ensure_ascii=False)},
    )


async def report_exists(session: AsyncSession, file_hash: str) -> bool:
    row = await session.execute(
        text("SELECT 1 FROM research.research_report WHERE file_hash = :h"),
        {"h": file_hash},
    )
    return row.first() is not None


async def search_chunks(
    session: AsyncSession,
    query_embedding: list[float],
    top_k: int = 10,
    market: Optional[str] = None,
):
    """cosine 最近鄰，回傳 (file_name, market, content, distance)。"""
    sql = """
        SELECT r.file_name, r.market, c.content,
               c.embedding <=> CAST(:q AS vector) AS distance
        FROM research.report_chunk c
        JOIN research.research_report r ON r.id = c.report_id
        {where}
        ORDER BY c.embedding <=> CAST(:q AS vector)
        LIMIT :k
    """
    params: dict = {"q": _vec_literal(query_embedding), "k": top_k}
    where = ""
    if market:
        where = "WHERE r.market = :market"
        params["market"] = market
    rows = await session.execute(text(sql.format(where=where)), params)
    return rows.all()


# 瀏覽模式排序白名單：key 由前端傳入，value 直接拼進 ORDER BY，
# 故僅能取自此 dict（未知值回退預設），嚴禁把原始字串串進 SQL。
# 保留 file_name 作 tiebreaker，offset 分頁順序才穩定、不跨頁重複。
_BROWSE_SORT: dict[str, str] = {
    "date_desc": "report_date DESC NULLS LAST, file_name",
    "date_asc": "report_date ASC NULLS LAST, file_name",
}


async def list_reports(
    session: AsyncSession,
    *,
    market: Optional[str] = None,
    instrument_type: Optional[str] = None,
    relates_stock: Optional[bool] = None,
    relates_futures: Optional[bool] = None,
    report_type: Optional[str] = None,
    sort: str = "date_desc",
    limit: int = 50,
    offset: int = 0,
):
    """瀏覽模式：依 sort（日期新→舊／舊→新）列出 metadata（無向量檢索）。

    回傳 (total, rows)；rows 欄位：(report_id, file_hash, file_name, title, market,
    source, report_date, report_type, instrument_types, relates_stock,
    relates_futures, stock_targets, futures_targets, summary)。
    呼叫端以位移解包，欄序即契約。
    """
    # 被管理員隱藏的研報不列（app/services/visibility.py）、類型沒開檢索的不列（app/services/doc_types.py）；
    # 別名 r 只為了這兩個片段。
    conds: list[str] = [visible_report_sql("r"), doc_type_enabled_sql("r", "search")]
    params: dict = {}
    if market:
        conds.append("market = :market")
        params["market"] = market
    if instrument_type:
        conds.append("instrument_types @> ARRAY[:it]::text[]")
        params["it"] = instrument_type
    if relates_stock:
        conds.append("relates_stock = true")
    if relates_futures:
        conds.append("relates_futures = true")
    if report_type:
        conds.append("report_type = :report_type")
        params["report_type"] = report_type
    where = "WHERE " + " AND ".join(conds)
    order = _BROWSE_SORT.get(sort, _BROWSE_SORT["date_desc"])
    total = (
        await session.execute(
            text(f"SELECT count(*) FROM research.research_report r {where}"), params
        )
    ).scalar_one()
    rows = await session.execute(
        text(
            f"""
            SELECT id::text, file_hash, file_name, title, market, source, report_date,
                   report_type, instrument_types, relates_stock, relates_futures,
                   stock_targets, futures_targets, summary
            FROM research.research_report r
            {where}
            ORDER BY {order}
            LIMIT :limit OFFSET :offset
            """
        ),
        {**params, "limit": limit, "offset": offset},
    )
    return total, rows.all()


def _meta_filters(
    params: dict,
    market: Optional[str] = None,
    instrument_type: Optional[str] = None,
    relates_stock: Optional[bool] = None,
    relates_futures: Optional[bool] = None,
    report_type: Optional[str] = None,
) -> list[str]:
    """組裝報告 metadata 過濾條件（dense / 字面雙路共用，確保過濾一致）。"""
    conds: list[str] = []
    if market:
        conds.append("r.market = :market")
        params["market"] = market
    if instrument_type:
        conds.append("r.instrument_types @> ARRAY[:it]::text[]")
        params["it"] = instrument_type
    if relates_stock:
        conds.append("r.relates_stock = true")
    if relates_futures:
        conds.append("r.relates_futures = true")
    if report_type:
        conds.append("r.report_type = :report_type")
        params["report_type"] = report_type
    return conds


def _entitlement_filters(params: dict, entitlement: Optional[Entitlement]) -> list[str]:
    """API 用戶端 entitlement 的 WHERE 條件（dense／字面雙路共用，別名固定 `r`）。

    `None` 回空清單、不碰 params：未帶 entitlement 的既有呼叫端送出的 SQL 與參數
    必須逐字不變（`tests/test_retrieval_entitlement_sql.py` 釘住）。
    """
    if entitlement is None:
        return []
    clause, binds = entitlement.sql("r")
    params.update(binds)
    return [clause]


def _meta_columns(chunk_alias: str) -> str:
    """dense / 字面雙路共用的 SELECT 欄位列表；首欄 chunk_id 供跨路去重。

    新增欄位（summary、file_hash…）必須插在中段，不可放 content 之後：欄序須與
    `rows.ChunkRow` 逐欄對齊（`_make()` 純靠位置打包），且消費端可能寫死索引 ——
    見 `scripts/eval_retrieval.py` 曾寫死 `_RID, _CONTENT = 1, 14` 而被 file_hash
    插欄無聲指錯欄的實例。錯位不會拋錯，只會靜默給錯值。
    """
    a = chunk_alias
    return f"""{a}.id::text, r.id::text, r.file_hash, r.file_name, r.title,
               r.market, r.source,
               r.summary, r.report_date, r.report_type, r.instrument_types,
               r.relates_stock, r.relates_futures, r.stock_targets, r.futures_targets,
               {a}.chunk_index, {a}.content"""


async def search_chunks_meta(
    session: AsyncSession,
    query_embedding: list[float],
    scan: int = 60,
    market: Optional[str] = None,
    instrument_type: Optional[str] = None,
    relates_stock: Optional[bool] = None,
    relates_futures: Optional[bool] = None,
    report_type: Optional[str] = None,
    *,
    entitlement: Optional[Entitlement] = None,
):
    """掃描前 scan 個最近鄰片段，連同報告 metadata 回傳（供伺服器分組）。

    回傳列：(chunk_id, report_id, file_hash, file_name, title, market, source,
             summary, report_date, report_type, instrument_types, relates_stock,
             relates_futures, stock_targets, futures_targets, chunk_index,
             content, distance)，
    已依距離由近到遠排序（iterative scan 下為近似排序，呼叫端會重排）。
    """
    sql = """
        SELECT {cols},
               c.embedding <=> CAST(:q AS vector) AS distance
        FROM research.report_chunk c
        JOIN research.research_report r ON r.id = c.report_id
        {where}
        ORDER BY c.embedding <=> CAST(:q AS vector)
        LIMIT :scan
    """
    params: dict = {"q": _vec_literal(query_embedding), "scan": scan}
    # 可見性片段與 metadata 過濾同一種性質（都是 HNSW 之後 recheck 的 post-filter，靠
    # iterative_scan 補足 LIMIT）；被隱藏的研報極少，對召回深度沒有可量的影響。
    # entitlement 同理是 post-filter，在 SQL 內由 iterative_scan 補足 LIMIT；不可改成
    # Python 事後過濾（scan 名額會被不可見的研報吃掉，k 與召回數一起偏掉）。
    conds = (
        _meta_filters(params, market, instrument_type, relates_stock, relates_futures, report_type)
        + _entitlement_filters(params, entitlement)
        + [visible_report_sql("r"), doc_type_enabled_sql("r", "search")]
    )
    where = "WHERE " + " AND ".join(conds)
    # ef_search 須 ≥ scan，否則 HNSW 最多只回 ef_search 列（預設 40 會默默截斷）；
    # iterative_scan 讓帶過濾的查詢持續掃到滿足 LIMIT 為止（pgvector 0.8+）
    await session.execute(text(f"SET LOCAL hnsw.ef_search = {max(120, scan)}"))
    await session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
    rows = await session.execute(
        text(sql.format(cols=_meta_columns("c"), where=where)), params
    )
    return [ChunkRow._make(r) for r in rows.all()]


def _lexical_sql(
    num_patterns: int,
    extra_conds: list[str],
    per_report: bool,
    limit: Optional[int] = 200,
) -> str:
    """組 lexical 召回 SQL。per_report=True 時每報告只取最近距離 chunk（DISTINCT ON）。

    per_report=False 是問答路徑（每列一個 chunk、依距離取前 limit 列）；檢索頁走 per_report=True。

    末欄 `lex_hits` ＝**受 cap 限制後**實際取到的候選列數，用來讓 `LIMIT :cap` 的截斷
    可觀測（`lex_hits == cap` 即已截斷）。刻意寫成「對已 cap 的 CTE 下 scalar
    subquery」，而不是在 CTE 裡放 `count(*) OVER ()`：PG 的視窗函式在 LIMIT **之前**
    計算，放進 CTE 會強迫掃完全部命中列才算得出計數——那正好摧毀 `LIMIT` 提早結束
    掃描的能力（熱門詞可能是數十萬列）。對已 materialize 的 ≤cap 列再數一次幾乎免費。

    **cap 之前以 `c.id` 排序（穩定鍵），取「id 最小的 cap 個命中」。** 這是為了可重現：
    同一語料、同一查詢，候選集與最終列每次相同。原本刻意不排序（理由是「ORDER BY 會逼
    掃完全部命中列＝把快而不完整換成慢且仍不完整」），2026-10-06 在 devdb（辦公室主機資料庫的複本，
    61.9 萬 chunk）實測推翻了那個取捨：

    - 不排序時取哪 cap 列取決於計畫。兩字中文詞（「散熱」「台積」，純中文重探挑出的詞
      多半就是兩字）抽不出 trigram、GIN 幫不上，custom plan 走 **parallel seq scan**，
      Gather 的列序每次不同。33 個測試查詢有 22 個命中超過 cap，其中走 seq scan 的
      14 個連跑 5 次得到 5 組不同的候選；三字以上走 bitmap heap scan 的才碰巧穩定
      （heap 物理順序，換計畫或 VACUUM 後一樣會變）。
    - 「慢」沒有想像中嚴重：這個 cap 是**隨機但固定的抽樣**（uuid 與內容無關），選中
      列與「全部命中依距離取前 200」的重疊率和不排序時相同（0.22 對 0.22）；延遲
      p50 25→43 ms、p95 249→278 ms。兩字詞本來就要掃全表（約 250–300 ms），三字以上的
      熱門詞多付 recheck 全部命中的成本（「台積電」1.6 萬命中 19→152 ms）；命中極多的
      兩字詞（「ai」15.7 萬）planner 改走主鍵索引順掃、找滿 cap 就停，反而只要 27 ms。
    - 排序鍵刻意用 `c.id` 而不是報告新近度（`r.report_date DESC`）：新近度會改變
      「哪些研報進得了字面路」的語意，要另跑 ragas 才能決定；id 抽樣只換掉不可重現的
      那部分，召回品質不變。重新入庫（`upsert_report` 換新 chunk id）會換掉抽樣，那是
      語料變了，不違反「同一語料可重現」。
    - 最終 `ORDER BY distance` 與 per_report 的 `DISTINCT ON` 都補 `id` 決勝：內容相同的
      chunk（重複上傳、共用免責聲明）距離完全相同，`LIMIT :limit` 切在平手中間時一樣會
      漂移。

    `cap` 的大小是召回深度與延遲的取捨，不是可重現性的條件：同一組量測裡 cap 8000 的
    重疊率 0.54（p50 124 ms、p95 370 ms），cap 20000 為 0.76（p50 253 ms、p95 441 ms）；
    改 `LEX_CAP` 會改變問答取到的來源，要先跑 ragas，不在這裡順手調。
    排序必須配合 `search_chunks_lexical` 的 `plan_cache_mode = force_custom_plan`
    （理由見該函式），否則 generic plan 下這個 ORDER BY 會變成災難。
    """
    # `c.embedding IS NOT NULL` 是**防 500**，不是效能過濾：`embedding` 允許 NULL，
    # 而 `NULL <=> vector` 回 NULL，呼叫端 `retrieval.hybrid_search` 對每一列做
    # `float(row.distance)` ⇒ `float(None)` TypeError ⇒ 整個查詢 500。字面路（不像
    # dense 路那樣經 HNSW 索引，索引本身就不含 NULL）是唯一能把這種列撈出來的路徑。
    # 2026-07-30 實測生產 0 列 embedding IS NULL——所以這是**潛在**而非現行故障，但
    # ingest 中途被砍、或未來加入「先寫 chunk 後補嵌入」的流程就會踩到。
    # 放在 CTE 內（不是最外層）：讓 NULL 列連 `:cap` 名額都不佔。
    # 可見性片段放在 CTE 內（與 embedding IS NOT NULL 同理）：被隱藏的研報連 `:cap` 名額都不佔。
    # 文件類型片段同理（app/services/doc_types.py）。
    conds = (
        [f"c.content_norm LIKE :t{i}" for i in range(num_patterns)]
        + ["c.embedding IS NOT NULL"]
        + extra_conds
        + [visible_report_sql("r"), doc_type_enabled_sql("r", "search")]
    )
    where = " AND ".join(conds)
    final_limit = "\n        LIMIT :limit" if limit is not None else ""
    if per_report:
        # 計數來源是 lex_base（cap 那一層），不是 DISTINCT ON 之後的 lex——後者已按
        # report_id 去重，數出來的是報告數、答不了「cap 有沒有咬到」。
        return f"""
        WITH lex_base AS MATERIALIZED (
            SELECT c.id, c.report_id, c.chunk_index, c.content, c.embedding
            FROM research.report_chunk c
            JOIN research.research_report r ON r.id = c.report_id
            WHERE {where}
            ORDER BY c.id
            LIMIT :cap
        ),
        lex_ranked AS MATERIALIZED (
            SELECT c.id, c.report_id, c.chunk_index, c.content, c.embedding,
                   c.embedding <=> CAST(:q AS vector) AS distance
            FROM lex_base c
        ),
        lex AS MATERIALIZED (
            SELECT DISTINCT ON (c.report_id)
                   c.id, c.report_id, c.chunk_index, c.content, c.embedding, c.distance
            FROM lex_ranked c
            ORDER BY c.report_id, c.distance, c.id
        )
        SELECT {_meta_columns("l")},
               l.distance,
               (SELECT count(*) FROM lex_base) AS lex_hits
        FROM lex l
        JOIN research.research_report r ON r.id = l.report_id
        ORDER BY l.distance, l.id{final_limit}
    """
    return f"""
        WITH lex AS MATERIALIZED (
            SELECT c.id, c.report_id, c.chunk_index, c.content, c.embedding
            FROM research.report_chunk c
            JOIN research.research_report r ON r.id = c.report_id
            WHERE {where}
            ORDER BY c.id
            LIMIT :cap
        )
        SELECT {_meta_columns("l")},
               l.embedding <=> CAST(:q AS vector) AS distance,
               (SELECT count(*) FROM lex) AS lex_hits
        FROM lex l
        JOIN research.research_report r ON r.id = l.report_id
        ORDER BY distance, l.id{final_limit}
    """


async def search_chunks_lexical(
    session: AsyncSession,
    query_embedding: list[float],
    term_patterns: list[str],
    limit: Optional[int] = 200,
    cap: int = 2000,
    *,
    per_report: bool = False,
    market: Optional[str] = None,
    instrument_type: Optional[str] = None,
    relates_stock: Optional[bool] = None,
    relates_futures: Optional[bool] = None,
    report_type: Optional[str] = None,
    entitlement: Optional[Entitlement] = None,
) -> tuple[list[ChunkRow], int]:
    """字面比對路：content_norm 同時含全部 LIKE pattern 的片段，依向量距離排序。

    回 `(rows, lex_hits)`。rows 的結構與 search_chunks_meta 相同；`lex_hits` ＝受
    `cap` 限制後實際取到的候選列數，`lex_hits == cap` 即代表**候選被 cap 截斷**
    （呼叫端據此做遙測，見 retrieval.hybrid_search 的 stats）。

    **lex_hits 刻意獨立回傳，不併進 `_meta_columns` / `ChunkRow`**：那組欄位是位置式
    契約（見 `_meta_columns` docstring 的事故紀錄），插欄不會拋錯、只會讓寫死索引的
    消費端靜默指到錯欄。它在 SQL 裡是 ChunkRow 之後的末欄，故用 `ChunkRow._fields`
    推導切點，不寫死數字。

    MATERIALIZED CTE 先過濾（三字以上走 trgm GIN 索引，兩字詞走 seq scan），依 `c.id`
    取前 cap 列（可重現，見 `_lexical_sql`），再對這些列算精確距離，避免 planner 因
    ORDER BY distance 走 HNSW。

    per_report=True 時，每篇報告只回最近的 chunk（DISTINCT ON c.report_id）；
    `limit=None` 可省略最終 lexical 報告數上限；預設 False＝現況，不變動語意。
    """
    if not term_patterns:
        return [], 0
    params: dict = {"q": _vec_literal(query_embedding), "cap": cap}
    if limit is not None:
        params["limit"] = limit
    for i, pat in enumerate(term_patterns):
        params[f"t{i}"] = pat
    # entitlement 與 metadata 過濾一起進 `_lexical_sql` 的 cap CTE（per_report／不限
    # limit 兩條分支共用同一個 WHERE）：不可見的研報連 `:cap` 名額都不佔，也不改
    # cap 前 `ORDER BY c.id` 的可重現排序——只是候選集合變小。
    extra = _meta_filters(
        params, market, instrument_type, relates_stock, relates_futures, report_type
    ) + _entitlement_filters(params, entitlement)
    sql = _lexical_sql(len(term_patterns), extra, per_report, limit=limit)
    # **force_custom_plan 是這條查詢能用的前提，不是微調。** asyncpg 經 SQLAlchemy 對每條
    # 連線快取 prepared statement，PG 在同一 statement 跑過 5 次後可能改用 generic plan；
    # 而 `LIKE :t0` 的 pattern 長度在 generic plan 裡是未知數：
    # - 兩字詞（抽不出 trigram）在 generic plan 下仍走 GIN，等於整棵索引掃一遍（44.9 萬
    #   列、lossy bitmap），2026-10-06 devdb 實測 3.3–4.2 秒；custom plan 走 seq scan
    #   只要 250–300 ms。
    # - 加上 cap 前的 `ORDER BY c.id` 之後更糟：generic plan 對「散熱」改走主鍵索引順掃
    #   ＋逐列過濾，實測 29.6 秒（custom plan 0.5 秒內）。
    # 每次重新規劃約 1 ms。SET LOCAL 只活到本交易結束（同 search_chunks_meta 的 hnsw
    # 設定），之後同交易內的查詢也會改用 custom plan，對它們只是多付規劃時間。
    await session.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))
    result = await session.execute(text(sql), params)
    # 明確轉 tuple 再切片：SQLAlchemy Row 的 slice/int 存取語意隨版本變動過，而這裡切錯
    # 一欄不會拋錯、只會讓每一列的欄位整體位移（正是 _meta_columns docstring 的事故）。
    raw = [tuple(r) for r in result.all()]
    width = len(ChunkRow._fields)
    # lex_hits 是同一個 scalar subquery，每列同值；零列＝零命中（cap 不可能咬到）。
    lex_hits = int(raw[0][width]) if raw else 0
    return [ChunkRow._make(r[:width]) for r in raw], lex_hits


async def pick_title_lead_term(
    session: AsyncSession, candidates: list[str]
) -> str | None:
    """從候選詞裡挑一個「像標的名」的詞——依據是語料自己的研報標題，不是外部詞典。

    `retrieval.hybrid_search` 的字面路在純中文問句上必然落空（見
    `retrieval.cjk_affix_candidates` 的說明），落空後要挑一個較短的詞重探，問題是
    **怎麼分辨「兆勁」與「分析」**。用外部斷詞詞典要多一個相依、且對繁中與券商用語
    的覆蓋是未知數；本 repo 也已經有一次「手抄繁中名詞白名單在雙語上線後破功」的
    紀錄（見 faithfulness.py）。

    這裡改用語料本身：`generate_titles.py` 產出的 `title` 是主題在前的繁中句子
    （「兆勁法說重點摘要：…」「勝一：法人說明會重點摘要」），所以**「有研報標題以它
    開頭」就是一個決定性、隨語料自動更新的『這是標的名』訊號**。「分析」「怎麼樣」
    這類問句框架詞不會出現在標題開頭，自然被濾掉。

    排序是**命中篇數多者優先、同分取較短者**。兩個 tie-break 都是實測逼出來的
    （2026-08-21，15 題）：取最長會讓「台積電最新的營運展望如何」選到只命中 1 篇的
    「台積電最」而不是命中 106 篇的「台積電」，而「台驊控股法說會重點是什麼」的
    五個前綴同為 2 篇、取最長會選到「台驊控股法說」——那串在 chunk 內文裡根本不存在，
    重探一樣是零命中。

    查不到（全部候選都不是任何標題的開頭）回 None，呼叫端維持現況不重探。
    """
    if not candidates:
        return None
    usable = f"{visible_report_sql('r')} AND {doc_type_enabled_sql('r', 'search')}"
    row = (
        await session.execute(
            text(
                "SELECT a FROM unnest(CAST(:c AS text[])) AS a "
                "WHERE EXISTS (SELECT 1 FROM research.research_report r "
                f"              WHERE r.title LIKE a || '%' AND {usable}) "
                "ORDER BY (SELECT count(*) FROM research.research_report r "
                f"          WHERE r.title LIKE a || '%' AND {usable}) DESC, length(a) ASC "
                "LIMIT 1"
            ),
            {"c": list(candidates)},
        )
    ).first()
    return str(row[0]) if row else None
