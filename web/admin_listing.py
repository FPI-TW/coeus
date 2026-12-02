# web/admin_listing.py
"""管理清單與它的 CSV 匯出共用的查詢參數與列轉換。

清單端點（`web/routers/admin.py` 的稽核、`web/routers/admin_monitoring.py` 的排程工作與事件）與匯出
（`web/routers/admin_exports.py`）收同一組參數、交同一種列，畫面上的篩選與下載的內容才對得上。放在 router
之外是因為 router 之間不互相 import（`tests/test_router_imports.py` 守）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Literal

from fastapi import Query
from pydantic import BaseModel, StringConstraints

from app.services.accounts import AUDIT_PREFIX_MAX_CHARS, AUDIT_PREFIX_MAX_COUNT, AUDIT_PREFIX_PATTERN
from app.services.ops_monitoring import resolve_window
from web.errors import AppError

# 稽核清單的 action 前綴篩選（`prefix=user.&prefix=ops.`，可重複）。規則的唯一定義在 accounts.py。
AuditPrefix = Annotated[
    str, StringConstraints(min_length=1, max_length=AUDIT_PREFIX_MAX_CHARS, pattern=AUDIT_PREFIX_PATTERN),
]
AUDIT_PREFIX_QUERY = Query(
    None, max_length=AUDIT_PREFIX_MAX_COUNT, description="只列 action 以其中任一個開頭的紀錄（可重複）",
)
AUDIT_EXCLUDE_PREFIX_QUERY = Query(
    None, max_length=AUDIT_PREFIX_MAX_COUNT, description="不列 action 以其中任一個開頭的紀錄（可重複）",
)

# 與 revision 0005 的 CHECK 逐字一致。
JobState = Literal["running", "finished", "lost"]
ExecMainCode = Literal["exited", "killed", "dumped"]
# 與 revision 0006 的 CHECK 逐字一致；前端 zod 型別由 gen_admin_client.py 從這裡產生。
IncidentStatus = Literal["firing", "resolved", "lost"]


class JobItem(BaseModel):
    host: str
    unit: str
    service: str | None = None
    invocation_id: str
    state: JobState
    started_at: str
    finished_at: str | None = None
    duration_seconds: float | None = None
    result: str | None = None
    exit_status: int | None = None
    exec_main_code: ExecMainCode | None = None
    last_seen_at: str


def iso(v) -> str | None:
    return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v is not None else None)


def window(since: datetime | None, until: datetime | None, default: timedelta,
           maximum: timedelta, *, now: datetime | None = None) -> tuple[datetime, datetime]:
    since, until = resolve_window(since, until, default, now=now)
    if since > until:
        raise AppError(400, "invalid_params", "since 不可晚於 until")
    if until - since > maximum:
        raise AppError(400, "invalid_params", f"時間範圍最多 {maximum.days} 天")
    return since, until


def job_item(row: dict) -> JobItem:
    started, finished = row["started_at"], row.get("finished_at")
    duration = (finished - started).total_seconds() if finished is not None else None
    return JobItem(**{**row, "started_at": iso(started), "finished_at": iso(finished),
                      "last_seen_at": iso(row["last_seen_at"]), "duration_seconds": duration})


def incident_row(row: dict) -> dict:
    opened, resolved = row["opened_at"], row.get("resolved_at")
    return {**row, "opened_at": iso(opened), "last_event_at": iso(row["last_event_at"]),
            "resolved_at": iso(resolved),
            "duration_seconds": (resolved - opened).total_seconds() if resolved is not None else None}
