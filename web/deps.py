# web/deps.py
"""web 層的共用 helper、設定，與可 mock 的服務依賴面。拆分 web/server.py 的地基。

## 存取方式：一律走模組物件，不要 `from web.deps import X`

路由模組請寫：

    from web import deps
    ...
    if not deps._valid_uuid(x): ...

而不是 `from web.deps import _valid_uuid`。

理由是測試以 `deps.X = fake` 覆寫來注入假物件。`from web.deps import X` 會在
import 當下把值複製進該模組自己的命名空間，之後改 `web.deps.X` 對它無效——
patch 會**安靜落空**（不是報錯，是測試照樣綠但根本沒 patch 到）。這正是原本
所有綁定都擠在 web/server.py 時、拆分會踩到的坑。

## 為什麼這裡自己載 .env

web/auth.py 與 app.services.db 在 import 時就讀環境變數（session 簽章金鑰、DB
連線字串），所以 .env 必須早於它們被載入。原本這個順序只由 web/server.py 開頭的
load_env_file 保證；一旦路由模組可以被獨立 import（拆分後必然如此），先碰到它們的
那條路徑就會拿到預設值——簽章金鑰變成隨機值、DB 連到預設庫，而且沒有任何錯誤。

load_env_file 預設 override=False（只填未存在的鍵），重複呼叫無副作用，故這裡
直接自備一份，讓任何 import 順序都安全，而不是依賴呼叫端的紀律。

驗證這件事時注意：**git worktree 內沒有 .env**（它被 gitignore，不隨 worktree
複製），load_env_file 遇不到檔案會直接 return，於是「先 import deps」與「不 import
deps」的結果一樣——看起來像機制無效，其實只是沒檔案可載。要在 worktree 裡驗，得先
把 .env 複製進來。
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid as _uuidlib
from contextlib import suppress as _suppress
from pathlib import Path

from app.env_loader import load_env_file

# 見 docstring：不可假設 web/server.py 已先載過。
load_env_file(Path(__file__).resolve().parents[1] / ".env")


STATIC_DIR = Path(__file__).resolve().parent / "static"


def _sse(event: str, data: object) -> str:
    """組一個 SSE 事件框（event + json data）。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


SSE_HEARTBEAT_INTERVAL = float(os.getenv("SSE_HEARTBEAT_INTERVAL", "20"))

# 檢索查詢字串的長度上限：`/api/search` 與對外的 `/external/v1/search` 收同一個值。
SEARCH_QUERY_MAX_CHARS = 500


