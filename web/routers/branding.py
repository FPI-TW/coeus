# web/routers/branding.py
"""品牌（免登入）：/api/branding（顯示用的名稱、logo／favicon URL、色票）與 /api/branding/assets/{name}。

兩支都在 web/server.py 的免登入白名單：登入頁與 SPA 在登入前就要畫出品牌。所以這裡**只交顯示用的東西**；
回應的內容與「什麼能給未登入的人看」的規則在 `web/branding_payload.py`（登入頁的伺服器注入共用同一份）。

asset 端點只交出 profile 引用的檔（`Branding.assets()`，以檔名查表、不拼路徑），目錄裡其他檔一律 404。
URL 帶內容雜湊 `?v=`：雜湊相符時長快取（immutable），不符或沒帶時 no-cache＋ETag，換了 logo 重啟後不會卡舊圖。
SVG 可以帶 script，直接開 asset URL 時會以本站 origin 執行：回應一律加 CSP sandbox 與 nosniff。
"""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.profile import get_profile
from web.branding_payload import VERSION_LEN, branding_payload
from web.errors import AppError

router = APIRouter()

_ASSET_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


@router.get("/api/branding")
async def branding():
    return JSONResponse(branding_payload(), headers={"Cache-Control": "no-cache"})


@router.get("/api/branding/assets/{name}")
async def branding_asset(name: str, request: Request):
    asset = get_profile().branding.assets().get(name)
    if asset is None:
        raise AppError(404, "asset_not_found", "找不到這個品牌檔案")
    etag = f'"{asset.sha256}"'
    versioned = request.query_params.get("v") == asset.sha256[:VERSION_LEN]
    headers = {
        "ETag": etag,
        "Cache-Control": "public, max-age=31536000, immutable" if versioned else "no-cache",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": _ASSET_CSP,
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(asset.path.read_bytes(), media_type=asset.content_type, headers=headers)
