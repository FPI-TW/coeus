# web/routers/auth_pages.py
"""登入流程頁面路由：GET/POST /login、POST /logout，以及目前登入身分 GET /api/me。

從 web/server.py 拆出（收尾）。認證的 deny-by-default middleware（require_login）
與其 _auth_allowed 白名單仍在 server.py——middleware 必須註冊在 app 上、且要包住
所有 Mount，不可降級為 router dependency（否則 /static、/app/assets 失去保護）。
本模組只承載登入流程的「路由」，共用的認證原語走 web.auth。

**登入稽核**：成功／失敗／限流鎖定／非 HTTPS 遭拒四種結果各記一行。在此之前
`web/auth.py` 與本模組對登入結果零 log——暴力破解在 journald 完全無痕跡，而
2026-07-17 那次外網全體登入被擋（`?error=insecure`，信任代理 CIDR 隨 WSL 重開機
漂掉）也只能靠猜，因為沒有任何一行說得出「是誰打進來、被哪一關擋下」。

等級的取捨（`app/logging_setup.py` 上線後 root 預設 INFO，兩種等級都送得進
journald，所以這是政策選擇不是技術限制）：**異常事件走 WARNING、常規事件走
INFO**。失敗／鎖定／遭拒是異常，值得在把 `LOG_LEVEL` 調成 WARNING 的環境裡仍然
留存；登入成功是每天都會發生的常規事件，用 WARNING 會讓「警告」這個等級失去意義。
**代價寫在這裡**：`LOG_LEVEL=WARNING` 會失去「誰在何時登入」的那一半稽核，只剩
攻擊面那一半（`.env.example` 的 LOG_LEVEL 註解同步寫了這條）。

**絕對不記密碼，連長度都不記**：長度會把暴力破解的搜尋空間直接縮小。失敗時帳號也
不記原樣字串——那個欄位很常被誤填成密碼——只記「帳號是否存在」的布林結果；成功時
帳號已證實是帳號，才記名稱。

帳號與 session 都在 DB（`deps.accounts`）：登入成功＝開一個 `user_session`，登出＝
撤銷那一個 session（其他裝置不受影響）。帳號服務掛掉時導向 `?error=unavailable`，
不記成登入失敗、也不計入限流——那不是使用者打錯。

**兩步驟驗證（TOTP）**：密碼正確但帳號開了 TOTP 時不發 session，改發 5 分鐘、path=/login 的
簽章暫時憑證（`web.auth.set_mfa_cookie`）並導向 `/login?step=totp`；同一個 POST /login 帶
`step=totp` 與 `code` 完成第二步。第二步也走同一套 HTTPS 檢查與每 IP 失敗限流，驗證碼錯一次
算一次失敗。暫時憑證不可重放（指紋綁最後使用的時間步，見 `accounts.mfa_fingerprint`），
仍留著的話只會讓第二步失敗、要求重新輸入密碼。路徑仍只有 /login，認證白名單不必變。

**登入事件（`research.auth_event`，Admin v2）**：除了上面的日誌，每種結果也寫一列事件給管理後台的安全頁與
`/healthz/security`（成功、密碼錯、帳號不存在、停用、TOTP 錯、第二步憑證失效、被限流、非 HTTPS 遭拒、登出）。
一律經 `security_ops.record_event`（fail-open、有時限）：**記不了事件絕不影響登入**。事件**不含帳號名稱**
（帳號存在時只有 UUID，不存在時連 UUID 都沒有）。被限流、非 HTTPS 遭拒與第二步沒有有效暫時憑證的請求只在
記憶體計數、定期寫一列彙總（`security_ops.ThrottledTally`），被攻擊時不會放大成 DB 寫入。每 IP 失敗限流
（`web.auth`）原封不動。
"""
import html
import json
import logging
import re
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import get_settings
from app.profile import get_profile
from app.services import accounts, security_ops
from app.services.accounts import User
from web import auth, authz, deps
from web.branding_payload import branding_payload

logger = logging.getLogger(__name__)

router = APIRouter()


# 介面語系的 cookie（SPA 切換語言時寫，見 frontend/src/i18n/index.ts）；登入頁在 SPA 之外，靠它知道使用者選過什麼。
LOCALE_COOKIE = "tf_locale"
_LOCALE_COOKIE_MAX_AGE = 365 * 24 * 3600
# 語言切換連結以該語言自己的名稱顯示（與設定彈窗的選項相同）。
_LANGUAGE_NAMES = {"zh-Hant": "中文", "en": "English"}
_PLACEHOLDER = re.compile(r"\{\{(t|tjs):([a-z0-9_]+)\}\}")