async def _with_heartbeat(gen, interval: float = SSE_HEARTBEAT_INTERVAL):
    """事件之間插入 SSE 註解心跳，避免長靜默被反向代理切斷連線。

    nginx 的 proxy_read_timeout 是 60s（deploy/nginx.conf），但問答路徑有超過它的
    靜默窗：agentic 多輪檢索（含 rerank）與網搜可達 60s+ 完全無事件。缺了心跳，
    連線會在生成中途被 nginx 切斷。

    這條路徑本機看不到：單元測試不走 HTTP、開發時
    直連 :8097 也繞過 nginx——只有經 Cloudflare Tunnel + nginx 的實際使用者會遇到，
    且表現為「生成到一半連線就斷」，容易被誤認為偶發網路問題。

    心跳是 SSE 註解行（`: ...`）：前端 readSSE.parseFrame 對無 `data:` 欄位的框回
    null 而略過，故對既有事件契約零影響。
    """
    it = gen.__aiter__()
    pending: asyncio.Task | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(it.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield ": keep-alive\n\n"
                continue
            task, pending = pending, None
            try:
                yield task.result()
            except StopAsyncIteration:
                return
    finally:
        # 用戶端中斷時，先收掉尚未完成的 __anext__，再讓底層產生器跑自己的 finally
        # （LLM 串流靠它關閉底層連線或子程序）。
        if pending is not None:
            pending.cancel()
            with _suppress(BaseException):
                await pending
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            await aclose()


def _valid_uuid(s) -> bool:
    """路徑/請求體帶進來的 id 是否為合法 UUID。

    ask / qa_versions 兩組都用它擋非法 id。拆分時若把它跟著其中一組
    搬走，另一組會 NameError——qa_versions 那條的覆蓋由
    tests/test_pre_split_guards.py 補上。
    """
    try:
        _uuidlib.UUID(str(s))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


# ── 服務層依賴面：web 層唯一可被 mock 的外部呼叫集合 ──────────────────────
#
# 路由 handler 一律以 deps.X(...) 呼叫這些；測試一律 patch web.deps.X。
# 集中在此的目的：拆分成 router 模組後，這些函式被跨模組使用（handler 在 router
# 模組、實作在 app.services），patch 目標必須是雙方都看得到的單一位置＝web.deps。
# 若讓各 router 各自 `from app.services import X`，就回到 from-import 陷阱：
# `web.deps.X = fake` 改不到 router 內部那份綁定，patch 安靜落空。
#
# 只放「測試會 mock 的服務函式」；純資料轉換（source_display / clean_text /
# MARKETS 等，測試不 mock）仍由各處直接 import，不進這裡。
# 帳號服務以「模組物件」整個放進依賴面：middleware、登入頁與管理端點都呼叫
# deps.accounts.X，測試只要換掉這一個名字（tests/fake_accounts.py）就整組接管。
# 研報隱藏／恢復的管理端（web/routers/admin_reports.py）同理：deps.report_visibility.X。
# 監控投影的唯讀查詢（web/routers/admin_monitoring.py）同理：deps.ops_monitoring.X。
# 資料健康與 LLM 用量（web/routers/admin_data_health.py）同理：deps.data_health.X、deps.llm_usage.X。
# 診斷快照（web/routers/admin_diagnostics.py）同理：deps.diagnostics.snapshot。
# 檢索回歸（web/routers/admin_retrieval_regression.py）同理：deps.retrieval_regression.X。
# 研報上傳的收檔與查詢（web/routers/admin_uploads.py）同理：deps.upload_intake.X；審核同理：deps.upload_review.X。
# DB 快照、慢查詢、趨勢與事件趨勢（web/routers/admin_db.py、admin_monitoring.py）同理：deps.db_insights.X。
# 每人配額（ask.py、admin_exports.py 的計數，admin_quota.py、me_quota.py 的查詢與覆寫）同理：deps.quota.X。
# API 用戶端（對外 API 的認證 web/external_auth.py 與管理端 web/routers/admin_api_clients.py）同理：deps.api_clients.X。
from app.services import (  # noqa: E402
    accounts,
    api_clients,
    data_health,
    db_insights,
    diagnostics,
    llm_usage,
    ops_monitoring,
    quota,
    retrieval_regression,
    upload_intake,
    upload_review,
)
from app.services import visibility as report_visibility  # noqa: E402
from app.services.answer import (  # noqa: E402
    answer_question,
    conversation_is_foreign,
    delete_qa,
    list_qa_versions,
    log_stopped_qa,
    qa_is_foreign,
)
from app.services.brief import (  # noqa: E402
    fetch_by_date as fetch_brief_by_date,
)
from app.services.brief import (  # noqa: E402
    fetch_dates as fetch_brief_dates,
)
from app.services.brief import (  # noqa: E402
    fetch_latest as fetch_latest_brief,
)
from app.services.brief import (  # noqa: E402
    fetch_reports_by_ids as fetch_brief_reports,
)
from app.services.brief import (  # noqa: E402
    fetch_window_mix as fetch_brief_window_mix,
)
from app.services.db import SessionFactory  # noqa: E402
from app.services.embed import embed_query_cached, embed_texts  # noqa: E402
from app.services.radar import (  # noqa: E402
    fetch_broker_coverage_counts,
    fetch_broker_signals,
    fetch_catalog_facets,
    fetch_coverage_counts,
    fetch_instrument_signals,
    fetch_recent_rating_changes,
    fetch_signals_for_instruments,
    list_radar_instruments,
)
from app.services.reading.queries import (  # noqa: E402
    fetch_chunk_content,
    fetch_doc,
    fetch_instrument_names,
    fetch_report_id,
    fetch_signals,
    fetch_similar,
    fetch_takeaways,
)
from app.services.rerank import warmup as rerank_warmup  # noqa: E402
from app.services.retrieval import hybrid_search, rank_reports  # noqa: E402

# ── 依賴面的完整清單 ────────────────────────────────────────────────────────
#
# 這裡不是為了 `from web.deps import *`（沒人這樣用，也不該這樣用——見檔頭）。
# 它有兩個作用：
#
# 1. 把「本模組是 re-export hub」從註解慣例變成程式碼契約。上面那些 import 在
#    本檔內一個都沒被使用，純粹是為了給 router 與測試一個共同的 patch 位置；
#    沒有 `__all__` 時，任何 linter 都會判定它們是死 import 而建議刪掉——刪掉
#    的後果是 router 的 `deps.X` 全部 AttributeError。
# 2. 反過來當成清單：新增依賴面符號時漏加在這裡不會壞，但 diff 會看得出來
#    「有人加了東西卻沒宣告」。
__all__ = [
    "SSE_HEARTBEAT_INTERVAL",
    "STATIC_DIR",
    "SessionFactory",
    "_sse",
    "_valid_uuid",
    "_with_heartbeat",
    "accounts",
    "answer_question",
    "api_clients",
    "conversation_is_foreign",
    "data_health",
    "db_insights",
    "diagnostics",
    "delete_qa",
    "embed_query_cached",
    "embed_texts",
    "fetch_brief_by_date",
    "fetch_brief_dates",
    "fetch_brief_reports",
    "fetch_brief_window_mix",
    "fetch_broker_coverage_counts",
    "fetch_broker_signals",
    "fetch_catalog_facets",
    "fetch_chunk_content",
    "fetch_coverage_counts",
    "fetch_doc",
    "fetch_report_id",
    "fetch_instrument_names",
    "fetch_instrument_signals",
    "fetch_latest_brief",
    "fetch_recent_rating_changes",
    "fetch_signals",
    "fetch_signals_for_instruments",
    "fetch_similar",
    "fetch_takeaways",
    "hybrid_search",
    "list_qa_versions",
    "list_radar_instruments",
    "llm_usage",
    "log_stopped_qa",
    "ops_monitoring",
    "qa_is_foreign",
    "quota",
    "rank_reports",
    "report_visibility",
    "rerank_warmup",
    "retrieval_regression",
    "upload_intake",
    "upload_review",
]
