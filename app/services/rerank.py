"""BGE cross-encoder 重排（CPU）。模型延遲載入並快取為單例（比照 embed.py）。

插在 hybrid_search 之後、build_context 之前（見 retrieval_pipeline）。同 tier 內重排：
rerank 分 sigmoid 正規化 [0,1] 覆蓋被重排候選的 fused、tier 保留；尾段維持原分數保 recall。
fail-open：載入/推論失敗回原融合序。

後端用 transformers 直跑 cross-encoder（AutoModelForSequenceClassification），
非 FlagEmbedding.FlagReranker——後者在 transformers>=5 呼叫已移除的
tokenizer.prepare_for_model 而 AttributeError（embed 的 BGEM3FlagModel 走另一路徑不受影響）。
transformers/torch 皆既有依賴，故仍零新增。

`RERANK_REMOTE_URL` 有值時改走遠端 GPU 上的 TEI（text-embeddings-inference）`/rerank`
（`_RemoteCrossEncoder`）。遠端錯誤（連線、逾時、HTTP 狀態、JSON 形狀）只讓該次請求
fail-open，不觸發 `_load_failed` 熔斷：遠端晃一下不該讓 rerank 關到重啟為止。
只有暖機時確認遠端跑的不是 `RERANK_MODEL` 才熔斷（分數尺度不同，寧可關掉）。

遠端模式的退路：暖機時另外載入本機 `_CrossEncoder`（`_fallback_model`）。遠端連續失敗
`RERANK_REMOTE_FAILURE_THRESHOLD` 次就標記「遠端不可用」，之後的請求改用本機 CPU 打分，
候選數由 `candidate_limit` 壓到 `RERANK_FALLBACK_CANDIDATES`（CPU 跑不動遠端的候選數）。
不可用期間每 `RERANK_REMOTE_RETRY_SECONDS` 秒放一個請求先讀遠端的 `/info` 試探，成功就恢復。

遠端單次請求以牆鐘封頂在 `RERANK_REMOTE_TIMEOUT` 秒（與剩餘 deadline 取小）：活著但不回應的
遠端不會把一題拖到整個 `ASK_RERANK_TIMEOUT`。失敗（含逾時）的那一筆，候選數不超過
`RERANK_FALLBACK_CANDIDATES`、退路模型已載入、剩餘 deadline 至少 `_LOCAL_FALLBACK_MIN_SECONDS`
秒時，在同一筆請求內改用本機打分；否則 fail-open。

兩條路徑的截斷不同：本機在 tokenizer 截到 512 token；遠端交給 TEI 截到模型上限
（bge-reranker-v2-m3 為 8192 token）。query＋片段不超過 512 token 時兩邊看到的輸入相同；
超過的片段（主要是大表格 chunk）遠端看得到後半段，分數可能與本機不同。
"""

from __future__ import annotations

import contextlib
import contextvars
import json as _json
import logging
import math
import threading
from time import monotonic as _monotonic
from time import monotonic as _wall_clock  # 遠端請求的牆鐘；與 `_monotonic` 分開，測試各自替換
from urllib.parse import urlsplit

from app.config import get_settings

logger = logging.getLogger(__name__)

_model = None
_load_failed = False  # 熔斷：載入失敗一次後不再重試（否則每次請求都重載+再阻塞）
_lock = threading.Lock()

# CPU 推論分批：單一大 batch 會一路算完才返回；分批使 deadline 檢查有中止點
# （逾時被放棄的背景工作在批次邊界收手，不再燒 CPU、不再占住 rerank semaphore）。
_BATCH_SIZE = 16
# 遠端每批一次網路往返，所以 ASK_RERANK_CANDIDATES 上限內的候選要一次送完。
# TEI 的 --max-client-batch-size 預設 32，超過會被整批拒絕：伺服器要以
# `--max-client-batch-size 64` 啟動（docs/CONTAINER_DEPLOYMENT.md「遠端 GPU rerank（TEI）」）。
_REMOTE_BATCH_SIZE = 64
_REMOTE_CONNECT_TIMEOUT = 10.0
# 直接呼叫 `compute_score`／`served_model` 而沒給逾時（離線量測）時的上限；
# 線上的 `rerank_scores` 一律帶 min(剩餘 deadline, `RERANK_REMOTE_TIMEOUT`)。
_REMOTE_DEFAULT_TIMEOUT = 60.0
# 不可用期間試探遠端 `/info` 的逾時：試探那一筆請求最多多等這麼久才改用本機。
_REMOTE_PROBE_TIMEOUT = 3.0
# 遠端失敗後在同一筆請求內改用本機打分，剩餘 deadline 至少要這麼多秒：CPU 跑 16 候選
# 實測一輪 7.6–13.7 秒（docs/CAPACITY.md），而且單一批次中途沒有中止點。
_LOCAL_FALLBACK_MIN_SECONDS = 15.0