def login_locale(request: Request) -> tuple[str, bool]:
    """登入頁的語系與要不要寫 cookie。

    依序：`?lang=`（登入頁上的語言切換連結；寫進 cookie，之後 SPA 也沿用）→ `tf_locale` cookie（SPA 寫的使用者偏好）
    → profile 的 `[locale].default`。不看 `Accept-Language`：SPA 的預設是 profile 預設，登入頁跟著它，才不會登入前是
    英文、登入後變中文。不在 profile 開放清單裡的值一律忽略。
    """
    loc = get_profile().locale
    asked = request.query_params.get("lang")
    if asked in loc.available:
        return asked, True
    stored = request.cookies.get(LOCALE_COOKIE)
    if stored in loc.available:
        return stored, False
    return loc.default, False


def _login_messages() -> dict[str, dict[str, str]]:
    return json.loads((deps.STATIC_DIR / "login.i18n.json").read_text(encoding="utf-8"))["messages"]


def _js_string(text: str) -> str:
    """放進 <script> 的 JS 字串字面值：JSON 跳脫，另把 `<` 換成 \\u003c，字串裡不可能冒出 `</script>`。"""
    out = json.dumps(text, ensure_ascii=False)
    return out.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _lang_switch(locale: str) -> str:
    links = []
    for code in get_profile().locale.available:
        if code == locale:
            continue
        attr_id = ' id="lang-switch"' if not links else ""
        links.append(f'<a class="lang-switch"{attr_id} href="/login?lang={quote(code)}" hreflang="{html.escape(code)}"'
                     f' lang="{html.escape(code)}">{html.escape(_LANGUAGE_NAMES.get(code, code))}</a>')
    return "".join(links)


# profile 的強調色鍵（`app/profile.py` 的 `ACCENT_TOKENS`）→ 登入頁 `:root` 的 CSS 變數。登入頁只有亮色、不載入
# SPA 的 tokens.css，所以只接這四個；login.html 裡半透明的強調色都由它們以 color-mix 算出。
LOGIN_ACCENT_VARS = {
    "accent_text": "--tf-gold-text",
    "accent_hover": "--gold-hover",
    "accent_strong": "--gold-ink",
    "accent_tint": "--gold-tint",
}


def _brand_colors_style(colors: dict[str, str]) -> str:
    """profile 的亮色強調色寫成一段 <style>（排在 login.html 的樣式之後才蓋得過預設）；沒覆寫就是空字串。

    色值在 profile 載入時已嚴格驗證（只收 #hex 與 rgb()/rgba()），這裡不再跳脫：它是 CSS 值，不是 HTML。
    """
    decls = [f"{var}: {colors[key]};" for key, var in LOGIN_ACCENT_VARS.items() if key in colors]
    return f"<style>:root {{ {' '.join(decls)} }}</style>" if decls else ""


