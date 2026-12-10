"""集中設定：一次讀取 ASK_*/REPORT_* 環境變數。

各服務模組保留原常數名，改由 get_settings() 取值，避免同一 env 在多檔重複讀取
（如 ASK_DENSE_SCAN 原本 answer.py 與 report.py 各定義一次）。retrieval.py 的
非-env 字面量（BAND_WIDTH 等）不在此收斂範圍（見 M6）。
"""

import logging
import math
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from app.services.llm_models import (
    DEFAULT_PROVIDER,
    TASK_ASK_ANSWER,
    TASK_ASK_CONDENSE,
    TASK_ASK_INTENT,
    TASK_ASK_WEB,
    TASK_FAITHFULNESS,
    TASK_QA_PLANNER,
    default_model,
    provider,
    resolve_model,
)


def _flag(name: str, default: str) -> bool:
    return os.getenv(name, default) not in ("0", "false", "False", "")


_LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")


def _log_level(name: str, default: str) -> str:
    """log level 名稱；未知值退回預設並警告。

    刻意不讓 typo 靜默生效：打錯成 `LOG_LEVEL=info0` 若原樣傳進 dictConfig 會拋
    ValueError，而它發生在 web/server.py 的 import 期——app 起不來且訊息晦澀。
    """
    v = (os.getenv(name, default) or "").strip().upper()
    if v not in _LOG_LEVELS:
        logging.getLogger(__name__).warning(
            "%s=%r 不是合法 log level（可用：%s），退回 %s",
            name, v, "/".join(_LOG_LEVELS), default,
        )
        return default
    return v


_LOG_FORMATS = ("text", "json")


def _log_format() -> str:
    """日誌格式（`LOG_FORMAT`）：text＝現行的一行文字（systemd 主機的預設）；json＝每行一個 JSON 物件到 stdout
    （容器映像的預設，`deploy/container/Dockerfile` 的 ENV）。未知值退回 text 並警告——與 `_log_level` 同理，
    不讓 typo 在 import 期讓 web 起不來。欄位與遮罩見 `app/logging_setup.py`。"""
    v = (os.getenv("LOG_FORMAT") or "text").strip().lower()
    if v not in _LOG_FORMATS:
        logging.getLogger(__name__).warning(
            "LOG_FORMAT=%r 不是合法值（可用：%s），退回 text", v, "/".join(_LOG_FORMATS))
        return "text"
    return v


DEFAULT_METRICS_CIDRS = ("127.0.0.1/32", "::1/128")


def _metrics_cidrs() -> tuple[str, ...]:
    """`GET /metrics` 接受的對端位址（`METRICS_ALLOWED_CIDRS`，逗號分隔 CIDR）。沒設＝只收本機（loopback）。

    無效的項目略過並警告；**全部無效時是空清單＝誰都不收**（fail-closed：打錯的允許清單不能變成全開）。
    判定在 `web/metrics.py` 的 `access_allowed`。
    """
    import ipaddress

    raw = os.getenv("METRICS_ALLOWED_CIDRS")
    if raw is None or not raw.strip():
        return DEFAULT_METRICS_CIDRS
    out: list[str] = []
    for part in raw.split(","):
        v = part.strip()
        if not v:
            continue
        try:
            net = str(ipaddress.ip_network(v, strict=False))
        except ValueError:
            logging.getLogger(__name__).warning("忽略無效的 METRICS_ALLOWED_CIDRS 項目：%r", v)
            continue
        if net not in out:
            out.append(net)
    return tuple(out)


_EXTRACTORS = ("pypdf", "pdfplumber")
_OBJECT_STORAGE_MODES = ("local", "hybrid", "r2")


def _extractor(name: str, default: str) -> str:
    """抽取器名稱；未知值退回預設並警告。

    理由：`EXTRACTOR=pdfplumbr` 這種 typo 若靜默生效，生產會在
    沒有任何訊息的情況下切回或切走一條抽取路徑，而兩條路徑的 full_text 不同、
    extraction_version 也不同——之後的回填會把它們當成兩個版本各自處理。
    """
    v = (os.getenv(name, default) or "").strip().lower()
    if v not in _EXTRACTORS:
        logging.getLogger(__name__).warning(
            "%s=%r 不是合法抽取器（可用：%s），退回 %s",
            name, v, "/".join(_EXTRACTORS), default,
        )
        return default
    return v