# 遠端模式的本機退路模型（本機模式不使用，恆為 None）。載入失敗只代表沒有退路，
# 不動 `_load_failed`：遠端可用時照用遠端。
_fallback_model = None
_fallback_load_failed = False
_fallback_lock = threading.Lock()

# 遠端健康狀態；讀寫都在 `_health_lock` 內（`candidate_limit` 的唯讀判斷除外）。
_health_lock = threading.Lock()
_remote_failures = 0  # 連續失敗次數；任何一次成功歸零
_remote_down = False
_remote_retry_at = 0.0  # monotonic；不可用期間下一次可以試探的時間
_remote_probing = False  # 已有一個請求在試探：同一時間只放一個

# 這一次 rerank 實際打分的後端（"remote"｜"local"）。呼叫端以 `track_backend()` 放一個 dict，
# `asyncio.to_thread` 複製 context 後執行緒寫進同一個 dict。
_backend_report: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "rerank_backend_report", default=None
)


def _sigmoid(x: float) -> float:
    """數值穩定的 logistic：兩個分支都只對非正數取 exp，極端 logit 不會 OverflowError。"""
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


class _CrossEncoder:
    """bge-reranker-v2-m3 cross-encoder（CPU）。compute_score 介面比照 FlagReranker，
    使 rerank_scores 與其單測（注入 fake model）不受後端替換影響。"""

    def __init__(self, model_name: str, max_length: int = 512):
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        self._torch = torch
        self._max_length = max_length
        self._tokenizer = AutoTokenizer.from_pretrained(model_name)  # fast tokenizer
        self._model = AutoModelForSequenceClassification.from_pretrained(model_name)
        self._model.eval()

    def compute_score(self, pairs, normalize: bool = False) -> list[float]:
        """回每個 (query, passage) pair 的分數；normalize=True 走 sigmoid → [0,1]。恆回 list。"""
        torch = self._torch
        # 純推論不需要 autograd metadata；輸入與模型運算保持原樣。
        with torch.inference_mode():
            inputs = self._tokenizer(
                list(pairs),
                padding=True,
                truncation=True,
                max_length=self._max_length,
                return_tensors="pt",
            )
            logits = self._model(**inputs, return_dict=True).logits.view(-1).float()
            if normalize:
                logits = torch.sigmoid(logits)
            return logits.tolist()