def _login_page(locale: str = "zh-Hant") -> HTMLResponse:
    """登入頁：`web/static/login.html` 填上 profile 的品牌後回傳，並標記 no-cache（改版後免強制重整）。

    品牌在伺服器端注入而不是讓頁面自己去抓 `/api/branding`：登入頁是每個人的第一眼，先閃一次中性名稱再換成
    機構名不像樣，而且這頁刻意不載入任何外部 script。替換的值一律 HTML 跳脫；`{{brand_logo}}` 在 profile 沒有
    logo 時換成空字串（版面照常，只少一張圖）。每次都回 200 全量 body（約 50 KB，成本可忽略）。
    `{{sso_mode}}`／`{{login_hint}}`：OIDC 單一登入的模式（`OIDC_ISSUER` 沒設＝off，與沒有這個功能時同一個畫面）。
    `{{brand_colors}}`：profile 的強調色覆寫（`_brand_colors_style`；沒覆寫時頁面是框架的中性預設）。

    介面字串在 `web/static/login.i18n.json`：`{{t:鍵}}` 換成 HTML 跳脫的字、`{{tjs:鍵}}` 換成 JS 字串字面值，語系由
    `login_locale` 決定。先換字串再換品牌：標題的字串裡帶 `{{product_name}}`。品牌名稱依語系
    （`[institution]` 的 `*_en`）。
    """
    brand = branding_payload()
    msgs = _login_messages()

    def text(key: str) -> str:
        entry = msgs[key]
        return entry.get(locale) or entry["zh-Hant"]

    name = html.escape(get_profile().institution.localized(locale)[1])
    oidc = get_settings().oidc
    sso_mode = ("only" if oidc.sso_only else "on") if oidc.enabled else "off"
    logo = brand["logo_light_url"]
    favicon = brand["favicon_url"]
    page = (deps.STATIC_DIR / "login.html").read_text(encoding="utf-8")
    page = _PLACEHOLDER.sub(
        lambda m: html.escape(text(m.group(2))) if m.group(1) == "t" else _js_string(text(m.group(2))), page)
    page = page.replace(
        "{{brand_logo}}",
        f'<img class="glyph" src="{html.escape(logo)}" width="64" height="64" alt="{name}" />' if logo else "",
    ).replace(
        "{{favicon_link}}", f'<link rel="icon" href="{html.escape(favicon)}" />' if favicon else "",
    ).replace("{{product_name}}", name).replace("{{sso_mode}}", sso_mode).replace(
        "{{login_hint}}", html.escape(text(f"hint_{sso_mode}")),
    ).replace("{{lang}}", html.escape(locale)).replace("{{lang_switch}}", _lang_switch(locale)).replace(
        "{{brand_colors}}", _brand_colors_style(brand["colors"]["light"]),
    )
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


async def _cookie_user(request: Request) -> User | None:
    """cookie 對應的使用者（簽章有效且 DB 仍認可）；任何失敗都當作沒登入。

    只看簽章不夠：已撤銷的 cookie 簽章照樣有效，登入頁若據此導向首頁，middleware 又會
    把它導回登入頁——無限迴圈。
    """
    session = auth.parse_token(request.cookies.get(auth.COOKIE_NAME), int(time.time()))
    if session is None:
        return None
    try:
        return await deps.accounts.resolve_session(session.session_id)
    except Exception:
        logger.warning("登入頁 session 查驗失敗（視為未登入）", exc_info=True)
        return None


def _ua(request: Request) -> str | None:
    return request.headers.get("user-agent")


async def _event(event: str, **fields) -> None:
    """寫一列登入事件；fail-open（`security_ops.record_event` 吞掉所有失敗）。**呼叫端不得傳帳號名稱**。"""
    await security_ops.record_event(deps.accounts, event, **fields)


async def _login_totp_step(request: Request, code: str, nxt: str, err_q: str, now: int, ip: str):
    """POST /login 的第二步（step=totp）。憑暫時憑證找回帳號、驗驗證碼，通過才發 session。"""
    pending = auth.parse_mfa_token(request.cookies.get(auth.MFA_COOKIE_NAME), now)
    if pending is None:
        await security_ops.note_throttled(deps.accounts, security_ops.EXPIRED_CHALLENGE_TALLY, ip)
        logger.warning("登入第二步遭拒：暫時憑證不存在、簽章不符或已逾時 ip=%s", ip)
        resp = RedirectResponse(f"/login?error=expired{err_q}", status_code=303)
        auth.clear_mfa_cookie(resp)
        return resp
    user_id, fingerprint = pending
    session_id = None
    try:
        user = await deps.accounts.complete_totp_login(user_id, fingerprint, code)
        if user is not None and user.id is not None:
            session_id = await deps.accounts.create_session(
                user.id, max_age_seconds=auth.MAX_ABSOLUTE_TTL, ip=ip,
                user_agent=request.headers.get("user-agent"),
            )
    except Exception:
        logger.exception("登入第二步失敗：帳號服務無法使用 ip=%s", ip)
        return RedirectResponse(f"/login?step=totp&error=unavailable{err_q}", status_code=303)
    if user is None or session_id is None:
        auth.record_failure(ip, now)
        await _event("login.totp_failure", reason="bad_code", user_id=user_id, ip=ip, user_agent=_ua(request))
        logger.warning("登入第二步失敗（驗證碼錯誤、已用過或暫時憑證已失效）ip=%s 視窗內失敗次數=%s",
                       ip, auth.failure_count(ip, now))
        return RedirectResponse(f"/login?step=totp&error=totp{err_q}", status_code=303)
    auth.reset(ip)
    await _event("login.success", reason="totp", user_id=user.id, session_id=session_id, ip=ip,
                 user_agent=_ua(request))
    logger.info("登入成功（兩步驟驗證）ip=%s peer=%s user=%s role=%s",
                ip, auth.peer_ip(request), user.username, user.role)
    resp = RedirectResponse(nxt, status_code=303)
    auth.clear_mfa_cookie(resp)
    auth.set_session_cookie(resp, now, session_id=session_id, secure=auth.request_is_secure(request))
    return resp


