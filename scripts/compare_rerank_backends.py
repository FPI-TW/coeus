#!/usr/bin/env python3
"""本機 CPU 與遠端 GPU（TEI）兩個 rerank 後端的比對：遠端 smoke 與排序一致性。

存在理由：`RERANK_REMOTE_URL` 把問答的 cross-encoder 重排從本機 CPU 換成遠端 TEI 的 `/rerank`
（`app/services/rerank.py` 的 `_RemoteCrossEncoder`）。換後端之前要先回答兩件事，而且都不該花 LLM 額度：

1. **遠端能不能用**（`--smoke`）：跑的是不是 `RERANK_MODEL`、沒帶 Bearer 會不會被拒、16 筆與 50 筆
   一次往返要多久、純網路往返佔多少。只打遠端，不需要 DB，也不載入任何模型。
2. **兩邊排出來的名次一不一樣**（預設模式）：同一組 (問題, 片段) 分別給本機 `_CrossEncoder` 與遠端
   `_RemoteCrossEncoder` 打分，逐題比名次與分數。遠端的浮點精度與截斷由 TEI 決定（本機固定截 512 token），
   所以分數不會逐位相同，要看的是名次有沒有動。

候選的取法與線上問答相同、不另寫一份：`hybrid_search`（`k` 用 `/api/ask` 的預設 8，`dense_scan` 讀
`ASK_DENSE_SCAN`）之後經 `retrieval_pipeline.rerank_head_first`（`max_passages` 讀 `ASK_MAX_PASSAGES`，
相對時間窗讀 `ASK_RELATIVE_WINDOW_DAYS`，問過去的題目照 `answer.is_historical_question` 改成 0）取前 N 個。
不帶篩選條件——`scripts/bench_load.py` 打 `/api/ask` 時也只送問題，兩邊量的是同一批候選。
兩個後端各自照線上的批次大小送（本機 `rerank._BATCH_SIZE`、遠端 `_RemoteCrossEncoder.batch_size`）。

預設模式不讀 `RERANK_REMOTE_URL` 來決定「現在用哪個後端」：兩個後端都直接建構，本機那個一定是 CPU。
耗時只是參考（本機那邊沒有併發、沒有排隊）；端到端延遲用 `scripts/bench_load.py` 打真實端點量。

網址與金鑰讀 `RERANK_REMOTE_URL`／`RERANK_REMOTE_API_KEY`（環境變數，沒有就讀 repo 根 `.env`；`--url` 可覆寫
網址）。金鑰只放進請求標頭，不印出、不寫進結果檔，也不能從命令列帶。

結果寫 `data/metrics/rerank-compare-<時間戳>.json`（smoke 是 `rerank-smoke-<時間戳>.json`）。
**結果檔不含片段原文**：每個候選只記 chunk_id、字數、兩邊的分數與名次。

用法：
  uv run python scripts/compare_rerank_backends.py --smoke                 # 只打遠端
  uv run python scripts/compare_rerank_backends.py --smoke --repeat 20
  uv run python scripts/compare_rerank_backends.py                         # 前 8 題 × 16／50 候選
  uv run python scripts/compare_rerank_backends.py --limit 4 --sizes 16

退出碼：0＝跑完（smoke 另要求三項檢查都過）；1＝smoke 有檢查沒過，或有題目比不出來（仍會寫出結果檔）；
2＝前置條件不成立（沒設遠端網址、題集讀不到）。排序一致性不設門檻，是否可接受由讀結果的人判斷。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.env_loader import load_env_file  # noqa: E402

DEFAULT_OUT_DIR = REPO_ROOT / "data" / "metrics"
QUESTION_SET = REPO_ROOT / "eval" / "ragas_questions.json"
DEFAULT_SIZES = (16, 50)
TOP_K = 5
# /api/ask 的 AskRequest.k 預設值，也是 bench_load.py 送的值。
ASK_K = 8
_LOCAL_BATCH_FALLBACK = 16

_SMOKE_QUERY = "台積電的先進製程資本支出與營收展望如何？"
_SMOKE_PHRASES = (
    "台積電先進製程需求強勁，資本支出逐年增加。",
    "全球半導體產業受庫存去化影響，短期營收承壓。",
    "人工智慧伺服器需求帶動高頻寬記憶體成長。",
    "公司毛利率受匯率與產品組合影響。",
)


# ---------------------------------------------------------------- 排序統計（純函式）


def rank_order(scores: list[float]) -> list[int]:
    """依分數由高到低的索引序；同分照輸入順序（與 rerank_scored 的穩定排序一致）。"""
    return sorted(range(len(scores)), key=lambda i: (-scores[i], i))


def ranks(scores: list[float]) -> list[int]:
    """每個項目的名次（1 起算，同分照輸入順序分先後）。"""
    out = [0] * len(scores)
    for position, index in enumerate(rank_order(scores), start=1):
        out[index] = position
    return out


def _average_ranks(scores: list[float]) -> list[float]:
    """同分取平均名次（Spearman 用）。"""
    order = rank_order(scores)
    out = [0.0] * len(scores)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and scores[order[end + 1]] == scores[order[start]]:
            end += 1
        average = (start + end) / 2 + 1
        for position in range(start, end + 1):
            out[order[position]] = average
        start = end + 1
    return out


def kendall_tau(a: list[float], b: list[float]) -> float | None:
    """Kendall tau-b（同分校正）。少於 2 筆或任一邊全部同分＝None（沒有定義）。"""
    if len(a) != len(b):
        raise ValueError("kendall_tau: 兩邊筆數不同")
    concordant = discordant = ties_a = ties_b = 0
    for i in range(len(a)):
        for j in range(i + 1, len(a)):
            da, db = a[i] - a[j], b[i] - b[j]
            if da == 0 and db == 0:
                continue
            if da == 0:
                ties_a += 1
            elif db == 0:
                ties_b += 1
            elif (da > 0) == (db > 0):
                concordant += 1
            else:
                discordant += 1
    denominator = ((concordant + discordant + ties_a) * (concordant + discordant + ties_b)) ** 0.5
    if denominator == 0:
        return None
    return (concordant - discordant) / denominator


def spearman(a: list[float], b: list[float]) -> float | None:
    """Spearman 等級相關（同分取平均名次後算 Pearson）。少於 2 筆或任一邊全部同分＝None。"""
    if len(a) != len(b):
        raise ValueError("spearman: 兩邊筆數不同")
    if len(a) < 2:
        return None
    ra, rb = _average_ranks(a), _average_ranks(b)
    mean_a, mean_b = sum(ra) / len(ra), sum(rb) / len(rb)
    covariance = sum((x - mean_a) * (y - mean_b) for x, y in zip(ra, rb))
    variance_a = sum((x - mean_a) ** 2 for x in ra)
    variance_b = sum((y - mean_b) ** 2 for y in rb)
    if variance_a == 0 or variance_b == 0:
        return None
    return covariance / (variance_a * variance_b) ** 0.5


def top_k_overlap(a: list[float], b: list[float], k: int = TOP_K) -> int:
    """兩邊各自前 k 名裡相同的項目數（不看先後）。"""
    return len(set(rank_order(a)[:k]) & set(rank_order(b)[:k]))


def compare_scores(local: list[float], remote: list[float], *, top_k: int = TOP_K) -> dict:
    """同一組候選兩個後端的分數 → 一致性指標。"""
    if len(local) != len(remote):
        raise ValueError("compare_scores: 兩邊筆數不同")
    tau, rho = kendall_tau(local, remote), spearman(local, remote)
    return {
        "n": len(local),
        "kendall_tau": None if tau is None else round(tau, 6),
        "spearman": None if rho is None else round(rho, 6),
        "top_k": top_k,
        "top_k_overlap": top_k_overlap(local, remote, top_k),
        "order_identical": rank_order(local) == rank_order(remote),
        "max_abs_score_delta": max((abs(x - y) for x, y in zip(local, remote)), default=0.0),
    }


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    position = (len(xs) - 1) * q
    lo, hi = int(position), min(int(position) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (position - lo)


def timing_summary(seconds: list[float]) -> dict:
    return {
        "n": len(seconds),
        "p50_s": round(percentile(seconds, 0.5), 4),
        "p95_s": round(percentile(seconds, 0.95), 4),
        "min_s": round(min(seconds), 4) if seconds else 0.0,
        "max_s": round(max(seconds), 4) if seconds else 0.0,
    }


def summarize(comparisons: list[dict]) -> dict:
    """逐題結果 → 每種候選數一列彙總。比不出來的題目（帶 error）只計數，不進統計。"""
    out: dict[str, dict] = {}
    for size in sorted({c["requested"] for c in comparisons}):
        rows = [c for c in comparisons if c["requested"] == size]
        ok = [c for c in rows if not c.get("error")]
        taus = [c["kendall_tau"] for c in ok if c["kendall_tau"] is not None]
        rhos = [c["spearman"] for c in ok if c["spearman"] is not None]
        out[str(size)] = {
            "questions": len(rows),
            "errors": len(rows) - len(ok),
            "candidates_min": min((c["n"] for c in ok), default=0),
            "order_identical": sum(1 for c in ok if c["order_identical"]),
            "kendall_tau_min": round(min(taus), 6) if taus else None,
            "kendall_tau_mean": round(sum(taus) / len(taus), 6) if taus else None,
            "spearman_min": round(min(rhos), 6) if rhos else None,
            "top_k_overlap_min": min((c["top_k_overlap"] for c in ok), default=None),
            "max_abs_score_delta": max((c["max_abs_score_delta"] for c in ok), default=None),
            "local_median_s": round(statistics.median(c["local_s"] for c in ok), 3) if ok else None,
            "remote_median_s": round(statistics.median(c["remote_s"] for c in ok), 3) if ok else None,
        }
    return out


def candidate_records(chunk_ids: list[str], lengths: list[int], local: list[float], remote: list[float]) -> list[dict]:
    """結果檔裡每個候選的那一列：識別碼、字數、分數與名次，不含片段原文。"""
    local_ranks, remote_ranks = ranks(local), ranks(remote)
    return [
        {
            "chunk_id": str(chunk_ids[i]),
            "chars": lengths[i],
            "local_score": local[i],
            "remote_score": remote[i],
            "local_rank": local_ranks[i],
            "remote_rank": remote_ranks[i],
        }
        for i in range(len(chunk_ids))
    ]


# ---------------------------------------------------------------- 兩個後端的打分


def make_client(api_key: str = "", *, timeout: float = 60.0, transport=None):
    """給遠端後端用的 httpx client。金鑰只進標頭；`transport` 給測試注入 `httpx.MockTransport`。"""
    import httpx

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    kwargs = {"transport": transport} if transport is not None else {}
    return httpx.Client(headers=headers, timeout=httpx.Timeout(timeout, connect=10.0), **kwargs)


def score_in_batches(model, query: str, passages: list[str], batch_size: int) -> tuple[list[float], float]:
    """照線上 `rerank_scores` 的分批方式打分（sigmoid 後的分數），回 (分數, 秒數)。"""
    started = time.perf_counter()
    scores: list[float] = []
    for start in range(0, len(passages), batch_size):
        pairs = [(query, passage) for passage in passages[start:start + batch_size]]
        scores.extend(float(s) for s in model.compute_score(pairs, normalize=True))
    return scores, time.perf_counter() - started


def host_of(url: str) -> str:
    """結果檔與輸出只留主機名（不留路徑與查詢字串）。"""
    return urlsplit(url).hostname or ""


def synthetic_passages(n: int) -> list[str]:
    """固定的合成片段（80–600 字），與 bench_load 的離線微基準同一種造法；不含任何研報內容。"""
    return [
        (_SMOKE_PHRASES[i % len(_SMOKE_PHRASES)] * (1 + (i * 13) % 45))[:80 + (i * 137) % 520]
        for i in range(n)
    ]


# ---------------------------------------------------------------- smoke


def run_smoke(
    url: str, api_key: str, *, expected_model: str, repeat: int = 10,
    sizes: tuple[int, ...] = DEFAULT_SIZES, timeout: float = 60.0, transport=None,
) -> dict:
    """只打遠端。回結果 dict（`ok`＝三項檢查都過）；連不上或回錯誤時記在 `error`，不拋例外。"""
    import httpx

    from app.services import rerank

    base = url.rstrip("/")
    result: dict = {
        "kind": "rerank_smoke",
        "started": datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": host_of(base),
        "expected_model": expected_model,
        "repeat": repeat,
        "checks": {},
        "timings": {},
        "error": None,
    }
    checks = result["checks"]
    client = make_client(api_key, timeout=timeout, transport=transport)
    anonymous = make_client("", timeout=timeout, transport=transport)
    try:
        encoder = rerank._RemoteCrossEncoder(base, client=client)
        result["remote_batch_size"] = encoder.batch_size

        served = encoder.served_model()
        checks["model"] = {"served": served, "ok": served == expected_model}

        # 不帶 Bearer：TEI 設了 --api-key 時回 401。回 200 代表端點對外裸奔。
        response = anonymous.post(
            f"{base}/rerank", json={"query": _SMOKE_QUERY, "texts": ["測試"], "raw_scores": True},
        )
        checks["unauthenticated_rejected"] = {"status": response.status_code, "ok": response.status_code == 401}

        score_in_batches(encoder, _SMOKE_QUERY, synthetic_passages(min(sizes)), encoder.batch_size)  # 暖機，不計時
        scored_ok = True
        for size in sizes:
            passages = synthetic_passages(size)
            seconds = []
            for _ in range(repeat):
                scores, elapsed = score_in_batches(encoder, _SMOKE_QUERY, passages, encoder.batch_size)
                scored_ok = scored_ok and len(scores) == size and all(0.0 <= s <= 1.0 for s in scores)
                seconds.append(round(elapsed, 4))
            result["timings"][str(size)] = {
                **timing_summary(seconds),
                "requests_per_call": -(-size // encoder.batch_size),
                "seconds": seconds,
            }
        # 1 筆極短片段：推論時間趨近零，量到的幾乎就是網路往返（含 TLS 與代理）。
        seconds = []
        for _ in range(repeat):
            _scores, elapsed = score_in_batches(encoder, "測試", ["測試"], encoder.batch_size)
            seconds.append(round(elapsed, 4))
        result["timings"]["network_roundtrip"] = {**timing_summary(seconds), "seconds": seconds}
        checks["scores"] = {"ok": scored_ok}
    except httpx.HTTPStatusError as exc:
        result["error"] = f"http_{exc.response.status_code}"
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        result["error"] = exc.__class__.__name__
    finally:
        client.close()
        anonymous.close()
    result["ok"] = result["error"] is None and all(c["ok"] for c in checks.values())
    return result


def print_smoke(result: dict) -> None:
    checks = result["checks"]
    print(f"遠端      {result['host']}")
    if "model" in checks:
        mark = "符合" if checks["model"]["ok"] else f"不符（預期 {result['expected_model']}）"
        print(f"模型      {checks['model']['served']}｜{mark}")
    if "unauthenticated_rejected" in checks:
        c = checks["unauthenticated_rejected"]
        print(f"未帶金鑰  HTTP {c['status']}｜{'已拒絕' if c['ok'] else '沒有回 401'}")
    for key, label in [(str(k), f"{k} 筆") for k in sorted(int(k) for k in result["timings"] if k.isdigit())] + [
        ("network_roundtrip", "網路往返")
    ]:
        t = result["timings"].get(key)
        if t:
            extra = f"｜每次 {t['requests_per_call']} 個請求" if "requests_per_call" in t else "（1 筆極短片段）"
            stats = f"p50 {t['p50_s']:.3f}s／p95 {t['p95_s']:.3f}s／max {t['max_s']:.3f}s"
            print(f"{label:8s}  {stats}（{t['n']} 次）{extra}")
    if result["error"]:
        print(f"錯誤      {result['error']}")
    print(f"結論      {'通過' if result['ok'] else '未通過'}")


# ---------------------------------------------------------------- 排序一致性


def load_questions(path: Path, limit: int | None) -> list[dict]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"讀不到題集 {path}：{exc}") from None
    questions = [
        {"id": q.get("id") or f"q{i + 1:03d}", "question": q["question"]}
        for i, q in enumerate(payload.get("questions", []))
        if q.get("question")
    ]
    if not questions:
        raise RuntimeError("題集是空的")
    return questions[:limit] if limit else questions


def compare_candidates(
    local_model, remote_model, query: str, chunk_ids: list[str], passages: list[str],
    *, local_batch: int, remote_batch: int,
) -> dict:
    """同一組候選給兩個後端打分並比對。回傳不含片段原文。"""
    local, local_s = score_in_batches(local_model, query, passages, local_batch)
    remote, remote_s = score_in_batches(remote_model, query, passages, remote_batch)
    return {
        **compare_scores(local, remote),
        "local_s": round(local_s, 3),
        "remote_s": round(remote_s, 3),
        "candidates": candidate_records(chunk_ids, [len(p) for p in passages], local, remote),
    }


async def collect_candidates(question: str, sizes: tuple[int, ...], *, k: int) -> dict[int, list]:
    """問答路徑實際會送進 rerank 的候選：hybrid_search → rerank_head_first 的 head。每種候選數各取一次。"""
    from app.config import get_settings
    from app.services.answer import is_historical_question
    from app.services.db import SessionFactory
    from app.services.embed import embed_query_cached
    from app.services.retrieval import hybrid_search
    from app.services.retrieval_pipeline import rerank_head_first

    settings = get_settings()
    qvec = await asyncio.to_thread(embed_query_cached, question)
    async with SessionFactory() as session:
        scored = await hybrid_search(session, question, qvec, k=k, dense_scan=settings.ask_dense_scan)
    # 與 answer 的問答路徑相同：問過去的題目不套相對時間窗；日期以台北時區切。
    today = datetime.now(timezone(timedelta(hours=8))).date()
    window_days = 0 if is_historical_question(question, today) else settings.ask_relative_window_days
    out: dict[int, list] = {}
    for size in sizes:
        arranged, head_n = rerank_head_first(
            scored, top_m=size, max_passages=settings.ask_max_passages, relative_window_days=window_days,
        )
        out[size] = [row for (_tier, _fused, row) in arranged[:head_n]]
    return out


async def run_compare(args, url: str, api_key: str) -> dict:
    from app.config import get_settings
    from app.services import rerank

    settings = get_settings()
    questions = load_questions(Path(args.questions), args.limit)
    sizes = tuple(args.sizes)
    local_batch = int(getattr(rerank, "_BATCH_SIZE", _LOCAL_BATCH_FALLBACK))

    print(f"題集      {Path(args.questions).name}（取 {len(questions)} 題）")
    print(f"候選數    {'、'.join(str(s) for s in sizes)}｜k={args.k}、dense_scan={settings.ask_dense_scan}、"
          f"max_passages={settings.ask_max_passages}、時間窗 {settings.ask_relative_window_days} 天")
    print(f"遠端      {host_of(url)}")
    print("載入本機 cross-encoder（CPU）…", flush=True)
    try:
        local_model = await asyncio.to_thread(rerank._CrossEncoder, settings.rerank_model)
    except Exception as exc:
        raise RuntimeError(f"本機 rerank 模型載入失敗（{exc.__class__.__name__}）：先確認權重已快取") from None
    client = make_client(api_key, timeout=args.timeout)
    remote_model = rerank._RemoteCrossEncoder(url, client=client)
    result: dict = {
        "kind": "rerank_compare",
        "started": datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": host_of(url),
        "model": settings.rerank_model,
        "question_set": Path(args.questions).name,
        "sizes": list(sizes),
        "params": {
            "k": args.k,
            "dense_scan": settings.ask_dense_scan,
            "max_passages": settings.ask_max_passages,
            "relative_window_days": settings.ask_relative_window_days,
            "local_batch_size": local_batch,
            "remote_batch_size": remote_model.batch_size,
        },
        "comparisons": [],
    }
    try:
        try:
            result["remote_model"] = await asyncio.to_thread(remote_model.served_model)
            # 暖機：兩邊各打一筆，不計時（本機第一次推論含 lazy init，遠端第一次含 TLS 交握）。
            await asyncio.to_thread(score_in_batches, local_model, "測試", ["測試"], local_batch)
            await asyncio.to_thread(score_in_batches, remote_model, "測試", ["測試"], remote_model.batch_size)
        except Exception as exc:
            raise RuntimeError(f"遠端 rerank 不能用（{exc.__class__.__name__}）：先跑 --smoke 確認") from None
        if result["remote_model"] != settings.rerank_model:
            raise RuntimeError(f"遠端跑的是 {result['remote_model']}，不是 RERANK_MODEL（{settings.rerank_model}）")
        for index, item in enumerate(questions, start=1):
            by_size = await collect_candidates(item["question"], sizes, k=args.k)
            for size in sizes:
                rows = by_size[size]
                record = {"id": item["id"], "question": item["question"], "requested": size}
                try:
                    record.update(await asyncio.to_thread(
                        compare_candidates, local_model, remote_model, item["question"],
                        [row.chunk_id for row in rows], [row.content for row in rows],
                        local_batch=local_batch, remote_batch=remote_model.batch_size,
                    ))
                    status = (f"n={record['n']} tau={_fmt(record['kendall_tau'])} "
                              f"CPU {record['local_s']:.1f}s／遠端 {record['remote_s']:.2f}s")
                except Exception as exc:  # 單題失敗不中止整輪；訊息只留例外類別（不帶請求內容）
                    record.update({"error": exc.__class__.__name__, "n": len(rows)})
                    status = f"失敗：{exc.__class__.__name__}"
                result["comparisons"].append(record)
                print(f"  [{index}/{len(questions)}] {item['id']} × {size:<3d} {status}", flush=True)
    finally:
        client.close()
    result["ended"] = datetime.now().astimezone().isoformat(timespec="seconds")
    result["summary"] = summarize(result["comparisons"])
    return result


def _fmt(value, digits: int = 4) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def format_summary(result: dict) -> str:
    lines = [
        "",
        "| 候選數 | 題數 | 名次完全一致 | Kendall tau 最低／平均 | Spearman 最低 | 前 5 名重疊最低 "
        "| 最大分數差 | CPU 中位數 | 遠端中位數 |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for size, s in result["summary"].items():
        done = s["questions"] - s["errors"]
        delta = "—" if s["max_abs_score_delta"] is None else f"{s['max_abs_score_delta']:.2e}"
        overlap = "—" if s["top_k_overlap_min"] is None else f"{s['top_k_overlap_min']}/{TOP_K}"
        lines.append(
            f"| {size} | {done}/{s['questions']} | {s['order_identical']}/{done} "
            f"| {_fmt(s['kendall_tau_min'])}／{_fmt(s['kendall_tau_mean'])} | {_fmt(s['spearman_min'])} "
            f"| {overlap} | {delta} | {_fmt(s['local_median_s'], 2)}s | {_fmt(s['remote_median_s'], 2)}s |"
        )
    short = [c for c in result["comparisons"] if not c.get("error") and c["n"] < c["requested"]]
    if short:
        names = "、".join("{}×{}（實得 {}）".format(c["id"], c["requested"], c["n"]) for c in short)
        lines.append(f"候選不足的題目：{names}")
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI


def _sizes(value: str) -> list[int]:
    try:
        sizes = [int(part) for part in value.split(",") if part.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError("要是逗號分隔的整數，例如 16,50") from None
    if not sizes or any(s < 1 for s in sizes):
        raise argparse.ArgumentTypeError("候選數要 >= 1")
    return sizes


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="本機 CPU 與遠端 TEI 兩個 rerank 後端的比對（smoke／排序一致性）")
    p.add_argument("--smoke", action="store_true", help="只打遠端：模型、認證與往返秒數；不需要 DB")
    p.add_argument("--url", default=None, help="遠端 TEI 網址（預設讀 RERANK_REMOTE_URL）")
    p.add_argument("--repeat", type=int, default=10, help="smoke 每種筆數計時幾次（預設 10，另暖機 1 次）")
    p.add_argument("--questions", default=str(QUESTION_SET), help="題集 JSON（預設 eval/ragas_questions.json）")
    p.add_argument("--limit", type=int, default=8, help="取題集前 N 題（預設 8）")
    p.add_argument("--sizes", type=_sizes, default=list(DEFAULT_SIZES), help="候選數，逗號分隔（預設 16,50）")
    p.add_argument("--k", type=int, default=ASK_K, help=f"hybrid_search 的 k（預設 {ASK_K}，同 /api/ask）")
    p.add_argument("--timeout", type=float, default=60.0, help="遠端單一請求逾時秒數")
    p.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="結果檔輸出目錄")
    return p


def _write(out_dir: str, prefix: str, result: dict) -> Path:
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{prefix}-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.repeat < 1 or args.limit < 1 or args.k < 1:
        print("--repeat、--limit、--k 都要 >= 1", file=sys.stderr)
        return 2
    load_env_file(REPO_ROOT / ".env")
    from app.config import get_settings

    settings = get_settings()
    url = (args.url or settings.rerank_remote_url).strip().rstrip("/")
    if not url:
        print("沒有遠端網址：設 RERANK_REMOTE_URL（環境變數或 repo 根 .env）或帶 --url", file=sys.stderr)
        return 2
    api_key = settings.rerank_remote_api_key

    if args.smoke:
        result = run_smoke(
            url, api_key, expected_model=settings.rerank_model, repeat=args.repeat,
            sizes=tuple(args.sizes), timeout=args.timeout,
        )
        print_smoke(result)
        print(f"結果      {_write(args.out_dir, 'rerank-smoke', result)}")
        return 0 if result["ok"] else 1

    try:
        result = asyncio.run(run_compare(args, url, api_key))
    except RuntimeError as exc:
        print(f"前置條件不成立：{exc}", file=sys.stderr)
        return 2
    print(format_summary(result))
    print(f"結果      {_write(args.out_dir, 'rerank-compare', result)}")
    return 1 if any(c.get("error") for c in result["comparisons"]) else 0


if __name__ == "__main__":
    sys.exit(main())
