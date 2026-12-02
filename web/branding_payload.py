# web/branding_payload.py
"""免登入品牌資訊的內容：`/api/branding` 的回應本體與 asset URL 的組法。

`web/routers/branding.py`（`/api/branding`）與 `web/routers/auth_pages.py`（伺服器注入登入頁）交的是同一份，
放在 router 之外是因為 router 之間不互相 import（`tests/test_router_imports.py` 守）。

這份內容在登入前就交出去，所以**只放顯示用的東西**——名稱（含英文介面用的名稱）、asset URL、強調色、
介面語系與業務時區（含介面上的地名）——不碰 profile 的其他 section（prompt 參數、市場子集、TOTP 發行者都不出現），
新增欄位前先想清楚它能不能給未登入的人看。

asset URL 帶內容雜湊 `?v=`（前 `VERSION_LEN` 碼）：asset 端點據此決定長快取或 no-cache。
"""

from app.profile import Asset, get_profile

ASSET_PATH = "/api/branding/assets/"
VERSION_LEN = 16


def asset_url(asset: Asset | None) -> str | None:
    if asset is None:
        return None
    return f"{ASSET_PATH}{asset.name}?v={asset.sha256[:VERSION_LEN]}"


def branding_payload() -> dict:
    profile = get_profile()
    inst, brand = profile.institution, profile.branding
    return {
        "institution_name": inst.name,
        "product_name": inst.product_name,
        "short_name": inst.short_name,
        # 英文介面用的名稱（profile 沒給就沿用原名）；前端以 optional() 宣告，舊版前端讀不到也照常。
        "institution_name_en": inst.localized("en")[0],
        "product_name_en": inst.localized("en")[1],
        "short_name_en": inst.localized("en")[2],
        "locale": {"default": profile.locale.default, "available": list(profile.locale.available)},
        # 業務時區（`[locale].timezone`，IANA）：前端以它格式化日期與判斷「今天」；label 是介面裡「台北時間」的地名。
        "timezone": {"name": profile.locale.timezone, "label": profile.locale.timezone_label,
                     "label_en": profile.locale.timezone_label_en},
        "logo_light_url": asset_url(brand.logo_light),
        "logo_dark_url": asset_url(brand.logo_dark),
        "favicon_url": asset_url(brand.favicon),
        "colors": {"light": dict(brand.colors_light), "dark": dict(brand.colors_dark)},
    }