def _object_storage_mode() -> str:
    """物件儲存模式；啟用 R2 時缺任一必要設定即拒絕啟動。"""
    mode = (os.getenv("OBJECT_STORAGE_MODE", "local") or "").strip().lower()
    if mode not in _OBJECT_STORAGE_MODES:
        raise ValueError(f"OBJECT_STORAGE_MODE 必須是 {'|'.join(_OBJECT_STORAGE_MODES)}，目前為 {mode!r}")
    if mode != "local":
        missing = [
            key for key in ("R2_ENDPOINT_URL", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
            if not (os.getenv(key) or "").strip()
        ]
        if missing:
            raise ValueError(f"OBJECT_STORAGE_MODE={mode} 需要設定：{', '.join(missing)}")
    return mode


def _r2_presign_ttl() -> int:
    """Private presigned links are bearer credentials and must never outlive one hour."""
    raw = os.getenv("R2_PRESIGN_TTL_SECONDS", "3600")
    try:
        ttl = int(raw)
    except ValueError as exc:
        raise ValueError("R2_PRESIGN_TTL_SECONDS 必須是 1..3600 的整數") from exc
    if not 1 <= ttl <= 3600:
        raise ValueError("R2_PRESIGN_TTL_SECONDS 必須介於 1..3600 秒")
    return ttl


def _external_file_url_ttl() -> int:
    """對外 API 原檔連結（presign）的有效期：比站內更短，界線同樣 fail-closed。

    presign 是持有即可下載的憑證，交給 API 用戶端後我們收不回來；預設 600 秒夠對方
    拿到就下載，下限 60 秒避免設錯成幾秒讓連結還沒用就失效。超出範圍或不是整數就
    拒絕啟動（同 `_r2_presign_ttl`），不靜默退回預設——憑證壽命打錯字不能變成另一個值。
    """
    raw = os.getenv("EXTERNAL_FILE_URL_TTL_SECONDS", "600")
    try:
        ttl = int(raw)
    except ValueError as exc:
        raise ValueError("EXTERNAL_FILE_URL_TTL_SECONDS 必須是 60..3600 的整數") from exc
    if not 60 <= ttl <= 3600:
        raise ValueError("EXTERNAL_FILE_URL_TTL_SECONDS 必須介於 60..3600 秒")
    return ttl



def _positive_float(name: str, default: float) -> float:
    """正數秒數；空值、非數字、nan／inf 或 ≤0 退回預設並警告。

    0 會讓每一次呼叫都立刻逾時；`float()` 收 `"nan"`／`"inf"`，而 nan 進 `asyncio.timeout_at`
    時每個比較都為假，每則回答吐第一段就被當成到期截斷。
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not math.isfinite(value) or value <= 0:
        logging.getLogger(__name__).warning("%s=%r 不是正數，退回 %g", name, raw, default)
        return default
    return value


def _positive_int(name: str, default: int, *, upper: int | None = None) -> int:
    """正整數；空值、非整數、≤0 或超過 upper 退回預設並警告（同 `_positive_float` 的理由：拼錯不可靜默變 0）。"""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0 or (upper is not None and value > upper):
        logging.getLogger(__name__).warning("%s=%r 不是合法的正整數，退回 %d", name, raw, default)
        return default
    return value


# 維運代理（ops_agent/）每個環境固定的 socket 路徑。與 `ops_agent/protocol.py` 的 `CANONICAL_SOCKETS`
# 逐字相同（tests/test_admin_ops_api.py 釘住）；這裡不 import ops_agent，是為了讓設定層不依賴代理套件。
_OPS_SOCKETS = {
    "production": "/run/report-mark-ops/agent.sock",
    "staging": "/run/report-mark-ops-staging/agent.sock",
    "development": "/run/report-mark-ops-dev/agent.sock",
}


def _ops_agent_environment() -> str:
    """web 要操作的環境。未知值不退回 production，而是回空字串＝停用（維運端點回 503）：

    寧可看不到，也不要讓拼錯的 dev 設定默默去讀生產的代理。
    """
    raw = (os.getenv("OPS_AGENT_ENVIRONMENT") or "production").strip().lower()
    if raw not in _OPS_SOCKETS:
        logging.getLogger(__name__).warning(
            "OPS_AGENT_ENVIRONMENT=%r 不是合法環境（可用：%s），維運代理停用", raw, "/".join(_OPS_SOCKETS))
        return ""
    return raw


def _ops_agent_socket(environment: str) -> str:
    """有設 OPS_AGENT_SOCKET 就用它（本機冒煙的臨時 socket）；否則用該環境的固定路徑。"""
    return (os.getenv("OPS_AGENT_SOCKET") or "").strip() or _OPS_SOCKETS.get(environment, "")


_BEACON_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")


def _beacon_name(name: str) -> str:
    """主機信標的名稱（R2 key 的一段）。不合法＝空字串＝停用並警告：

    拼錯不可變成寫到別的 key、或默默監看一個不存在的信標。
    """
    raw = (os.getenv(name) or "").strip().lower()
    if raw and not _BEACON_NAME.fullmatch(raw):
        logging.getLogger(__name__).warning(
            "%s=%r 不是合法名稱（小寫英數與 -，字母開頭，最長 40），視為未設定", name, raw)
        return ""
    return raw


def _ratio(name: str, default: float) -> float:
    """(0, 1] 之間的比例；空值、非數字、nan 或超出範圍退回預設並警告（門檻打錯不可變成永遠不告警）。"""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not 0 < value <= 1:
        logging.getLogger(__name__).warning("%s=%r 不在 (0, 1]，退回 %g", name, raw, default)
        return default
    return value


def _int_at_least(name: str, default: int, minimum: int) -> int:
    """整數且不小於 minimum；空值、非整數或太小退回預設並警告。"""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = minimum - 1
    if value < minimum:
        logging.getLogger(__name__).warning("%s=%r 不是 ≥%d 的整數，退回 %d", name, raw, minimum, default)
        return default
    return value


# 問答抽查逾時的預設值（見 `_load` 裡 ask_faithfulness_timeout 的註解）。
ASK_FAITHFULNESS_TIMEOUT_HTTP = 90.0


def _ask_faithfulness_timeout() -> float:
    """`ASK_FAITHFULNESS_TIMEOUT` 有設就用它；沒設時 90（依據見 `_load` 的註解）。空字串視同未設。"""
    raw = (os.getenv("ASK_FAITHFULNESS_TIMEOUT") or "").strip()
    if raw:
        return float(raw)
    return ASK_FAITHFULNESS_TIMEOUT_HTTP


# 管理員 TOTP 強制（使用者定案 10）只認這幾個「明確關閉」的寫法；其餘一律視為開啟。
_MFA_OFF_VALUES = frozenset({"0", "false", "no", "off"})
_MFA_ON_VALUES = frozenset({"1", "true", "yes", "on"})


def _admin_mfa_required() -> bool:
    """`ADMIN_MFA_REQUIRED`：管理員 TOTP 全域強制，**預設關**（2026-10-07 使用者決定：現階段只依個人設定開關）。

    只有明確寫成 1／true／yes／on（不分大小寫、去前後空白）才開啟；沒設、空字串、0／false／no／off 都是關閉，
    無法辨識的值記 warning 後也視為關閉（維持現狀，不會意外把管理員擋在門外）。刻意不做成 DB 功能旗標：
    要啟用全域強制是部署層級的決定，改環境檔並重啟 web（app/services/feature_flags.py 的 docstring）。
    """
    raw = (os.getenv("ADMIN_MFA_REQUIRED") or "").strip().lower()
    if raw and raw not in _MFA_OFF_VALUES and raw not in _MFA_ON_VALUES:
        logging.getLogger(__name__).warning("ADMIN_MFA_REQUIRED=%r 不是可辨識的值，視為關閉", raw)
    return raw in _MFA_ON_VALUES


def _faithfulness_min() -> float:
    """數值主張支持率門檻。新名 FAITHFULNESS_MIN 優先；缺值時退回舊名 REPORT_FAITHFULNESS_MIN。"""
    v = os.getenv("FAITHFULNESS_MIN")
    if v is None or not v.strip():
        v = os.getenv("REPORT_FAITHFULNESS_MIN", "0.9")
    return float(v)


# ── OIDC 單一登入（app/services/oidc.py、web/routers/oidc_login.py）─────────────────
# RFC 8176 的 `mfa`／`mca`，加上 ADFS 的多重驗證 URI。Entra ID、Okta 會在 amr 帶 `mfa`；Keycloak 預設不送 amr，
# 改用 OIDC_MFA_ACR 對它的 acr（LoA）值。
_OIDC_DEFAULT_MFA_AMR = ("mfa", "mca", "http://schemas.microsoft.com/claims/multipleauthn")


def _csv(name: str, *, lower: bool = False) -> tuple[str, ...]:
    """逗號分隔的清單：去空白、去重、保留順序。"""
    raw = os.getenv(name) or ""
    out: list[str] = []
    for part in raw.split(","):
        v = part.strip()
        if lower:
            v = v.lower()
        if v and v not in out:
            out.append(v)
    return tuple(out)


def _strict_flag(name: str) -> bool:
    """只有明確的 1／true／yes／on 才開（與 ADMIN_MFA_REQUIRED 同一組值）；其餘一律關，無法辨識的值記 warning。

    不用 `_flag`：它把 `off`、`no` 當成開。這裡的旗標開錯方向就是放寬（綁定既有帳號、信任 IdP 的 MFA）。
    """
    raw = (os.getenv(name) or "").strip().lower()
    if raw and raw not in _MFA_OFF_VALUES and raw not in _MFA_ON_VALUES:
        logging.getLogger(__name__).warning("%s=%r 不是可辨識的值，視為關閉", name, raw)
    return raw in _MFA_ON_VALUES


def _https_or_loopback(name: str, value: str) -> None:
    """issuer 與 redirect URI 必須是 https；只有本機開發（localhost／127.0.0.1／::1）可以用 http。"""
    parts = urlsplit(value)
    loopback = (parts.hostname or "") in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ValueError(f"{name} 必須是 https 網址（本機開發才可用 http://localhost），目前為 {value!r}")
    if not parts.hostname or parts.query or parts.fragment:
        raise ValueError(f"{name} 必須是不帶查詢字串與片段的完整網址，目前為 {value!r}")


@dataclass(frozen=True)
class OidcSettings:
    """OIDC 單一登入的設定。`issuer` 空字串＝沒有設定，登入行為與沒有這個功能時完全一樣。

    `client_secret` 不進 repr（Settings 被印進日誌時不外流）。各欄的語意見 `.env.example` 的 OIDC 段。
    """

    issuer: str = ""
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    redirect_uri: str = ""
    scopes: tuple[str, ...] = ("openid", "email", "profile")
    username_claim: str = "preferred_username"
    allowed_domains: tuple[str, ...] = ()
    link_by_username: bool = False
    sso_only: bool = False
    break_glass_users: tuple[str, ...] = ()
    mfa_amr: tuple[str, ...] = _OIDC_DEFAULT_MFA_AMR
    mfa_acr: tuple[str, ...] = ()
    assume_idp_mfa: bool = False
    clock_skew_seconds: int = 120

    @property
    def enabled(self) -> bool:
        return bool(self.issuer)

    def is_break_glass(self, username: str) -> bool:
        return (username or "").strip().lower() in self.break_glass_users


def _oidc_settings() -> OidcSettings:
    """讀 OIDC_*。issuer 有設時其餘必要項缺一就拒絕啟動（與 R2 同一個態度：設了一半比沒設更危險）。

    `OIDC_SSO_ONLY` 不依賴 issuer：沒設 issuer 卻開了只允許 SSO，結果是只有緊急管理員能登入——
    寧可擋住，也不要因為 issuer 拼錯就靜默放回所有本地帳號。
    """
    issuer = (os.getenv("OIDC_ISSUER") or "").strip()
    sso_only = _strict_flag("OIDC_SSO_ONLY")
    break_glass = _csv("OIDC_BREAK_GLASS_USERS", lower=True)
    if not issuer:
        if sso_only:
            logging.getLogger(__name__).error(
                "OIDC_SSO_ONLY 已開啟但 OIDC_ISSUER 沒設：只有 OIDC_BREAK_GLASS_USERS 列出的管理員能登入")
        return OidcSettings(sso_only=sso_only, break_glass_users=break_glass)
    _https_or_loopback("OIDC_ISSUER", issuer)
    client_id = (os.getenv("OIDC_CLIENT_ID") or "").strip()
    redirect_uri = (os.getenv("OIDC_REDIRECT_URI") or "").strip()
    missing = [k for k, v in (("OIDC_CLIENT_ID", client_id), ("OIDC_REDIRECT_URI", redirect_uri)) if not v]
    if missing:
        raise ValueError(f"OIDC_ISSUER 已設定，但缺少：{', '.join(missing)}")
    _https_or_loopback("OIDC_REDIRECT_URI", redirect_uri)
    scopes = tuple(s for s in (os.getenv("OIDC_SCOPES") or "openid email profile").split() if s)
    if "openid" not in scopes:
        scopes = ("openid", *scopes)
    username_claim = (os.getenv("OIDC_USERNAME_CLAIM") or "").strip() or "preferred_username"
    mfa_amr = _csv("OIDC_MFA_AMR") or _OIDC_DEFAULT_MFA_AMR
    return OidcSettings(
        issuer=issuer,
        client_id=client_id,
        client_secret=os.getenv("OIDC_CLIENT_SECRET") or "",
        redirect_uri=redirect_uri,
        scopes=scopes,
        username_claim=username_claim,
        allowed_domains=_csv("OIDC_ALLOWED_DOMAINS", lower=True),
        link_by_username=_strict_flag("OIDC_LINK_BY_USERNAME"),
        sso_only=sso_only,
        break_glass_users=break_glass,
        mfa_amr=mfa_amr,
        mfa_acr=_csv("OIDC_MFA_ACR"),
        assume_idp_mfa=_strict_flag("OIDC_ASSUME_IDP_MFA"),
        clock_skew_seconds=_positive_int("OIDC_CLOCK_SKEW_SECONDS", 120, upper=600),
    )


@dataclass(frozen=True)
class Settings:
    # ASK_*（answer.py）
    ask_max_reports: int
    ask_max_passages: int
    ask_max_context_chars: int
    ask_retrieval_k: int
    ask_dense_scan: int
    ask_recency_weight: float
    ask_recency_half_life_days: float
    ask_relevance_band: float
    ask_band_eps: float
    ask_fresh_factor: float
    ask_stale_factor: float
    ask_min_fresh_before_cutoff: int
    ask_relevance_floor: float
    ask_min_reports: int
    ask_stale_age_days: int
    ask_max_stale_reports: int
    # 相對時間窗（天）：以通過相關度閘、日期最新的候選研報為基準，早於「基準日 − N 天」的研報不進主答脈絡；
    # 0＝停用。問題明確問過去（answer.is_historical_question）時那一題不套用。見 answer.select_reports。
    ask_relative_window_days: int
    # 每個來源（research_report.source）最多幾篇進主答脈絡；0＝不限。名額讓給其他來源的下一篇，
    # 其他來源沒有候選時回頭補同一來源（脈絡篇數不因此變少）。rerank 候選用同一個上限。見 answer.select_reports。
    ask_max_reports_per_source: int
    # 使用者可否在問答開啟網搜（伺服器端總閘；關掉即使前端送 web=true 也不生效）。
    # 預設關：網搜沒有後端，開著只會讓時效題
    # 退回婉拒、開了網搜的主答以設定錯誤失敗（啟動自檢記 ERROR）。接上後端時才改回開。
    ask_enable_web: bool
    # 開啟網搜那一輪的主 LLM 逾時。經 /api/ask（_with_heartbeat 驅動）時語意是「第一個輸出
    # （文字或網搜標記）」的期限、不是總時限（理由見 answer.py 的 ASK_WEB_TIMEOUT 註解）：
    # 網搜可能很久才出第一個字，沿用 llm.py 的 120s 會被誤判逾時。不開網搜的路徑不受影響。
    ask_web_timeout: float
    # intent.py
    ask_intent_model: str
    ask_intent_timeout: float
    ask_condense_model: str
    ask_condense_timeout: float
    # 私有 Cloudflare R2（local 預設不建立 client，也不需要 boto3/credentials）
    object_storage_mode: str
    r2_endpoint_url: str
    r2_bucket: str
    r2_access_key_id: str
    r2_secret_access_key: str
    r2_presign_ttl_seconds: int
    # EXTRACTOR（extract.py，E1a）：pypdf＝現況；pdfplumber＝版面層。預設維持 pypdf，
    # E1d 才由 sync 鏈的環境檔切換（docs/EXTRACTION.md §9）。
    extractor: str
    # EXTRACTION_REVIEW_MIN（store.needs_review，E1b）：quality_score 低於此值標 needs_review。
    # 只標記不擋（§4.2「一律入庫，只標記不擋」）；pages_failed 非空也標，與分數無關。
    extraction_review_min: float
    # EXTRACTION_REVIEW_MIN_COVERAGE／EXTRACTION_REVIEW_MAX_GARBLED（v4，docs/EXTRACTION.md §5）：
    # 總分是加權平均、單一嚴重缺陷會被稀釋，所以逐項再看 layout_coverage 與 garbled_ratio。
    # 預設 0.30／0.02 是抽樣量出來的（coverage p5 之下、v3 全庫亂碼 >2% 僅 27 篇）。
    extraction_review_min_coverage: float
    extraction_review_max_garbled: float
    # rerank.py（M2）
    ask_rerank_enabled: bool
    ask_rerank_candidates: int
    ask_rerank_timeout: float
    rerank_model: str
    # 遠端 rerank（TEI 的 /rerank）。URL 空＝本機 CPU cross-encoder；key 為 Bearer，repr 不印
    rerank_remote_url: str
    rerank_remote_api_key: str = field(repr=False)
    # 遠端連續失敗幾次標記不可用、不可用期間隔幾秒試探一次、退回本機 CPU 時的候選數上限
    rerank_remote_failure_threshold: int
    rerank_remote_retry_seconds: float
    rerank_remote_timeout: float
    rerank_fallback_candidates: int
    # trusted_market_data.py（M4a）
    trusted_data_enabled: bool
    # agentic_qa / query_planner（M5）—— M5 里程碑只在本區段內加鍵
    qa_planner_model: str
    qa_planner_timeout: float
    qa_planner_max_subqueries: int
    qa_max_rounds: int
    qa_agentic_enabled: bool
    qa_agentic_timeout: float
    qa_subquery_max_reports: int

    # 忠實度查核 / faithfulness（M8 里程碑）—— M8 里程碑只在本區段內加鍵
    ask_faithfulness_enabled: bool
    faithfulness_min: float              # 數值主張支持率門檻：監控頁與離線評測的「低於門檻」判準
    ask_faithfulness_sample_rate: float  # 問答：含數字答案的查核抽樣率（0..1）
    faithfulness_model: str
    faithfulness_timeout: float
    ask_faithfulness_timeout: float      # 問答抽查專用；見下方註解
    ask_faithfulness_max_inflight: int   # 同時在背景跑的問答抽查上限；超過即跳過該次抽查

    # 執行期可觀測性
    log_level: str

    # 觀點雷達目錄與最新評等變動（web/routers/radar.py）的回應快取秒數；0＝停用
    radar_catalog_cache_ttl: float

    # DB 連線池與逾時（app/services/db.py）—— 本區段只放 DB_* 旋鈕
    db_pool_size: int
    db_max_overflow: int
    db_pool_timeout: float
    db_pool_recycle: int
    db_statement_timeout_ms: int
    db_idle_tx_timeout_ms: int
    db_maintenance_statement_timeout_ms: int

    # 嵌入模型的執行緒紀律（app/services/embed.py）
    embed_max_concurrency: int
    embed_torch_threads: int

    # LLM 供應商與線上任務的模型（app/services/llm_models.py 的 resolve_model；旋鈕名見其
    # TASK_ENV）。ask_intent_model 等既有欄位也經同一張表解析，放在各自原本的區段。
    # 欄位預設跟著 DEFAULT_PROVIDER 的表（`_load` 一律顯式傳值，這裡只管直接建構時不自相矛盾）。
    llm_provider: str = DEFAULT_PROVIDER
    ask_answer_model: str = default_model(TASK_ASK_ANSWER)   # 總覽、主答（不開網搜）、評測生成
    ask_web_model: str = default_model(TASK_ASK_WEB)         # 時效題網搜、主答開網搜
    # LLM 串流（llm.stream_completion 的 HTTP 路徑）的牆鐘總時限（秒，從呼叫開始算）。
    # 只是最後一道上限：首字前有首字期限，吐字後正常靠 max_tokens 與 read 逾時收尾；伺服器
    # 每 60 秒內滴一點內容時兩者都收不了。到期且已吐字＝截斷（附註＋filters.llm_truncated）。
    # 寬鬆是刻意的：最長的主答 8192 tokens 正常一兩分鐘內收完。
    llm_http_total_timeout: float = 600.0
    # 維運代理（web/ops_client.py → ops_agent/ 的 Unix socket）。環境空字串＝停用；socket 預設跟著環境。
    # 逾時涵蓋連線＋一來一回，要大於代理的 request_timeout（catalog 預設 15 秒），否則代理還在算就先斷線。
    ops_agent_environment: str = "production"
    ops_agent_socket: str = _OPS_SOCKETS["production"]
    ops_agent_timeout: float = 20.0
    # 檢索回歸檢查（app/services/retrieval_regression.py、scripts/retrieval_regression.py；零 LLM）。
    # k 只在擷取基準時用（比對一律用基準記下的 k）；三個門檻決定 rc=1（告警）；可用記憶體不足就略過
    # 那一次（rc=2）而不是硬載 BGE-M3 跟 web 搶。基準檔路徑空字串＝repo 根 data/retrieval_regression/baseline.json。
    retrieval_regression_k: int = 10
    retrieval_regression_min_mean_recall: float = 0.8
    retrieval_regression_min_question_recall: float = 0.5
    retrieval_regression_max_degraded_questions: int = 2
    retrieval_regression_min_available_gib: float = 4.0
    retrieval_regression_baseline: str = ""
    # ClamAV clamd（app/services/clamd.py；上傳管線的病毒掃描閘門，deploy/clamav/）。安全閘門一律 fail-closed：
    # 連不上、逾時、病毒碼太舊或判斷不出來都不放行（不適用派生功能的 fail-open）。容器只綁 127.0.0.1:3310。
    # 逾時是每一次 socket 操作的期限（連線、送一塊、等結果）：clamd 收完整份串流才開始掃，25 MB 的 PDF
    # 掃描本身可達數十秒；`ConcurrentDatabaseReload no` 時重載病毒碼的 30–60 秒內新連線會被晾著，
    # 120 秒讓重載中的掃描自然等過去，而不是每次都記一筆逾時。
    clamd_host: str = "127.0.0.1"
    clamd_port: int = 3310
    clamd_timeout: float = 120.0
    # 病毒碼（VERSION 回應裡的日期）超過這個年齡就不掃、回暫時性錯誤 signatures_stale（設計決策 12：72 小時）。
    clamd_signature_max_age_hours: float = 72.0
    # 客戶端自己的串流上限，與 deploy/clamav/conf/clamd.conf 的 `StreamMaxLength 30M` 一致
    # （tests/test_clamav_deploy.py 對帳）。超過就不再送、直接判「超限＝未通過」，不依賴 clamd 怎麼回。
    clamd_stream_max_bytes: int = 30 * 1024 * 1024
    # 研報上傳的收檔（web/routers/admin_uploads.py、app/services/quarantine.py；Admin v1.5）。
    # 旗標預設關閉：worker（掃毒、入庫）上線並經同意之前，收檔端點一律 503 `uploads_disabled`。
    # 大小上限 25 MiB（語料最大 19.5 MB、p99 5.3 MB）；nginx 那條 location 給 30m，比這裡寬，
    # 所以超過上限的請求由 App 回統一格式的 413，而不是 nginx 的 HTML 錯誤頁。
    # 隔離區空字串＝repo 根 data/quarantine/。配額：每人每日（業務時區的日曆日）與全站處理中
    # （quarantined／scanning／clean／processing）的件數；剩餘空間低於門檻（MiB）就不收（503）。
    upload_enabled: bool = False
    upload_max_bytes: int = 25 * 1024 * 1024
    upload_quarantine_dir: str = ""
    upload_daily_quota: int = 30
    upload_max_in_flight: int = 50
    upload_min_free_mb: int = 1024
    # 研報上傳的審核（web/routers/admin_uploads.py、app/services/upload_review.py）：退回後的清除寬限期（小時）。
    # 期間內管理員可撤銷退回；過期後由上傳 worker 清除語料與檔案（設計決策 13：24 小時，與刪帳一致）。
    upload_reject_grace_hours: int = 24
    # 研報上傳 worker（scripts/process_uploads.py、app/services/upload_worker.py）。兩個都是路徑，空字串＝repo 根預設：
    # - 整輪鎖（非阻塞 flock，忙就 rc 0 退出）：data/.upload_worker.lock。殼與 Python 子命令共用同一個檔。
    # - 掃描通過後的乾淨檔：data/uploads/clean/<hash>/<原始檔名>（research_report.file_path；必須與隔離區同一個
    #   檔案系統，os.replace 才是原子的——不同時 worker 退回「複製＋驗 SHA＋刪來源」）。
    upload_worker_lock_file: str = ""
    upload_clean_dir: str = ""
    # 入庫前檢查子行程（app/services/pdf_preflight.py）的虛擬記憶體上限（MiB）：300 頁的密集文字 PDF 以
    # pdfplumber 試抽字實測 RSS 1.68 GB，2048 通過、1536 不通過。調高前先算 worker unit 的 MemoryMax=4G 放不放得下。
    upload_preflight_memory_mb: int = 2048
    # ── Admin v2 ─────────────────────────────────────────────────────────────
    # 管理員 TOTP 強制（web/authz.py 的 require_admin）：開啟時角色為 admin 而沒開 TOTP 的帳號，
    # /api/admin/*、/api/review/* 一律 403 `mfa_enrollment_required`（/api/me/*、登出不受影響）。
    # 預設關：現階段 TOTP 依個人設定開關；要全域強制時在環境檔設 1（`_admin_mfa_required`）。
    admin_mfa_required: bool = False
    # 用量收集（app/services/usage_events.py；web/server.py 的 usage middleware 與 lifespan 的 flusher）。
    # 記憶體累加器每 usage_events_flush_seconds 秒與關機時 upsert 進 usage_daily／usage_counter／llm_usage_daily。
    # enabled=0 時 flusher 不啟動、LLM observer 不註冊（middleware 仍在記憶體計數，受上限約束、不落庫）；
    # tests/conftest.py 以賦值設 0，測試不寫任何庫。max_keys 是三張表合計的相異鍵上限，超過的新鍵丟棄並計數。
    usage_events_enabled: bool = True
    usage_events_flush_seconds: float = 60.0
    usage_events_max_keys: int = 50_000
    # 每人每日配額（Quota lane：app/services/quota.py）。上傳沿用 upload_daily_quota（UPLOAD_DAILY_QUOTA，30）。
    # QUOTA_ENFORCE 是「正式阻擋」的環境上限，預設 0＝影子模式（只計數、記錄本來會擋）；即使設 1，
    # 還要 DB 旗標 quota.enforce 打開才擋（feature_flags 的 registry 預設關，使用者定案 5：觀察兩週再決定）。
    quota_ask_daily: int = 100
    quota_export_daily: int = 20
    quota_enforce: bool = False
    # 保留期（天）。清除工作由各 lane 實作；這裡是唯一的數值來源。
    # auth_event 至少 365（使用者定案 7，設更小會被拉回 365）；db_stat_snapshot 逐時 30、每日 400（定案 14）；
    # 過期 session 超過 90 天刪除（user_session 從未清理）；usage_counter、llm_usage_daily 400。
    auth_event_retention_days: int = 365
    usage_counter_retention_days: int = 400
    llm_usage_daily_retention_days: int = 400
    session_expired_retention_days: int = 90
    db_snapshot_hourly_retention_days: int = 30
    db_snapshot_daily_retention_days: int = 400
    # Analytics（Analytics lane）：主題格子的最小不重複人數 k（定案 2：3，總量不設門檻）；即時查 qa_log 的天數。
    analytics_min_users: int = 3
    analytics_live_window_days: int = 90
    # 功能旗標（app/services/feature_flags.py）：DB 覆寫的快取秒數（同行程寫入立即失效，定案 12）。
    feature_flag_cache_seconds: float = 5.0
    # 安全告警（Security lane：/healthz/security、scripts/check_security_health.sh）。視窗內全站登入失敗數、
    # 同一帳號連續失敗數、權限提升失敗數達門檻即判定異常；稽核鏈驗證結果快取秒數。前兩個是起始值，上線後依實測調。
    security_window_minutes: int = 15
    security_login_failure_threshold: int = 20
    security_account_failure_threshold: int = 5
    security_elevate_failure_threshold: int = 3
    audit_verify_cache_seconds: int = 3600
    # 對外 API（GET /external/v1/reports/{report_id}/file-url）交出的 presign 有效期（秒，60..3600）；
    # 站內的原檔連結仍用 r2_presign_ttl_seconds。經 ObjectStorage.presign_get(ttl_seconds=...) 傳入。
    external_file_url_ttl_seconds: int = 600
    # 主機信標（app/services/host_beacon.py）：一台主機把自己的服務與 sync 來源段狀態發布到共用的 R2，
    # 另一台讀來監看。host_beacon_name＝本機以這個名稱發布（scripts/publish_host_beacon.py；空＝不發布）；
    # host_beacon_watch＝web 要監看的信標名稱（/healthz/feed、/api/admin/ops/remote-hosts；空＝不監看）。
    # 兩個門檻：信標多久沒更新算那台主機失聯（分鐘）、sync 的來源段多久沒有新結果算停擺
    # （小時；sync 每 3 小時一輪，7＝漏掉至少一整輪）。
    host_beacon_name: str = ""
    host_beacon_watch: str = ""
    host_beacon_stale_minutes: int = 45
    host_beacon_feed_stale_hours: int = 7
    # OIDC 單一登入（OidcSettings；OIDC_ISSUER 沒設＝停用，本地帳密照舊）。
    oidc: OidcSettings = OidcSettings()
    # 資料來源連接器（app/services/connectors/、scripts/ingest_connectors.py）的狀態目錄：各連接器的處理紀錄
    # （state/<名>.json）、失敗清單（failures.log）、本輪入庫 hashes 與計數。空字串＝repo 根 data/connectors/。
    connector_data_dir: str = ""
    # ── 應用層監控訊號（docs/CONTAINER_DEPLOYMENT.md「監控對接」）────────────────────────────────
    # log_format：text＝現行一行文字（systemd 主機預設不變）；json＝結構化 JSON 到 stdout（容器映像預設，
    # app/logging_setup.py）。metrics_*：`GET /metrics`（web/metrics.py）的總開關與允許的對端 CIDR（預設只收本機；
    # 經反向代理進來的請求一律不收）。
    log_format: str = "text"
    metrics_enabled: bool = True
    metrics_allowed_cidrs: tuple[str, ...] = DEFAULT_METRICS_CIDRS
    # 通用 webhook 告警（app/services/alert_webhook.py；URL 只讀環境變數 ALERT_WEBHOOK_URL、不進 Settings）：
    # 同一個事件（事件＋鍵）在冷卻期內只送一次；上傳積壓＝最舊一筆處理中的上傳超過幾分鐘（0＝不檢查），
    # 由 web 每 alert_check_interval_seconds 秒檢查一次（只在設了 URL 時啟動）。
    alert_webhook_cooldown_minutes: int = 60
    alert_upload_backlog_minutes: int = 120
    alert_check_interval_seconds: int = 300


def _load() -> Settings:
    return Settings(
        ask_max_reports=int(os.getenv("ASK_MAX_REPORTS", "15")),
        ask_max_passages=int(os.getenv("ASK_MAX_PASSAGES", "4")),
        ask_max_context_chars=int(os.getenv("ASK_MAX_CONTEXT_CHARS", "20000")),
        ask_retrieval_k=int(os.getenv("ASK_RETRIEVAL_K", "15")),
        ask_dense_scan=int(os.getenv("ASK_DENSE_SCAN", "400")),
        ask_recency_weight=float(os.getenv("ASK_RECENCY_WEIGHT", "0.06")),
        ask_recency_half_life_days=float(os.getenv("ASK_RECENCY_HALF_LIFE_DAYS", "90")),
        ask_relevance_band=float(os.getenv("ASK_RELEVANCE_BAND", "0.10")),
        ask_band_eps=float(os.getenv("ASK_BAND_EPS", "0.03")),
        ask_fresh_factor=float(os.getenv("ASK_FRESH_FACTOR", "0.5")),
        ask_stale_factor=float(os.getenv("ASK_STALE_FACTOR", "0.1")),
        ask_min_fresh_before_cutoff=int(os.getenv("ASK_MIN_FRESH_BEFORE_CUTOFF", "2")),
        ask_relevance_floor=float(os.getenv("ASK_RELEVANCE_FLOOR", "0.62")),
        ask_min_reports=int(os.getenv("ASK_MIN_REPORTS", "3")),
        ask_stale_age_days=int(os.getenv("ASK_STALE_AGE_DAYS", "180")),
        ask_max_stale_reports=int(os.getenv("ASK_MAX_STALE_REPORTS", "4")),
        ask_relative_window_days=_int_at_least("ASK_RELATIVE_WINDOW_DAYS", 365, 0),
        ask_max_reports_per_source=_int_at_least("ASK_MAX_REPORTS_PER_SOURCE", 0, 0),
        ask_enable_web=_flag("ASK_ENABLE_WEB", "0"),
        ask_web_timeout=float(os.getenv("ASK_WEB_TIMEOUT", "240")),
        # 模型旋鈕一律經 llm_models.resolve_model：非空的任務旋鈕優先，否則查預設表；
        # 空字串視同未設（tests/conftest.py 把全部旋鈕強制成 ""）。
        # 改寫前 ASK_CONDENSE_MODEL／QA_PLANNER_MODEL 未設時會跟著 ASK_INTENT_MODEL 走；
        # 現在各自查表（三者是同一顆模型）。
        # 理由同 FAITHFULNESS_MODEL 的解耦：換一個旋鈕不該靜默換掉另一個任務。
        ask_intent_model=resolve_model(TASK_ASK_INTENT),
        ask_intent_timeout=float(os.getenv("ASK_INTENT_TIMEOUT", "20")),
        ask_condense_model=resolve_model(TASK_ASK_CONDENSE),
        ask_condense_timeout=float(os.getenv("ASK_CONDENSE_TIMEOUT", "20")),
        object_storage_mode=_object_storage_mode(),
        r2_endpoint_url=os.getenv("R2_ENDPOINT_URL", "").strip(),
        r2_bucket=os.getenv("R2_BUCKET", "").strip(),
        r2_access_key_id=os.getenv("R2_ACCESS_KEY_ID", "").strip(),
        r2_secret_access_key=os.getenv("R2_SECRET_ACCESS_KEY", "").strip(),
        r2_presign_ttl_seconds=_r2_presign_ttl(),
        extractor=_extractor("EXTRACTOR", "pypdf"),
        extraction_review_min=float(os.getenv("EXTRACTION_REVIEW_MIN", "0.6")),
        extraction_review_min_coverage=float(os.getenv("EXTRACTION_REVIEW_MIN_COVERAGE", "0.30")),
        extraction_review_max_garbled=float(os.getenv("EXTRACTION_REVIEW_MAX_GARBLED", "0.02")),
        ask_rerank_enabled=_flag("ASK_RERANK_ENABLED", "1"),
        ask_rerank_candidates=int(os.getenv("ASK_RERANK_CANDIDATES", "16")),
        # per-path 逾時：prod 實測（20 核 CPU）50 對 ~34s、120 對 ~93s；預設須蓋過
        # 實測值 + 忙碌餘裕，否則 rerank 靜默 fail-open 形同全關（M1b 基準線 10/10 逾時）。
        ask_rerank_timeout=float(os.getenv("ASK_RERANK_TIMEOUT", "60")),
        rerank_model=os.getenv("RERANK_MODEL", "BAAI/bge-reranker-v2-m3"),
        rerank_remote_url=os.getenv("RERANK_REMOTE_URL", "").strip().rstrip("/"),
        rerank_remote_api_key=os.getenv("RERANK_REMOTE_API_KEY", "").strip(),
        rerank_remote_failure_threshold=max(1, int(os.getenv("RERANK_REMOTE_FAILURE_THRESHOLD", "2"))),
        rerank_remote_retry_seconds=max(0.0, float(os.getenv("RERANK_REMOTE_RETRY_SECONDS", "60"))),
        # 遠端單次請求（連線到讀完）的牆鐘上限；下限 0.1：0 會讓每個遠端請求立刻逾時
        rerank_remote_timeout=max(0.1, float(os.getenv("RERANK_REMOTE_TIMEOUT", "10"))),
        # 下限 1：設成 0 會讓不可用期間完全沒有 rerank 請求，也就沒有請求去試探遠端、永遠不會恢復
        rerank_fallback_candidates=max(1, int(os.getenv("RERANK_FALLBACK_CANDIDATES", "16"))),
        trusted_data_enabled=_flag("TRUSTED_DATA_ENABLED", "1"),
        # agentic_qa / query_planner（M5）—— M5 里程碑只在本區段內加鍵
        qa_planner_model=resolve_model(TASK_QA_PLANNER),
        # 20 秒過緊：prod 實測 claude CLI 光冷啟動的 ttft 就約 10s（每次呼叫都重付
        # ~24K token 系統提示），規劃 prompt 比分類長，於是每一題都逾時 →
        # LLMUnavailableError → agentic 永遠 degraded，M5 形同關閉。（CLI 時代的量測；之後
        # 換過模型都沒有重量，調低前先量。）
        qa_planner_timeout=float(os.getenv("QA_PLANNER_TIMEOUT", "45")),
        qa_planner_max_subqueries=int(os.getenv("QA_PLANNER_MAX_SUBQUERIES", "3")),
        qa_max_rounds=int(os.getenv("QA_MAX_ROUNDS", "2")),
        qa_agentic_enabled=_flag("QA_AGENTIC_ENABLED", "1"),
        # 迴圈總逾時（秒）；不含第一輪檢索與最終作答串流，於 asyncio.wait_for 落實。
        qa_agentic_timeout=float(os.getenv("QA_AGENTIC_TIMEOUT", "90")),
        qa_subquery_max_reports=int(os.getenv("QA_SUBQUERY_MAX_REPORTS", "5")),
        # 忠實度查核 / faithfulness（M8 里程碑）
        ask_faithfulness_enabled=_flag("ASK_FAITHFULNESS_ENABLED", "1"),
        # 新名 FAITHFULNESS_MIN；讀不到時退回舊名 REPORT_FAITHFULNESS_MIN（研報 PDF 功能移除前的
        # 鍵名，保留相容）。讀者是管線分頁與待複核佇列的 `_FAITHFULNESS_MIN`（web/stats_snapshot.py、
        # web/routers/review.py）與 scripts/eval_faithfulness.py，都是「低於門檻」的判準。
        faithfulness_min=_faithfulness_min(),
        ask_faithfulness_sample_rate=float(
            os.getenv("ASK_FAITHFULNESS_SAMPLE_RATE", "1.0")
        ),
        # 生產忠實度 judge。**刻意不沿用 ASK_INTENT_MODEL**：
        # 先前未設時跟著 intent 走，而生產環境檔沒有覆寫——只要哪天把路由模型換掉，
        # judge 就在同一刻被靜默換掉，監控卡上的分數從此是另一把尺量的，卻沒有任何
        # 記號。空字串視同未設。量尺系譜見 llm_models.judge_lineage。
        # 換 judge 時連帶看 app/services/judge_schema.py：
        # 讀分數的三處只計現行 judge，舊尺的列歸「其他 judge」。
        faithfulness_model=resolve_model(TASK_FAITHFULNESS),
        # 沒有現行呼叫端：問答抽查用下面那顆 ask_faithfulness_timeout，
        # scripts/eval_faithfulness.py 只讀 qa_log、不呼叫 LLM。保留是為了 check_faithfulness
        # 的其他呼叫者（目前沒有），以及下方「問答那顆必須比它大」的測試基準。
        faithfulness_timeout=float(os.getenv("FAITHFULNESS_TIMEOUT", "60")),
        # 問答抽查的逾時（每次 judge 呼叫＝一個階段的一次 `llm_http.complete_json`，涵蓋其內
        # 最多 2 個請求與退避的總期限），與 `faithfulness_timeout` 分開。
        # 預設 90（`_ask_faithfulness_timeout`）；顯式設了 ASK_FAITHFULNESS_TIMEOUT 就照設的值。
        # 90 依 max(ceil(3×p99), 60) 訂，沒有 judge 的 p99 就用探測資料保守估。**以下是前一顆模型的量測，
        # 換到 gpt-6-luna 後尚未重量**：
        #   - 9/24 探測前一顆模型、推理關：問答（輸入同為 ≤20k 字脈絡、輸出 ~1k token，
        #     與 grounding 的 payload 同量級）p50 5.6／p95 7.0 秒；judge 非串流、輸出更短。
        #   - 沒有 p99：保守取 p99≈2×p95＝14 秒；一次呼叫最多 2 個請求（截斷重試的輸出上限加倍），
        #     單次上限≈2×14＝28 秒；×3＝84 → 取整 90，且 > FAITHFULNESS_TIMEOUT（60）。
        # 重量時看日誌 `llm_call task=faithfulness` 的 `total_ms` 重量（每次 judge 呼叫一行，正是這個
        # 期限涵蓋的範圍；那一行的 total_ms 是最後一個請求的耗時，`attempts=1` 時即整次呼叫，
        # `attempts=2` 的行要另外看），照同一條公式重訂。**不要拿 `evaluation.elapsed_ms`**：它是
        # 整次抽查（拆解＋grounding 兩次 judge 呼叫、加上兩者之間的處理），約是單次的兩倍，會把期限估大。
        # 抽查是背景任務、不佔 `/api/ask` 名額，逾時只會記 degraded(timeout)，不是低分。
        ask_faithfulness_timeout=_ask_faithfulness_timeout(),
        # 抽查改成背景任務後就不再受 `/api/ask` 的併發閘保護：每次抽查要跑兩個 judge 階段
        # （最多 6 個 LLM 請求），抽樣率預設
        # 1.0，連續問答時背景任務數會無上界地累積。這裡給它自己的上限——超過就**跳過該次抽查**而不是排隊：抽查本來就是
        # 抽樣的 best-effort，少查一題與抽樣率沒抽中是同一件事，排隊反而會讓抽查對象
        # 與抽查時間脫節。
        ask_faithfulness_max_inflight=max(0, int(os.getenv("ASK_FAITHFULNESS_MAX_INFLIGHT", "2"))),
        log_level=_log_level("LOG_LEVEL", "INFO"),
        # 目錄每次請求要跑兩次三層 CTE（清單＋facets，含對 stock_targets 全表 unnest），帶 stance
        # 時還要全量取回算共識；而 report_signal 每 3 小時才由批次更新一次。60 秒的舊資料
        # 在這個更新頻率下看不出來，換到的是雷達頁落地、換頁、切市場都不必重算。
        radar_catalog_cache_ttl=max(0.0, float(os.getenv("RADAR_CATALOG_CACHE_TTL", "60"))),
        # ── DB 連線池與逾時（app/services/db.py）─────────────────────────────
        # 池是 **per-process**：生產 web 是單 worker（report-mark-web.service 的
        # ExecStart 沒有 --workers），批次腳本各自是獨立行程、各自一個池。
        #
        # 上限 = pool_size + max_overflow = 20。與 PG 的 max_connections 的關係：
        # DB 跑 pgvector/pgvector:pg16 官方映像，Makefile 的 docker run 沒有帶任何
        # postgresql.conf 覆寫 ⇒ max_connections=100、superuser_reserved_connections=3
        # ⇒ 一般角色可用 97。web 20 ＋ 同步鏈三支批次（各自單執行緒、同時只開一個
        # session）＝ 26，離 97 還很遠。要加 uvicorn --workers 或提高任何併發閘之前，
        # 先把「worker 數 × 20 ＋ 批次」重算一次。
        db_pool_size=int(os.getenv("DB_POOL_SIZE", "5")),
        # 為何上限取 20 而不是沿用 SQLAlchemy 預設的 5+10=15：有併發閘的路徑只有
        # /api/ask(3)；/api/search、雷達、閱讀頁、監控頁**完全沒有併發閘**，剩下的
        # 17 條就是留給它們的突發量。pool_size 只留 5 條常駐，其餘走 overflow 用完即關，
        # 不讓閒置連線長期佔著 PG 的 backend 記憶體。
        db_max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "15")),
        # BGE-M3 的 model.encode 是 CPU-bound，而每個 web 呼叫端都經 asyncio.to_thread
        # 丟進預設執行緒池（min(32, cpu+4) 條）。`/api/search`／雷達／閱讀頁**完全沒有
        # 併發閘**，所以同時進 encode 的執行緒數沒有上界，而 torch 自己還會再開
        # intra-op 執行緒——CPU-only 推論下這是嚴重超額訂閱，每一條都變慢。
        # 預設 1＝序列化。CPU-bound 工作序列化不損總吞吐（反而因為少了搶核而變快），
        # 代價只是併發請求的尾延遲，而那本來就被超額訂閱吃掉了。
        embed_max_concurrency=int(os.getenv("EMBED_MAX_CONCURRENCY", "1")),
        # 0＝不設（沿用 torch 預設＝實體核心數）。與上面那個閘配合：併發限 1 時讓
        # torch 用滿核心是對的；若把併發開大，這裡就該同步調小，否則兩層相乘。
        embed_torch_threads=int(os.getenv("EMBED_TORCH_THREADS", "0")),
        # 取不到連線＝池已滿；在單 worker、上限 20 的前提下這已經是異常狀態。
        # 預設的 30 秒只是把使用者的等待拉長，最後回的還是同一個 500。
        db_pool_timeout=float(os.getenv("DB_POOL_TIMEOUT", "10")),
        # pool_pre_ping 只在 checkout 當下驗一次；recycle 讓長期閒置的連線在被 DB
        # 或中介（Docker NAT）默默砍掉之前就先主動汰換。
        db_pool_recycle=int(os.getenv("DB_POOL_RECYCLE", "1800")),
        # 這條才是真正的耗盡防線：沒有 statement_timeout 時，單一失控查詢可以無上限
        # 佔住一條連線（雷達目錄與 overview 分面在現規模下都是全表掃描）。
        # **刻意不取架構檢視建議的 15000**：本專案沒有壓測數據，而有幾支查詢天生偏慢
        # （雷達目錄的兩次全表 unnest、overview 一題掃 7 次同一母體、閱讀頁 similar
        # 拉高 ef_search 的 HNSW 掃描），15s 有把正常功能打掛的實質風險。60s 比任何
        # 已知查詢高一個數量級，仍舊把「無上限」變成有上限。
        db_statement_timeout_ms=int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "60000")),
        # **預設 0（關）是刻意的，不是漏設。** 批次匯入會在交易開著的情況下做長時間
        # 的非 DB 工作：scripts/sync_new_reports.py 先 report_exists() 開了交易，接著
        # 才做 LLM 標註（HTTP）與 BGE-M3 嵌入（大檔可達數分鐘），
        # 中間完全沒有 commit。設了這個值＝生產每 3 小時一次的同步會把報告靜默丟進
        # FAIL_LOG。web 行程沒有這個形態（2026-07-29 的 AST 複驗：44 個
        # `async with SessionFactory()` 區塊沒有一個含 yield 或 LLM 串流），所以要開就
        # 只在 web 的 .env 開——批次腳本不讀 repo 根的 .env（sync unit 走
        # /etc/default/report-mark-sync），這個切分是天然的。
        db_idle_tx_timeout_ms=int(os.getenv("DB_IDLE_TX_TIMEOUT_MS", "0")),
        # 維運長查詢的豁免值，配 db.relax_statement_timeout() 使用（SET LOCAL，只影響
        # 當前交易）。0＝不限。存在的理由：ANALYZE research.report_chunk 要在 70 萬列
        # × vector(1024) 上抽樣，可能久於上面的 60s，而它是匯入流程的最後一步——被
        # 砍掉時前面的資料都已 commit，症狀只是 planner 統計靜默過期。
        db_maintenance_statement_timeout_ms=int(
            os.getenv("DB_MAINTENANCE_STATEMENT_TIMEOUT_MS", "0")
        ),
        llm_provider=provider(),
        ask_answer_model=resolve_model(TASK_ASK_ANSWER),
        ask_web_model=resolve_model(TASK_ASK_WEB),
        llm_http_total_timeout=_positive_float("LLM_HTTP_TOTAL_TIMEOUT", 600.0),
        ops_agent_environment=(ops_env := _ops_agent_environment()),
        ops_agent_socket=_ops_agent_socket(ops_env),
        ops_agent_timeout=_positive_float("OPS_AGENT_TIMEOUT", 20.0),
        retrieval_regression_k=_int_at_least("RETRIEVAL_REGRESSION_K", 10, 1),
        retrieval_regression_min_mean_recall=_ratio("RETRIEVAL_REGRESSION_MIN_MEAN_RECALL", 0.8),
        retrieval_regression_min_question_recall=_ratio("RETRIEVAL_REGRESSION_MIN_QUESTION_RECALL", 0.5),
        retrieval_regression_max_degraded_questions=_int_at_least("RETRIEVAL_REGRESSION_MAX_DEGRADED_QUESTIONS", 2, 0),
        retrieval_regression_min_available_gib=_positive_float("RETRIEVAL_REGRESSION_MIN_AVAILABLE_GIB", 4.0),
        retrieval_regression_baseline=(os.getenv("RETRIEVAL_REGRESSION_BASELINE") or "").strip(),
        clamd_host=(os.getenv("CLAMD_HOST") or "").strip() or "127.0.0.1",
        clamd_port=_positive_int("CLAMD_PORT", 3310, upper=65535),
        clamd_timeout=_positive_float("CLAMD_TIMEOUT", 120.0),
        clamd_signature_max_age_hours=_positive_float("CLAMD_SIGNATURE_MAX_AGE_HOURS", 72.0),
        clamd_stream_max_bytes=_positive_int("CLAMD_STREAM_MAX_BYTES", 30 * 1024 * 1024),
        upload_enabled=_flag("UPLOAD_ENABLED", "0"),
        upload_max_bytes=_int_at_least("UPLOAD_MAX_BYTES", 25 * 1024 * 1024, 1),
        upload_quarantine_dir=(os.getenv("UPLOAD_QUARANTINE_DIR") or "").strip(),
        upload_daily_quota=_int_at_least("UPLOAD_DAILY_QUOTA", 30, 1),
        upload_max_in_flight=_int_at_least("UPLOAD_MAX_IN_FLIGHT", 50, 1),
        upload_min_free_mb=_int_at_least("UPLOAD_MIN_FREE_MB", 1024, 0),
        upload_reject_grace_hours=_int_at_least("UPLOAD_REJECT_GRACE_HOURS", 24, 1),
        upload_worker_lock_file=(os.getenv("UPLOAD_WORKER_LOCK_FILE") or "").strip(),
        upload_clean_dir=(os.getenv("UPLOAD_CLEAN_DIR") or "").strip(),
        upload_preflight_memory_mb=_int_at_least("UPLOAD_PREFLIGHT_MEMORY_MB", 2048, 256),
        admin_mfa_required=_admin_mfa_required(),
        usage_events_enabled=_flag("USAGE_EVENTS_ENABLED", "1"),
        usage_events_flush_seconds=_positive_float("USAGE_EVENTS_FLUSH_SECONDS", 60.0),
        usage_events_max_keys=_positive_int("USAGE_EVENTS_MAX_KEYS", 50_000),
        quota_ask_daily=_int_at_least("QUOTA_ASK_DAILY", 100, 0),
        quota_export_daily=_int_at_least("QUOTA_EXPORT_DAILY", 20, 0),
        quota_enforce=_flag("QUOTA_ENFORCE", "0"),
        auth_event_retention_days=max(365, _int_at_least("AUTH_EVENT_RETENTION_DAYS", 365, 1)),
        usage_counter_retention_days=_int_at_least("USAGE_COUNTER_RETENTION_DAYS", 400, 1),
        llm_usage_daily_retention_days=_int_at_least("LLM_USAGE_DAILY_RETENTION_DAYS", 400, 1),
        session_expired_retention_days=_int_at_least("SESSION_EXPIRED_RETENTION_DAYS", 90, 1),
        db_snapshot_hourly_retention_days=_int_at_least("DB_SNAPSHOT_HOURLY_RETENTION_DAYS", 30, 1),
        db_snapshot_daily_retention_days=_int_at_least("DB_SNAPSHOT_DAILY_RETENTION_DAYS", 400, 1),
        analytics_min_users=_int_at_least("ANALYTICS_MIN_USERS", 3, 1),
        analytics_live_window_days=_int_at_least("ANALYTICS_LIVE_WINDOW_DAYS", 90, 1),
        feature_flag_cache_seconds=_positive_float("FEATURE_FLAG_CACHE_SECONDS", 5.0),
        security_window_minutes=_int_at_least("SECURITY_WINDOW_MINUTES", 15, 1),
        security_login_failure_threshold=_int_at_least("SECURITY_LOGIN_FAILURE_THRESHOLD", 20, 1),
        security_account_failure_threshold=_int_at_least("SECURITY_ACCOUNT_FAILURE_THRESHOLD", 5, 1),
        security_elevate_failure_threshold=_int_at_least("SECURITY_ELEVATE_FAILURE_THRESHOLD", 3, 1),
        audit_verify_cache_seconds=_int_at_least("AUDIT_VERIFY_CACHE_SECONDS", 3600, 0),
        external_file_url_ttl_seconds=_external_file_url_ttl(),
        host_beacon_name=_beacon_name("HOST_BEACON_NAME"),
        host_beacon_watch=_beacon_name("HOST_BEACON_WATCH"),
        host_beacon_stale_minutes=_int_at_least("HOST_BEACON_STALE_MINUTES", 45, 15),
        host_beacon_feed_stale_hours=_int_at_least("HOST_BEACON_FEED_STALE_HOURS", 7, 4),
        oidc=_oidc_settings(),
        connector_data_dir=(os.getenv("CONNECTOR_DATA_DIR") or "").strip(),
        log_format=_log_format(),
        metrics_enabled=_flag("METRICS_ENABLED", "1"),
        metrics_allowed_cidrs=_metrics_cidrs(),
        alert_webhook_cooldown_minutes=_int_at_least("ALERT_WEBHOOK_COOLDOWN_MINUTES", 60, 1),
        alert_upload_backlog_minutes=_int_at_least("ALERT_UPLOAD_BACKLOG_MINUTES", 120, 0),
        alert_check_interval_seconds=_int_at_least("ALERT_CHECK_INTERVAL_SECONDS", 300, 30),
    )


_SETTINGS: Settings | None = None


def get_settings() -> Settings:
    global _SETTINGS
    if _SETTINGS is None:
        _SETTINGS = _load()
    return _SETTINGS