class _RemoteCrossEncoder:
    """TEI `/rerank` 的 HTTP 客戶端，compute_score 介面同 `_CrossEncoder`。

    一律要 raw_scores 再在這裡做 sigmoid，不依賴 TEI 的正規化，語意與本機路徑相同。
    TEI 回傳依分數排過序的 `[{index, score}]`，依 index 排回輸入順序；筆數不符、
    index 重複或越界一律拋例外（呼叫端 fail-open），不回殘缺的分數。

    截斷交給 TEI（`truncate: true`，截到模型上限），不是本機路徑的 512 token：
    超過 512 token 的片段（主要是大表格 chunk）兩邊分數可能不同。

    Bearer 與逾時逐請求帶，不寫在 client 上，所以注入的 client（單測、量測）行為相同。
    httpx 的逾時是各階段（連線、讀、寫、等連線池）各自的上限，不是整個請求的總時限，
    所以每個請求放在背景執行緒送，呼叫端以牆鐘等 `timeout` 秒，到了就拋 `TimeoutError`
    （`_request`）。被放棄的執行緒以串流讀回應、每塊之間檢查同一個牆鐘，所以慢慢滴資料的
    遠端也留不住它。連線階段另以 `_REMOTE_CONNECT_TIMEOUT` 封頂。
    """

    batch_size = _REMOTE_BATCH_SIZE

    def __init__(self, base_url: str, api_key: str = "", *, client=None):
        import httpx

        self._httpx = httpx
        self._base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client if client is not None else httpx.Client()

    def __repr__(self) -> str:  # 不印 header：裡面有 key
        return f"_RemoteCrossEncoder({self._base!r})"

    def _timeout(self, timeout: float | None):
        total = _REMOTE_DEFAULT_TIMEOUT if timeout is None else float(timeout)
        return self._httpx.Timeout(total, connect=min(total, _REMOTE_CONNECT_TIMEOUT))

    def _request(self, method: str, path: str, timeout: float | None, *, json=None):
        """送一個請求並回解析後的 JSON；整個請求（連線到讀完）最多等 `timeout` 秒牆鐘。

        逾時拋 `TimeoutError`；連線錯誤、非 2xx、不是 JSON 照原樣拋。"""
        total = _REMOTE_DEFAULT_TIMEOUT if timeout is None else float(timeout)
        cutoff = _wall_clock() + total
        box: dict = {}
        done = threading.Event()

        def _run() -> None:
            try:
                with self._client.stream(
                    method, f"{self._base}{path}", json=json, headers=self._headers,
                    timeout=self._timeout(total),
                ) as resp:
                    resp.raise_for_status()
                    chunks = []
                    for chunk in resp.iter_bytes():
                        if _wall_clock() >= cutoff:
                            raise TimeoutError("remote rerank: response body overran the time limit")
                        chunks.append(chunk)
                box["value"] = _json.loads(b"".join(chunks))
            except BaseException as exc:  # 交給等待的呼叫端拋；沒人等了就丟掉
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=_run, name="rerank-remote", daemon=True).start()
        if not done.wait(total):
            raise TimeoutError(f"remote rerank: no response within {total:.1f}s")
        if "error" in box:
            raise box["error"]
        return box["value"]

    def compute_score(self, pairs, normalize: bool = False, timeout: float | None = None) -> list[float]:
        pairs = list(pairs)
        if not pairs:
            return []
        query = pairs[0][0]
        if any(q != query for q, _ in pairs):
            raise ValueError("remote rerank: 同一次呼叫只能有一個 query")
        items = self._request(
            "POST", "/rerank", timeout,
            json={"query": query, "texts": [p for _, p in pairs], "raw_scores": True, "truncate": True},
        )
        if not isinstance(items, list) or len(items) != len(pairs):
            raise ValueError("remote rerank: 回傳筆數與輸入不符")
        scores: list[float | None] = [None] * len(pairs)
        for item in items:
            idx = int(item["index"])
            if not 0 <= idx < len(pairs) or scores[idx] is not None:
                raise ValueError("remote rerank: 回傳的 index 重複或越界")
            scores[idx] = float(item["score"])
        if normalize:
            return [_sigmoid(s) for s in scores]
        return list(scores)

    def served_model(self, timeout: float = _REMOTE_CONNECT_TIMEOUT) -> str:
        """TEI `/info` 的 model_id；連不上或非 2xx 時拋例外。"""
        return str(self._request("GET", "/info", timeout).get("model_id", ""))

    def host(self) -> str:
        """log 用：只有主機名，不含路徑、查詢字串與帳密。"""
        try:
            return urlsplit(self._base).hostname or "?"
        except ValueError:
            return "?"

    def close(self) -> None:
        self._client.close()


def _get_model():
    """回單例 cross-encoder；載入失敗回 None 並熔斷（不再重試），呼叫端 fail-open。

    遠端模式回 `_RemoteCrossEncoder`：建構不連網、不 import torch／transformers
    （本機退路模型另由 `_get_fallback_model` 載入）。"""
    global _model, _load_failed
    if _model is not None:
        return _model
    if _load_failed:
        return None  # 已知不可用：短路，不重載、不再阻塞
    with _lock:
        if _model is not None:
            return _model
        if _load_failed:
            return None
        try:
            settings = get_settings()
            if settings.rerank_remote_url:
                # 不連網：建構只準備 client，遠端可不可用由每次請求各自 fail-open
                _model = _RemoteCrossEncoder(
                    settings.rerank_remote_url, settings.rerank_remote_api_key
                )
            else:
                _model = _CrossEncoder(settings.rerank_model)  # CPU
        except Exception:
            _load_failed = True
            logger.warning("rerank model load failed; disabling rerank", exc_info=True)
            return None
    return _model