@router.get("/login")
async def login_page(request: Request):
    nxt = auth.safe_next(request.query_params.get("next"))
    locale, remember = login_locale(request)
    if await _cookie_user(request) is not None:
        resp = RedirectResponse(nxt, status_code=302)
    else:
        resp = _login_page(locale)
    if remember:
        # 不設 HttpOnly：SPA 讀它當使用者偏好（src/i18n）。不是祕密，SameSite=Lax 即可。
        resp.set_cookie(LOCALE_COOKIE, locale, max_age=_LOCALE_COOKIE_MAX_AGE, path="/", samesite="lax")
    return resp


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form(""),
    step: str = Form(""),
    code: str = Form(""),
):
    nxt = auth.safe_next(next)
    err_q = "&next=" + quote(nxt, safe="") if nxt != "/" else ""
    now = int(time.time())
    ip = auth.client_ip(request)
    # 到期的限流彙總順手落庫（每次登入請求都檢查一次，沒到期就什麼都不做）。
    await security_ops.flush_tallies(deps.accounts)
    if not auth.login_allowed(request):
        await security_ops.note_throttled(deps.accounts, security_ops.INSECURE_TALLY, ip)
        # peer 與 x-forwarded-proto 是這條分支唯一有用的線索：要判斷該不該把某個
        # 位址加進 REPORT_MARK_TRUSTED_PROXY_CIDRS（或改用 X-Edge-Secret），
        # 得先知道 uvicorn 實際看到的對端是誰。
        logger.warning(
            "登入遭拒：非 HTTPS 且非本機 peer=%s host=%s x-forwarded-proto=%s",
            auth.peer_ip(request),
            request.url.hostname,
            request.headers.get("x-forwarded-proto", ""),
        )
        return RedirectResponse(f"/login?error=insecure{err_q}", status_code=303)
    if auth.is_locked(ip, now):
        await security_ops.note_throttled(deps.accounts, security_ops.LOCKED_TALLY, ip)
        logger.warning("登入遭限流鎖定 ip=%s 視窗內失敗次數=%s", ip, auth.failure_count(ip, now))
        locked_step = "step=totp&" if step == "totp" else ""
        return RedirectResponse(f"/login?{locked_step}error=locked{err_q}", status_code=303)
    if step == "totp":
        return await _login_totp_step(request, code, nxt, err_q, now, ip)
    try:
        result = await deps.accounts.authenticate(username, password)
        session_id = None
        if result.user is not None and result.user.id is not None:
            session_id = await deps.accounts.create_session(
                result.user.id,
                max_age_seconds=auth.MAX_ABSOLUTE_TTL,
                ip=ip,
                user_agent=request.headers.get("user-agent"),
            )
    except Exception:
        logger.exception("登入失敗：帳號服務無法使用 ip=%s", ip)
        return RedirectResponse(f"/login?error=unavailable{err_q}", status_code=303)
    if result.reason == "totp_required" and result.challenge is not None:
        # 還沒登入成功：不重設失敗計數，也只記 user_id（帳號名稱留到真正登入成功那一行）。
        logger.info("登入第一步通過，等待驗證碼 ip=%s user_id=%s", ip, result.challenge.user_id)
        resp = RedirectResponse(f"/login?step=totp{err_q}", status_code=303)
        auth.set_mfa_cookie(resp, now, user_id=result.challenge.user_id,
                            fingerprint=result.challenge.fingerprint, secure=auth.request_is_secure(request))
        return resp
    if result.user is not None and session_id is not None:
        auth.reset(ip)
        await _event("login.success", reason="password", user_id=result.user.id, session_id=session_id, ip=ip,
                     user_agent=_ua(request))
        logger.info(
            "登入成功 ip=%s peer=%s user=%s role=%s",
            ip, auth.peer_ip(request), result.user.username, result.user.role,
        )
        resp = RedirectResponse(nxt, status_code=303)
        auth.set_session_cookie(
            resp, now, session_id=session_id, secure=auth.request_is_secure(request),
        )
        return resp
    auth.record_failure(ip, now)
    # reason 只會是 unknown_user／bad_password／disabled；user_id 在帳號不存在時是 None（帳號欄打了什麼都不留）。
    failure_reason = (result.reason if result.reason in ("unknown_user", "bad_password", "disabled", "sso_only")
                      else "unknown_user")
    await _event("login.failure", reason=failure_reason,
                 user_id=result.user_id if failure_reason != "unknown_user" else None, ip=ip, user_agent=_ua(request))
    if result.reason == "disabled":
        # 只有密碼正確才會走到這裡，所以告訴對方「已停用」不會洩漏給亂猜的人。
        logger.warning("登入遭拒：帳號已停用 ip=%s 視窗內失敗次數=%s", ip, auth.failure_count(ip, now))
        return RedirectResponse(f"/login?error=disabled{err_q}", status_code=303)
    if result.reason == "sso_only":
        # 同上：密碼正確才會走到這裡（OIDC_SSO_ONLY 開啟、這個帳號不是緊急管理員）。
        logger.warning("登入遭拒：只允許公司帳號登入 ip=%s 視窗內失敗次數=%s", ip, auth.failure_count(ip, now))
        return RedirectResponse(f"/login?error=sso_only{err_q}", status_code=303)
    logger.warning(
        "登入失敗 ip=%s 帳號存在=%s 視窗內失敗次數=%s",
        ip,
        result.reason == "bad_password",
        auth.failure_count(ip, now),
    )
    return RedirectResponse(f"/login?error=1{err_q}", status_code=303)


