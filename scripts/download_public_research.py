"""下載外資官網公開 PDF 研報／觀點（獨立腳本，不呼叫 LLM、不碰 DB）。

覆蓋來源見 ``scripts/_public_research.SOURCES``：高盛、大和總研、野村控股／投信、
美銀 Institute，以及摩通／大通／瑞銀／花旗的「頁上若有 PDF 再收」通用收割。

這**不是**賣方研究入口（需登入的 Marquee、MS Research 等）的替代品；那些內容本腳本
拿不到。落地後可把輸出目錄接到 folder 連接器（``[connectors.sources.*.path]``），
側檔已寫 ``title``／``report_date``／``source``。

瑞銀等被邊緣擋（403）的來源加 ``--browser``，用本機 CloakBrowser 開頁並點下載：

    uv pip install 'cloakbrowser<0.7' 'playwright==1.55.0'   # 可重用 ~/.cloakbrowser/chromium-146*
    uv run python scripts/download_public_research.py --browser --source ubs --limit 3

本機網頁介面（勾選來源、看進度）::

    uv run python scripts/public_research_ui.py

用法::

    # 列出來源
    uv run python scripts/download_public_research.py --list-sources

    # 只探清單（不寫檔）
    uv run python scripts/download_public_research.py --dry-run --source dir --limit 5

    # 下載到 data/public_research/（預設）
    uv run python scripts/download_public_research.py --source goldman_sachs,dir --limit 10

    # 補 2026-08-06（含）之後：有日期窗時發現不先截斷，篩完再下
    uv run python scripts/download_public_research.py \\
        --source goldman_sachs,dir,nomura_holdings,bofa_institute \\
        --since 2026-08-06

    # 全部來源（HTML 為主的來源可能 0 篇）
    uv run python scripts/download_public_research.py --all --limit 20
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts._public_research import (  # noqa: E402
    SOURCES,
    RunOptions,
    list_sources,
    run_download,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "public_research"


def _parse_sources(raw: str | None, *, all_sources: bool) -> list[str]:
    if all_sources:
        return list(SOURCES)
    if not raw:
        raise SystemExit("請指定 --source（逗號分隔）或 --all；可用 --list-sources 查看")
    names = [s.strip() for s in raw.split(",") if s.strip()]
    unknown = [n for n in names if n not in SOURCES]
    if unknown:
        known = "、".join(SOURCES)
        raise SystemExit(f"未知來源：{', '.join(unknown)}（可用：{known}）")
    seen: set[str] = set()
    out: list[str] = []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="下載外資官網公開 PDF 研報（零 LLM）",
    )
    p.add_argument("--list-sources", action="store_true", help="列出可選來源後結束")
    p.add_argument("--source", help="來源 id，逗號分隔（見 --list-sources）")
    p.add_argument("--all", action="store_true", help="跑全部來源")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"落地目錄（預設 {DEFAULT_OUT}）")
    p.add_argument("--limit", type=int, default=None, help="每個來源最多下載幾篇（發現階段截斷）")
    p.add_argument("--delay", type=float, default=1.0, help="請求間隔秒數（預設 1）")
    p.add_argument("--dry-run", action="store_true", help="只列將下載的 URL，不寫檔")
    p.add_argument(
        "--enrich-titles",
        action="store_true",
        help="大和總研額外抓文章頁標題（較慢）",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="忽略狀態檔，已成功的也重抓（仍會寫新雜湊檔名若內容變了）",
    )
    p.add_argument(
        "--browser",
        action="store_true",
        help="用 CloakBrowser 開頁（瑞銀等 403 來源必需；PDF 以頁內 click 下載）",
    )
    p.add_argument(
        "--headed",
        action="store_true",
        help="搭配 --browser：顯示視窗（除錯用）",
    )
    p.add_argument(
        "--since",
        help="只收下報告日期 ≥ 此日（YYYY-MM-DD，含當日）；有設時發現階段不先截斷",
    )
    p.add_argument(
        "--until",
        help="只收下報告日期 ≤ 此日（YYYY-MM-DD，含當日）",
    )
    args = p.parse_args(argv)

    if args.list_sources:
        for sid, label in list_sources():
            print(f"{sid}\t{label}")
        return 0

    try:
        sources = _parse_sources(args.source, all_sources=args.all)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2

    summary = run_download(
        RunOptions(
            sources=sources,
            out_dir=args.out,
            limit=args.limit,
            delay=args.delay,
            dry_run=args.dry_run,
            enrich_titles=args.enrich_titles,
            force=args.force,
            browser=args.browser,
            headed=args.headed,
            since=args.since,
            until=args.until,
        ),
    )
    return summary.rc


if __name__ == "__main__":
    raise SystemExit(main())