def _get_fallback_model():
    """遠端模式的本機退路 cross-encoder（單例）；載入失敗回 None 且不再重試。

    與 `_get_model` 分開的鎖與旗標：退路載不起來只是沒有退路，不可以熔斷遠端。"""
    global _fallback_model, _fallback_load_failed
    if _fallback_model is not None:
        return _fallback_model
    if _fallback_load_failed:
        return None
    with _fallback_lock:
        if _fallback_model is not None:
            return _fallback_model
        if _fallback_load_failed:
            return None
        try:
            _fallback_model = _CrossEncoder(get_settings().rerank_model)  # CPU
        except Exception:
            _fallback_load_failed = True
            logger.warning(
                "local fallback reranker load failed; remote rerank has no fallback", exc_info=True
            )
            return None
    return _fallback_model


def _note_remote_success(model) -> None:
    global _remote_failures, _remote_down, _remote_probing
    with _health_lock:
        was_down, failures = _remote_down, _remote_failures
        _remote_failures = 0
        _remote_down = False
        _remote_probing = False
    if was_down:
        logger.info(
            "remote rerank recovered host=%s after %d consecutive failures; using remote again",
            model.host(), failures,
        )


def _note_remote_failure(model, *, force_down: bool = False) -> None:
    """記一次遠端失敗；連續達門檻（或 force_down）就標記不可用。不可用期間的失敗把下次試探往後推。"""
    global _remote_failures, _remote_down, _remote_retry_at, _remote_probing
    settings = get_settings()
    with _health_lock:
        _remote_failures += 1
        failures = _remote_failures
        _remote_probing = False
        _remote_retry_at = _monotonic() + settings.rerank_remote_retry_seconds
        tripped = not _remote_down and (
            force_down or failures >= settings.rerank_remote_failure_threshold
        )
        if tripped:
            _remote_down = True
    if tripped:
        logger.warning(
            "remote rerank unavailable host=%s after %d consecutive failures;"
            " falling back to local reranker, retry in %ss",
            model.host(), failures, settings.rerank_remote_retry_seconds,
        )


def _claim_probe() -> bool:
    """不可用期間，重試間隔到了且沒有別的請求在試探時回 True（並佔住試探名額）。"""
    global _remote_probing
    with _health_lock:
        if not _remote_down or _remote_probing or _monotonic() < _remote_retry_at:
            return False
        _remote_probing = True
        return True


def _probe_remote(model, deadline: float | None) -> bool:
    """讀遠端 `/info` 試探；模型相符才算恢復。失敗（含模型不符）維持不可用，不熔斷。"""
    timeout = _REMOTE_PROBE_TIMEOUT
    if deadline is not None:
        timeout = max(0.1, min(timeout, deadline - _monotonic()))
    try:
        served = model.served_model(timeout=timeout)
        expected = get_settings().rerank_model
        if served != expected:
            raise ValueError(f"remote rerank serves {served!r}, expected {expected!r}")
    except Exception as exc:
        logger.debug("remote rerank probe failed: %s", type(exc).__name__)
        _note_remote_failure(model)
        return False
    _note_remote_success(model)
    return True


def _pick_backend(model, deadline: float | None):
    """這一次打分用哪個後端：回 (model, "remote"｜"local")。

    本機模式恆為本機。遠端模式在遠端可用、或沒有退路模型時用遠端；不可用時用本機退路，
    重試間隔到了的那一個請求先試探遠端，成功就用遠端。"""
    if not isinstance(model, _RemoteCrossEncoder):
        return model, "local"
    if not _remote_down:
        return model, "remote"
    fallback = _get_fallback_model()
    if fallback is None:
        return model, "remote"  # 沒有退路：照舊每筆都試遠端
    if _claim_probe() and _probe_remote(model, deadline):
        return model, "remote"
    return fallback, "local"


