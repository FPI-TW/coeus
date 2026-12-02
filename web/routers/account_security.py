"""自助帳號安全（/api/me/*）：兩步驟驗證（TOTP）的開啟／確認／關閉，以及任何使用者都能用的權限提升。

與 `/api/admin/*` 分開：這裡每個登入的人都能打（middleware 已確認登入，`authz.current_user` 取身分），
只能動**自己的**帳號。規則（已啟用不能覆蓋 secret、確認才啟用、時間步不可重用）都在
`app/services/accounts.py`，這裡只做 HTTP 轉換；呼叫一律經 `deps.accounts`（測試的替換點）。

權限提升（`POST /api/me/elevate`）的實作與 `POST /api/admin/elevate` 共用，在 `web/elevation.py`。

開發模式免登入（`accounts.DEV_USER`，id=None）沒有真的帳號：TOTP 端點回 400 `dev_mode`。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.services.accounts import (
    AccountDeletedError,
    AccountError,
    InvalidInputError,
    MfaPolicyLockedError,
    TotpStateError,
    User,
    UserNotFoundError,
)
from web import authz, deps
from web.elevation import ElevateRequest, ElevateResponse, perform_elevation
from web.errors import AppError

logger = logging.getLogger(__name__)

router = APIRouter()


class TotpStatusResponse(BaseModel):
    enabled: bool
    pending: bool  # 已產生 secret、尚未輸入第一個正確的驗證碼


class TotpSetupResponse(BaseModel):
    secret: str  # 只在這一次回傳；驗證器 App 可手動輸入
    otpauth_uri: str


class TotpCodeRequest(BaseModel):
    code: str = Field(..., max_length=32)


# ── 輔助函式一律放在所有 @router.* 裝飾器之上（夾在中間會讓端點回 422）──────────

_STATUS = (
    (UserNotFoundError, 404, "not_found"),
    (AccountDeletedError, 409, "account_deleted"),
    (TotpStateError, 409, "totp_state"),
    (MfaPolicyLockedError, 403, "mfa_policy_locked"),
    (InvalidInputError, 400, "invalid_input"),
)


def _http_error(exc: AccountError) -> AppError:
    for cls, status, code in _STATUS:
        if isinstance(exc, cls):
            return AppError(status, code, str(exc))
    return AppError(400, "bad_request", str(exc))


def _own_id(user: User) -> str:
    if user.id is None:
        raise AppError(400, "dev_mode", "開發模式免登入沒有真的帳號，無法設定兩步驟驗證")
    return user.id


@router.post("/api/me/elevate", response_model=ElevateResponse)
async def elevate_me(body: ElevateRequest, request: Request, actor: User = Depends(authz.current_user)):
    """任何登入的使用者：重新驗證密碼（開了 TOTP 的帳號＋驗證碼），取得 10 分鐘的權限提升。"""
    return await perform_elevation(request, actor, body.password, body.code)


@router.get("/api/me/totp", response_model=TotpStatusResponse)
async def totp_status(user: User = Depends(authz.current_user)):
    try:
        status = await deps.accounts.totp_status(_own_id(user))
    except AccountError as exc:
        raise _http_error(exc) from exc
    return TotpStatusResponse(enabled=status.enabled, pending=status.pending)


@router.post("/api/me/totp/setup", response_model=TotpSetupResponse)
async def totp_setup(user: User = Depends(authz.current_user)):
    """產生新的 secret（尚未啟用）；已啟用時 409 `totp_state`（要換裝置請先關閉）。"""
    try:
        setup = await deps.accounts.begin_totp_setup(_own_id(user))
    except AccountError as exc:
        raise _http_error(exc) from exc
    logger.info("TOTP 設定開始 user=%s", user.username)
    return TotpSetupResponse(secret=setup.secret, otpauth_uri=setup.otpauth_uri)


@router.post("/api/me/totp/confirm", response_model=TotpStatusResponse)
async def totp_confirm(body: TotpCodeRequest, user: User = Depends(authz.current_user)):
    """輸入驗證器 App 顯示的第一個碼；正確才啟用（400 `bad_totp`）。"""
    try:
        ok = await deps.accounts.confirm_totp(_own_id(user), body.code)
    except AccountError as exc:
        raise _http_error(exc) from exc
    if not ok:
        raise AppError(400, "bad_totp", "驗證碼不正確，請確認手機時間正確後輸入目前顯示的碼")
    logger.info("TOTP 已啟用 user=%s", user.username)
    return TotpStatusResponse(enabled=True, pending=False)


@router.post("/api/me/totp/disable", response_model=TotpStatusResponse,
             dependencies=[Depends(authz.require_elevated)])
async def totp_disable(user: User = Depends(authz.current_user)):
    """關閉自己的兩步驟驗證；需要近 10 分鐘內重新驗證過（403 `elevation_required`）。

    管理員 TOTP 強制開啟時，管理員一律 403 `mfa_policy_locked`（規則在 `accounts.disable_totp`）。
    """
    uid = _own_id(user)
    try:
        await deps.accounts.disable_totp(uid, actor_id=uid)
    except AccountError as exc:
        raise _http_error(exc) from exc
    logger.info("TOTP 已關閉 user=%s", user.username)
    return TotpStatusResponse(enabled=False, pending=False)