@router.post("/logout")
async def logout(request: Request):
    session = auth.parse_token(request.cookies.get(auth.COOKIE_NAME), int(time.time()))
    if session is not None:
        try:
            await deps.accounts.revoke_session(session.session_id)
        except Exception:
            # cookie 照樣清掉；DB 那一列會在絕對存活上限到期後失效。
            logger.warning("登出時撤銷 session 失敗", exc_info=True)
        # 身分由 middleware 放進 request.state（/logout 不在白名單，走過完整的 session 查驗）。
        user = getattr(request.state, "user", None)
        await _event("logout", user_id=getattr(user, "id", None), session_id=session.session_id,
                     ip=auth.client_ip(request), user_agent=_ua(request))
    resp = RedirectResponse("/login", status_code=303)
    auth.clear_session_cookie(resp)
    return resp


@router.get("/api/me")
async def me(user: User = Depends(authz.current_user)):
    """目前登入的身分。前端據此顯示帳號名稱與決定要不要露出管理頁入口——
    那只是顯示；管理端點的授權一律由後端 `authz.require_admin` 判斷。

    `mfa_enrollment_required`：管理員 TOTP 強制開啟、而這位管理員還沒開 TOTP（管理端點此時一律 403
    `mfa_enrollment_required`）。前端管理後台據此改顯示 TOTP 設定（`AdminShell`）。SSO 登入的管理員改看
    `sso_mfa_required`（`web/authz.py`）。"""
    return {
        "id": user.id, "username": user.username, "role": user.role,
        "is_super": user.is_super, "scopes": sorted(user.scopes),
        "elevated_until": user.elevated_until.isoformat() if user.is_elevated else None,
        "totp_enabled": user.totp_enabled,
        "mfa_enrollment_required": authz.mfa_enrollment_required(user),
        # 管理員 TOTP 強制政策是否作用在這個帳號上（管理員＋政策開啟）：前端據此不顯示「關閉兩步驟驗證」。
        "mfa_policy_locked": user.id is not None and accounts.admin_mfa_policy_locks(user.role),
        # 這個 session 的登入方式（password／sso）。SSO 帳號的權限提升改走 GET /login/oidc?intent=elevate。
        "auth_method": user.auth_method,
        # 管理員 TOTP 強制開啟、這位是 SSO 登入的管理員，而 IdP 這次沒有表明做過多重驗證（管理端點此時一律 403
        # `sso_mfa_required`）。前端據此提示以經過多重驗證的公司帳號重新登入。
        "sso_mfa_required": authz.sso_mfa_required(user),
    }