def candidate_limit(top_m: int) -> int:
    """由本機 CPU 模型打分時，候選數上限是 `RERANK_FALLBACK_CANDIDATES`；遠端可用時原值。

    本機打分＝本機模式（`RERANK_REMOTE_URL` 空），或遠端模式下遠端不可用且有本機退路。
    本機模型載入失敗時原值：本機模式已熔斷（不打分），遠端模式沒有退路、每筆照常試遠端。"""
    if top_m <= 0:
        return top_m
    settings = get_settings()
    if settings.rerank_remote_url:
        if not _remote_down or _fallback_load_failed:
            return top_m
    elif _load_failed:
        return top_m
    return min(top_m, settings.rerank_fallback_candidates)


@contextlib.contextmanager
def track_backend():
    """包住一次 rerank 呼叫，yield 一個 dict；實際打分後 `dict["backend"]` 是 "remote" 或 "local"。"""
    report: dict = {}
    token = _backend_report.set(report)
    try:
        yield report
    finally:
        _backend_report.reset(token)


def warmup() -> bool:
    """預載模型（web 啟動時於背景執行緒呼叫）。回模型是否可用；不拋例外。

    冷載入實測 44-52s：不預載則首個帶 rerank 的請求必然把載入時間算進逾時預算而
    fail-open，rerank 形同關閉直到有請求「犧牲」一次。

    遠端模式先確認 TEI 跑的是 `RERANK_MODEL`：不符就熔斷（分數尺度不同）；連不上不熔斷，
    直接標記遠端不可用（之後依重試間隔試探）。接著載入本機退路模型；退路載入失敗只記警告。
    """
    global _model, _load_failed
    model = _get_model()
    if not isinstance(model, _RemoteCrossEncoder):
        return model is not None
    expected = get_settings().rerank_model
    try:
        served = model.served_model()
    except Exception:
        logger.warning("remote rerank unreachable at warmup; using local fallback", exc_info=True)
        _note_remote_failure(model, force_down=True)
        _get_fallback_model()
        return True
    if served != expected:
        logger.error(
            "remote rerank serves %r but RERANK_MODEL is %r; disabling rerank", served, expected
        )
        with _lock:
            _model = None
            _load_failed = True
        try:
            model.close()
        except Exception:
            pass
        return False
    _get_fallback_model()
    return True


def _same_request_fallback(n_passages: int, deadline: float | None):
    """遠端失敗的那一筆能不能在同一筆請求內改用本機：可以就回退路模型，否則 None。

    只用已經載入的退路模型（不在請求裡冷載入）；候選數超過 `RERANK_FALLBACK_CANDIDATES`
    或剩餘 deadline 不到 `_LOCAL_FALLBACK_MIN_SECONDS` 就不跑（CPU 單一批次沒有中止點）。"""
    fallback = _fallback_model
    if fallback is None or n_passages > get_settings().rerank_fallback_candidates:
        return None
    if deadline is not None and deadline - _monotonic() < _LOCAL_FALLBACK_MIN_SECONDS:
        return None
    return fallback


def _score_batches(
    model, query: str, passages: list[str], deadline: float | None, *, remote: bool
) -> list[float] | None:
    """分批打分；deadline 到期回 None。遠端失敗記進健康狀態後照原樣拋。"""
    batch_size = model.batch_size if remote else _BATCH_SIZE
    scores: list[float] = []
    for i in range(0, len(passages), batch_size):
        if deadline is not None and _monotonic() >= deadline:
            logger.warning(
                "rerank deadline reached after %d/%d passages; aborting",
                i, len(passages),
            )
            return None
        batch = passages[i : i + batch_size]
        pairs = [(query, p) for p in batch]
        if remote:
            # 單次請求的牆鐘上限：RERANK_REMOTE_TIMEOUT 與剩餘期限取小
            timeout = get_settings().rerank_remote_timeout
            if deadline is not None:
                timeout = max(0.1, min(timeout, deadline - _monotonic()))
            try:
                raw = model.compute_score(pairs, normalize=True, timeout=timeout)
            except Exception:
                _note_remote_failure(model)
                raise
            _note_remote_success(model)
        else:
            raw = model.compute_score(pairs, normalize=True)
        if isinstance(raw, (int, float)):
            raw = [raw]
        scores.extend(float(s) for s in raw)
    return scores


