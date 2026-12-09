# web/routers/report_file.py
"""舊 modal 的原始檔資料源：/api/report/{id}/full（metadata）與 /file（原始檔）。

從 web/server.py 拆出（第三步）。本組只讀「來源」研報的 metadata 與原始檔；
`/api/report/` 這個前綴過去也被已移除的生成功能使用（POST /api/report），
切分依共用碼（本組唯一私有符號 _fetch_report），不依 URL 前綴。

SessionFactory 走 web.deps；file_path 一律由 DB 依 id 取得，無路徑注入。
"""
import asyncio
import hashlib
import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import text

from app.services.doc_types import doc_type_enabled_sql
from app.services.filename import source_display
from app.services.object_storage import get_object_storage, original_available
from app.services.original_file_url import (
    OriginalIntegrityError,
    OriginalNotFound,
    OriginalStorageUnavailable,
    mint_original_url,
)
from app.services.visibility import visible_report_sql
from web import deps

router = APIRouter()


def _local_file_matches_sha256(path: str, expected_sha256: str | None) -> bool:
    """Hash a hybrid fallback incrementally; an original has no safe binary rebuild path."""
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        return False
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == expected_sha256


def _require_report_id(report_id: str) -> None:
    """id 是 uuid 欄位：非法字串會讓驅動在編碼期拋例外變 500，先擋成與查無此篇相同的 404。

    在開 session 之前呼叫——非法 id 不該佔一條連線。
    """
    if not deps._valid_uuid(report_id):
        raise HTTPException(status_code=404, detail="report not found")


async def _fetch_report(session, report_id: str):
    """被管理員隱藏的研報與查無同樣 404（metadata 與原檔 presign 都不給，也不洩漏存在與否）。

    類型沒開閱讀也沒開檢索的文件同樣 404（app/services/doc_types.py）：原檔從閱讀頁與檢索結果都點得到。
    """
    row = (
        await session.execute(
            text(
                "SELECT file_name, market, source, report_date, report_type, "
                # full_text 沒有任何呼叫端用到，以 NULL 佔位保住欄位位置（不必 detoast 整篇全文）。
                "file_path, NULL::text AS full_text, summary, title, source_object_key, file_hash "
                f"FROM research.research_report r WHERE id = :id AND {visible_report_sql('r')} "
                f"AND {doc_type_enabled_sql('r', 'reading', 'search')}"
            ),
            {"id": report_id},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="report not found")
    return row


@router.get("/api/report/{report_id}/full")
async def report_full(report_id: str):
    """回傳單篇報告的 metadata 與原始檔狀態（供前端 modal 內嵌 PDF）。"""
    _require_report_id(report_id)
    async with deps.SessionFactory() as session:
        row = await _fetch_report(session, report_id)
        fn, m, src, rdate, rtype, fpath, _full_text, summary, title = row[:9]
        object_key = row[9] if len(row) > 9 else None
        file_hash = row[10] if len(row) > 10 else None
    return {
        "report_id": report_id,
        # 閱讀頁以 file_hash 定址（/app/report/:hash）；問答來源只帶 report_id，
        # 研究助理的「在閱讀頁開啟」靠這一欄換到閱讀頁網址。
        "file_hash": file_hash,
        "file_name": fn,
        # 報告內部標題（顯示用）；None＝尚未產生，前端回退 file_name
        "title": title,
        "market": m,
        "source": source_display(src),
        "summary": summary,
        "report_date": rdate.isoformat() if rdate else None,
        "report_type": rtype,
        "has_file": original_available(get_object_storage(), object_key, fpath),
    }


@router.get("/api/report/{report_id}/file")
async def report_file(report_id: str):
    """提供原始檔（PDF 內嵌、其他下載）。路徑由 DB 依 id 取得，無路徑注入。"""
    _require_report_id(report_id)
    async with deps.SessionFactory() as session:
        row = await _fetch_report(session, report_id)
    fpath, object_key = row[5], row[9] if len(row) > 9 else None
    file_hash = row[10] if len(row) > 10 else None
    storage = get_object_storage()
    hybrid_local_integrity_required = storage.mode == "hybrid" and not object_key
    if storage.enabled and object_key:
        # 指標檢查、HEAD 驗 sha256 與 presign 的順序與理由見 app/services/original_file_url.py。
        try:
            url = await mint_original_url(
                file_name=row[0], object_key=object_key, file_hash=file_hash, storage=storage,
            )
            return RedirectResponse(url=url, status_code=302, headers={"Cache-Control": "no-store"})
        except OriginalIntegrityError as exc:
            raise HTTPException(status_code=503, detail="original object pointer integrity error") from exc
        except OriginalNotFound:
            if storage.mode == "r2":
                raise HTTPException(status_code=404, detail="original file not found")
            hybrid_local_integrity_required = storage.mode == "hybrid"
        except OriginalStorageUnavailable as exc:
            raise HTTPException(status_code=503, detail="object storage unavailable") from exc
    elif storage.mode == "r2":
        raise HTTPException(status_code=404, detail="original file not found")
    if not fpath or not os.path.isfile(fpath):
        if hybrid_local_integrity_required:
            raise HTTPException(status_code=503, detail="original local fallback integrity error")
        raise HTTPException(status_code=404, detail="original file not found")
    if hybrid_local_integrity_required and not await asyncio.to_thread(_local_file_matches_sha256, fpath, file_hash):
        raise HTTPException(status_code=503, detail="original local fallback integrity error")
    name = os.path.basename(fpath)
    is_pdf = name.lower().endswith(".pdf")
    # PDF 用 inline 才能在 modal 的 iframe 內嵌渲染；其他（.docx）維持下載
    return FileResponse(
        fpath,
        media_type="application/pdf" if is_pdf else None,
        filename=name,
        content_disposition_type="inline" if is_pdf else "attachment",
    )
