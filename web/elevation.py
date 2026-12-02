# web/elevation.py
"""權限提升（重新驗證）：`POST /api/me/elevate` 與 `POST /api/admin/elevate` 共用的請求／回應模型與實作。

放在 router 之外是因為 router 之間不互相 import（`tests/test_router_imports.py` 守）；兩支端點分別在
`web/routers/account_security.py` 與 `web/routers/admin.py`。

一般使用者關閉 TOTP 也需要「近 10 分鐘內在這個 session 重新驗證過」，但打不到限管理員的
`/api/admin/elevate`，所以有 `/api/me/elevate`。帳號開了 TOTP 時兩者都要驗證碼；密碼正確卻沒給驗證碼回 403
`totp_required`（不計入失敗限流），前端據此補問驗證碼。

權限提升的結果也寫登入事件（`research.auth_event` 的 `elevate.success`／`elevate.failure`，經 fail-open 的
`security_ops.record_event`；被每 IP 限流擋下的只在記憶體計數，同登入）。失敗事件的 reason：沒給驗證碼時是
`bad_password`，給了驗證碼時是 `bad_credentials`（服務層只回「不通過」，分不出是密碼還是驗證碼錯）。
`/healthz/security` 依「視窗內權限提升失敗數」告警。
"""
from __future__ import annotations

import logging
import time

from fastapi import Request
from pydantic import BaseModel, Field

from app.services import security_ops
from app.services.accounts import TotpRequiredError, User
from web import auth, deps
from web.errors import AppError

logger = logging.getLogger(__name__)


class ElevateRequest(BaseModel):
    password: str = Field(..., max_length=1024)
    code: str | None = Field(None, max_length=32)  # 帳號開了 TOTP 時必填


class ElevateResponse(BaseModel):
    elevated_until: str


async def perform_elevation(request: Request, actor: User, password: str, code: str | None) -> ElevateResponse:
    """重新驗證密碼（＋TOTP），取得 10 分鐘、綁在目前 session 的權限提升。與登入共用每 IP 失敗限流。"""
    if actor.is_elevated and actor.id is None:  # 開發模式免登入：沒有 session，本來就視為已提升
        return ElevateResponse(elevated_until=actor.elevated_until.isoformat() if actor.elevated_until else "")
    ip, now = auth.client_ip(request), int(time.time())
    if auth.is_locked(ip, now):
        await security_ops.note_throttled(deps.accounts, security_ops.LOCKED_TALLY, ip)
        raise AppError(429, "rate_limited", "嘗試次數過多，請稍後再試")
    session_id = getattr(request.state, "session_id", None)
    try:
        until = await deps.accounts.elevate_session(session_id, password, code) if session_id else None
    except TotpRequiredError as exc:
        raise AppError(403, "totp_required", str(exc)) from exc
    ua = request.headers.get("user-agent")
    if until is None:
        auth.record_failure(ip, now)
        await security_ops.record_event(deps.accounts, "elevate.failure",
                                        reason="bad_credentials" if code else "bad_password",
                                        user_id=actor.id, session_id=session_id, ip=ip, user_agent=ua)
        logger.warning("權限提升失敗 user=%s ip=%s（第 %s 次）", actor.username, ip, auth.failure_count(ip, now))
        raise AppError(403, "bad_password", "密碼或驗證碼不正確" if code else "密碼不正確")
    auth.reset(ip)
    await security_ops.record_event(deps.accounts, "elevate.success", user_id=actor.id, session_id=session_id, ip=ip,
                                    user_agent=ua)
    logger.info("權限提升 user=%s", actor.username)
    return ElevateResponse(elevated_until=until.isoformat() if hasattr(until, "isoformat") else str(until))