def rerank_scores(
    query: str, passages: list[str], deadline: float | None = None
) -> list[float]:
    """回每個 passage 對 query 的相關度 ∈ [0,1]（sigmoid 正規化）。

    空 passages → []；模型不可用（載入失敗/已熔斷）→ [] → rerank_scored 以形狀不符 fail-open。
    deadline（time.monotonic 基準）到期 → 中止並回 []（同樣走 fail-open）；分批推論使
    中止在批次邊界生效。compute_score 恆回 list；保留 float→list 防禦以相容注入 fake 的單測。

    遠端模式每批（64 筆）一個 HTTP 請求，牆鐘逾時＝min(剩餘 deadline, `RERANK_REMOTE_TIMEOUT`)
    （下限 0.1 秒）；沒有 deadline 時就是 `RERANK_REMOTE_TIMEOUT`。遠端錯誤（含逾時）不熔斷，
    只記進遠端健康狀態；那一筆在 `_same_request_fallback` 允許時改用本機打分（後端記 `local`），
    否則以例外往上拋，由 rerank_scored 接住 fail-open。
    遠端不可用時改用本機退路（`_pick_backend`）；候選數超過 `RERANK_FALLBACK_CANDIDATES`
    （候選數算好之後遠端才被標記不可用）就回 []，不讓 CPU 跑遠端的候選數。
    """
    if not passages:
        return []
    primary = _get_model()
    if primary is None:
        return []
    model, backend = _pick_backend(primary, deadline)
    if model is not primary:
        limit = get_settings().rerank_fallback_candidates
        if len(passages) > limit:
            logger.warning(
                "rerank fallback skipped: %d passages exceed local limit %d", len(passages), limit
            )
            return []
    if backend == "remote":
        try:
            scores = _score_batches(model, query, passages, deadline, remote=True)
        except Exception as exc:
            fallback = _same_request_fallback(len(passages), deadline)
            if fallback is None:
                raise
            logger.warning(
                "remote rerank failed (%s); scoring %d passages locally in the same request",
                type(exc).__name__, len(passages),
            )
            backend = "local"
            scores = _score_batches(fallback, query, passages, deadline, remote=False)
    else:
        scores = _score_batches(model, query, passages, deadline, remote=False)
    if scores is None:
        return []
    report = _backend_report.get()
    if report is not None:
        report["backend"] = backend
    return scores


def rerank_scored(question, scored, *, top_m, timer=None, deadline=None):
    """對 scored 前 top_m 個重排：rerank 分覆蓋 fused、tier/row 保留，head 依
    (tier, rerank 分) 皆降序重排——tier 硬性優先（字面命中永在語意之上），同 tier
    內取最相關者先入，故 select_reports 每報告前 max_passages 段落即重排後最相關者。
    尾段（top_m 之後）保留原 fused 分數與相對序，避免與 select_reports 的門檻尺度不相容。
    推論失敗/形狀不符（含模型不可用回 []）/非有限分數(NaN/inf)/deadline 中止/退化
    → 回原 scored（fail-open）。

    回傳物件同一性契約：所有 fail-open 路徑（含 top_m<=0 與空輸入的 passthrough）
    一律回傳「輸入的同一 list 物件」；成功路徑一律回傳新建 list。
    retrieval_pipeline._rerank_stage 以 `is` 判定 rerank 是否實際套用（多查詢
    降級依據）——改動此同一性即默默破壞降級偵測，守護測試在 tests/test_rerank.py。
    """
    if not scored or top_m <= 0:
        return scored
    try:
        head = scored[:top_m]
        tail = scored[top_m:]
        scores = rerank_scores(
            question, [row.content for (_t, _f, row) in head], deadline=deadline
        )
        if len(scores) != len(head) or not all(math.isfinite(s) for s in scores):
            return scored  # 形狀不符（含模型不可用）/NaN/inf：fail-open
        reranked = sorted(
            ((tier, scores[i], row) for i, (tier, _f, row) in enumerate(head)),
            key=lambda x: (x[0], x[1]),
            reverse=True,
        )
        if timer is not None:
            timer.mark("rerank")
        return reranked + tail
    except Exception:
        logger.warning("rerank failed, fall back to fused order", exc_info=True)
        return scored
