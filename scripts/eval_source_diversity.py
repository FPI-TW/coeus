"""選篇的來源分布量測：對題集跑「檢索＋選篇」（不呼叫 LLM），比較 ASK_MAX_REPORTS_PER_SOURCE 的幾個值。

每題先做一次 `hybrid_search`，印出候選池各來源（`research_report.source`）的研報篇數，再對每個上限值
記錄選進脈絡的來源數與各來源篇數，以及 rerank 候選（`retrieval_pipeline.rerank_head_first` 的 head）涵蓋的來源。

- `--rerank-top-m 0`（預設）：不重排，選篇直接對同一份檢索結果跑 `build_context`（確定性、秒級）。
- `--rerank-top-m N`：每個上限值各走一次 `retrieve_context`（與問答路徑相同，含 cross-encoder 重排），
  上限以模組常數 `answer.ASK_MAX_REPORTS_PER_SOURCE` 切換。會載入重排模型或打遠端 rerank；開跑前先暖機
  （冷載入會吃掉第一題的逾時預算），逾時用 `ASK_RERANK_TIMEOUT`，每個上限值記 `rerank_applied`
  （False＝那一次逾時或失敗、選篇退回融合序）。

相對時間窗比照問答路徑：問題明確問過去時那一題是 0，否則 `ASK_RELATIVE_WINDOW_DAYS`。只讀 DB。

用法：
  uv run python scripts/eval_source_diversity.py --dataset <題集.json>
  uv run python scripts/eval_source_diversity.py --dataset <題集.json> --caps 0,2,3 --rerank-top-m 16 --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402
from app.services import answer as _answer  # noqa: E402
from app.services import rerank as _rerank  # noqa: E402
from app.services.answer import build_context, is_historical_question  # noqa: E402
from app.services.db import SessionFactory  # noqa: E402
from app.services.embed import embed_query_cached  # noqa: E402
from app.services.retrieval import hybrid_search  # noqa: E402
from app.services.retrieval_pipeline import rerank_head_first, retrieve_context  # noqa: E402

_UNKNOWN = "(未標來源)"


def load_questions(path: Path, limit: int | None) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    questions = [
        {"id": q.get("id") or f"q{i + 1:03d}", "question": q["question"], "filters": q.get("filters") or {}}
        for i, q in enumerate(payload.get("questions", []))
        if q.get("question")
    ]
    if not questions:
        raise ValueError("題集是空的")
    return questions[:limit] if limit else questions


def source_counts(report_ids, source_of: dict) -> dict[str, int]:
    """各來源的研報篇數（同一篇只算一次），篇數多的在前、同數照來源名。"""
    seen: list = []
    for rid in report_ids:
        if rid not in seen:
            seen.append(rid)
    counts = Counter(source_of.get(rid) or _UNKNOWN for rid in seen)
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def distribution(report_ids, source_of: dict) -> dict:
    counts = source_counts(report_ids, source_of)
    total = sum(counts.values())
    return {
        "reports": total,
        "sources": len(counts),
        "top_share": round(max(counts.values()) / total, 3) if total else None,
        "by_source": counts,
    }


def summarize(cases: list[dict], caps: list[int]) -> dict:
    """每個上限值跨題的平均：選進脈絡的篇數、來源數、最大來源佔比，以及 head 的來源數。"""
    out: dict = {}
    for cap in caps:
        key = str(cap)
        rows = [c["caps"][key] for c in cases if key in c.get("caps", {})]
        sel = [r["selected"] for r in rows]
        heads = [r["head"] for r in rows if r.get("head")]

        def _mean(values):
            values = [v for v in values if v is not None]
            return round(sum(values) / len(values), 3) if values else None

        out[key] = {
            "n": len(rows),
            "reports_mean": _mean([s["reports"] for s in sel]),
            "sources_mean": _mean([s["sources"] for s in sel]),
            "top_share_mean": _mean([s["top_share"] for s in sel]),
            "min_sources": min((s["sources"] for s in sel), default=None),
            "head_sources_mean": _mean([h["sources"] for h in heads]),
            "rerank_not_applied": sum(1 for r in rows if r.get("rerank_applied") is False),
        }
    return out


async def measure_question(q: dict, caps: list[int], *, rerank_top_m: int, head_m: int) -> dict:
    settings = get_settings()
    question, filters = q["question"], q["filters"]
    today = datetime.now(timezone(timedelta(hours=8))).date()
    window = 0 if is_historical_question(question, today) else settings.ask_relative_window_days
    qvec = await asyncio.to_thread(embed_query_cached, question)
    async with SessionFactory() as session:
        scored = await hybrid_search(
            session, question, qvec, k=settings.ask_retrieval_k, dense_scan=settings.ask_dense_scan, **filters,
        )
    source_of = {row.report_id: row.source for (_t, _f, row) in scored}
    case: dict = {
        "id": q["id"],
        "question": question,
        "relative_window_days": window,
        "pool": distribution([row.report_id for (_t, _f, row) in scored], source_of),
        "caps": {},
    }
    for cap in caps:
        arranged, head_n = rerank_head_first(
            scored, top_m=head_m, max_passages=settings.ask_max_passages,
            relative_window_days=window, max_per_source=cap,
        )
        head = distribution([row.report_id for (_t, _f, row) in arranged[:head_n]], source_of)
        applied = None
        if rerank_top_m > 0:
            stats: dict = {}
            original = _answer.ASK_MAX_REPORTS_PER_SOURCE
            _answer.ASK_MAX_REPORTS_PER_SOURCE = cap
            try:
                sources, _context = await retrieve_context(
                    question, k=settings.ask_retrieval_k, dense_scan=settings.ask_dense_scan,
                    max_reports=settings.ask_max_reports, max_passages=settings.ask_max_passages,
                    max_chars=settings.ask_max_context_chars, filters=filters,
                    rerank_top_m=rerank_top_m, rerank_timeout=settings.ask_rerank_timeout,
                    relative_window_days=window, stats=stats,
                )
            finally:
                _answer.ASK_MAX_REPORTS_PER_SOURCE = original
            applied = bool(stats.get("rerank_applied"))
        else:
            sources, _context = build_context(
                scored, max_reports=settings.ask_max_reports, max_passages=settings.ask_max_passages,
                max_chars=settings.ask_max_context_chars, relative_window_days=window, max_per_source=cap,
            )
        case["caps"][str(cap)] = {
            "selected": distribution([s.report_id for s in sources], source_of),
            "head": head,
            "rerank_applied": applied,
        }
    return case


async def run(questions: list[dict], caps: list[int], *, rerank_top_m: int, head_m: int) -> dict:
    cases = []
    if rerank_top_m > 0:
        await asyncio.to_thread(_rerank.warmup)
    for q in questions:  # 逐題依序：重排名額有限，並行只會互相排隊
        try:
            cases.append(await measure_question(q, caps, rerank_top_m=rerank_top_m, head_m=head_m))
        except Exception as exc:  # 單題失敗不中斷整批
            cases.append({"id": q["id"], "question": q["question"], "error": f"{type(exc).__name__}: {exc}"})
    ok = [c for c in cases if "error" not in c]
    return {
        "config": {
            "caps": caps,
            "rerank_top_m": rerank_top_m,
            "head_m": head_m,
            "max_reports": get_settings().ask_max_reports,
            "measured_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        },
        "summary": summarize(ok, caps),
        "n_errors": len(cases) - len(ok),
        "cases": cases,
    }


def _fmt_counts(counts: dict) -> str:
    return " ".join(f"{name}:{n}" for name, n in counts.items()) or "-"


def print_report(report: dict) -> None:
    cfg = report["config"]
    print(
        f"上限值 {cfg['caps']}，rerank_top_m={cfg['rerank_top_m']}，head_m={cfg['head_m']}，"
        f"max_reports={cfg['max_reports']}"
    )
    for case in report["cases"]:
        print(f"\n{case['id']} {case['question']}")
        if "error" in case:
            print(f"  失敗：{case['error']}")
            continue
        pool = case["pool"]
        print(f"  候選池 {pool['reports']} 篇／{pool['sources']} 個來源：{_fmt_counts(pool['by_source'])}")
        for cap, row in case["caps"].items():
            sel, head = row["selected"], row["head"]
            print(
                f"  上限 {cap}：入選 {sel['reports']} 篇／{sel['sources']} 個來源（{_fmt_counts(sel['by_source'])}）"
                f"；head {head['reports']} 篇／{head['sources']} 個來源"
            )
    print("\n上限值  題數  平均篇數  平均來源數  最少來源數  最大來源佔比  head 平均來源數")
    for cap, s in report["summary"].items():
        print(
            f"{cap:>6}  {s['n']:>4}  {s['reports_mean']!s:>8}  {s['sources_mean']!s:>10}  {s['min_sources']!s:>10}"
            f"  {s['top_share_mean']!s:>12}  {s['head_sources_mean']!s:>15}"
        )
    missed = sum(s["rerank_not_applied"] for s in report["summary"].values())
    if missed:
        print(f"\n重排有 {missed} 次沒套用（逾時或失敗），那幾次的選篇是融合序")
    if report["n_errors"]:
        print(f"\n{report['n_errors']} 題失敗")


def parse_caps(raw: str) -> list[int]:
    caps = [int(part) for part in raw.split(",") if part.strip()]
    if not caps or any(c < 0 for c in caps):
        raise argparse.ArgumentTypeError("--caps 是逗號分隔的非負整數，例如 0,2,3")
    return list(dict.fromkeys(caps))


def _main() -> None:
    parser = argparse.ArgumentParser(description="選篇的來源分布量測（不呼叫 LLM）")
    parser.add_argument("--dataset", required=True, help="題集 JSON（questions[].question／filters）")
    parser.add_argument("--caps", type=parse_caps, default=[0, 2, 3], help="要比較的每來源上限，逗號分隔（0＝不限）")
    parser.add_argument("--rerank-top-m", type=int, default=0, help=">0 時走 retrieve_context 並重排前 N 個候選")
    parser.add_argument(
        "--head-m", type=int, default=None, help="量 head 來源分布用的候選數（預設＝rerank-top-m，0 時 16）",
    )
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--json", action="store_true", help="改輸出完整 JSON 到 stdout")
    args = parser.parse_args()
    try:
        questions = load_questions(Path(args.dataset), args.limit)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"讀不到題集 {args.dataset}：{exc}\n")
    head_m = args.head_m if args.head_m is not None else (args.rerank_top_m or 16)
    report = asyncio.run(run(questions, args.caps, rerank_top_m=max(0, args.rerank_top_m), head_m=head_m))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    if report["n_errors"]:
        sys.exit(1)


if __name__ == "__main__":
    _main()
