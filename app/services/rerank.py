"""BGE cross-encoder 重排（CPU）。模型延遲載入並快取為單例（比照 embed.py）。

插在 hybrid_search 之後、build_context 之前（見 retrieval_pipeline）。同 tier 內重排：
rerank 分 sigmoid 正規化 [0,1] 覆蓋被重排候選的 fused、tier 保留；尾段維持原分數保 recall。
fail-open：載入/推論失敗回原融合序。

後端用 transformers 直跑 cross-encoder（AutoModelForSequenceClassification），
非 FlagEmbedding.FlagReranker——後者在 transformers>=5 呼叫已移除的
tokenizer.prepare_for_model 而 AttributeError（embed 的 BGEM3FlagModel 走另一路徑不受影響）。
transformers/torch 皆既有依賴，故仍零新增。

`RERANK_REMOTE_URL` 有值時改走遠端 GPU 上的 TEI（text-embeddings-inference）`/rerank`
（`_RemoteCrossEncoder`），本機不載入模型。遠端錯誤（連線、逾時、HTTP 狀態、JSON 形狀）
只讓該次請求 fail-open，不觸發 `_load_failed` 熔斷：遠端晃一下不該讓 rerank 關到重啟為止。
只有暖機時確認遠端跑的不是 `RERANK_MODEL` 才熔斷（分數尺度不同，寧可關掉）。

兩條路徑的截斷不同：本機在 tokenizer 截到 512 token；遠端交給 TEI 截到模型上限
（bge-reranker-v2-m3 為 8192 token）。query＋片段不超過 512 token 時兩邊看到的輸入相同；
超過的片段（主要是大表格 chunk）遠端看得到後半段，分數可能與本機不同。
"""

from __future__ import annotations

import logging
import math
import threading
from time import monotonic as _monotonic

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
# 沒有 deadline 的呼叫（離線量測）用的讀取逾時；線上一律由 deadline 換算。
_REMOTE_DEFAULT_TIMEOUT = 60.0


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
    單一數字的逾時是 httpx 各階段（連線、讀、寫）各自的上限，不是整個請求的總時限；
    連線階段另以 `_REMOTE_CONNECT_TIMEOUT` 封頂。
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

    def compute_score(self, pairs, normalize: bool = False, timeout: float | None = None) -> list[float]:
        pairs = list(pairs)
        if not pairs:
            return []
        query = pairs[0][0]
        if any(q != query for q, _ in pairs):
            raise ValueError("remote rerank: 同一次呼叫只能有一個 query")
        resp = self._client.post(
            f"{self._base}/rerank",
            json={"query": query, "texts": [p for _, p in pairs], "raw_scores": True, "truncate": True},
            headers=self._headers,
            timeout=self._timeout(timeout),
        )
        resp.raise_for_status()
        items = resp.json()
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

    def served_model(self) -> str:
        """TEI `/info` 的 model_id；連不上或非 2xx 時拋例外。"""
        resp = self._client.get(
            f"{self._base}/info",
            headers=self._headers,
            timeout=self._timeout(_REMOTE_CONNECT_TIMEOUT),
        )
        resp.raise_for_status()
        return str(resp.json().get("model_id", ""))

    def close(self) -> None:
        self._client.close()


def _get_model():
    """回單例 cross-encoder；載入失敗回 None 並熔斷（不再重試），呼叫端 fail-open。

    遠端模式回 `_RemoteCrossEncoder`：建構不連網、不 import torch／transformers。"""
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


def warmup() -> bool:
    """預載模型（web 啟動時於背景執行緒呼叫）。回模型是否可用；不拋例外。

    冷載入實測 44-52s：不預載則首個帶 rerank 的請求必然把載入時間算進逾時預算而
    fail-open，rerank 形同關閉直到有請求「犧牲」一次。

    遠端模式不載入模型，改成確認 TEI 跑的是 `RERANK_MODEL`：不符就熔斷（分數尺度不同）；
    連不上只記警告、不熔斷，之後的請求各自 fail-open。
    """
    global _model, _load_failed
    model = _get_model()
    if not isinstance(model, _RemoteCrossEncoder):
        return model is not None
    expected = get_settings().rerank_model
    try:
        served = model.served_model()
    except Exception:
        logger.warning("remote rerank unreachable at warmup; requests will fail open", exc_info=True)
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
    return True


def rerank_scores(
    query: str, passages: list[str], deadline: float | None = None
) -> list[float]:
    """回每個 passage 對 query 的相關度 ∈ [0,1]（sigmoid 正規化）。

    空 passages → []；模型不可用（載入失敗/已熔斷）→ [] → rerank_scored 以形狀不符 fail-open。
    deadline（time.monotonic 基準）到期 → 中止並回 []（同樣走 fail-open）；分批推論使
    中止在批次邊界生效。compute_score 恆回 list；保留 float→list 防禦以相容注入 fake 的單測。

    遠端模式每批（64 筆）一個 HTTP 請求，逾時＝剩餘 deadline（下限 0.1 秒）；遠端錯誤
    以例外往上拋，由 rerank_scored 接住 fail-open，不熔斷。
    """
    if not passages:
        return []
    model = _get_model()
    if model is None:
        return []
    remote = isinstance(model, _RemoteCrossEncoder)
    batch_size = model.batch_size if remote else _BATCH_SIZE
    scores: list[float] = []
    for i in range(0, len(passages), batch_size):
        if deadline is not None and _monotonic() >= deadline:
            logger.warning(
                "rerank deadline reached after %d/%d passages; aborting",
                i, len(passages),
            )
            return []
        batch = passages[i : i + batch_size]
        pairs = [(query, p) for p in batch]
        if remote:
            # HTTP 逾時綁剩餘期限：被放棄的請求不再占住 rerank 名額
            timeout = None if deadline is None else max(0.1, deadline - _monotonic())
            raw = model.compute_score(pairs, normalize=True, timeout=timeout)
        else:
            raw = model.compute_score(pairs, normalize=True)
        if isinstance(raw, (int, float)):
            raw = [raw]
        scores.extend(float(s) for s in raw)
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
