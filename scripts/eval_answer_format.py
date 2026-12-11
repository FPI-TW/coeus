"""主答寫法的格式統計（純文字規則，不呼叫 LLM、不連 DB）。

讀 `eval/run_ragas.py --dump-io <目錄>` 寫出的逐題 JSON（每檔有 `question` 與 `answer`），對每份回答檢查：

- `lead_number`：首段（跳過標題行後的第一個段落）有數字。
- `lead_cited`：首段有來源編號 `[n]`。
- `lead_intro_only`：首段只是引言（以「：」結尾、或以「以下」開頭），沒有直接給答案。
- `internal_terms`：回答出現系統內部用語（`INTERNAL_TERMS`）的次數。
- `caution`：有「解讀時要注意」這類段落（標題行或粗體行含「注意」）。
- `caveats`：否定句與提醒句的句數（句子含「未提供」「無法確認」這類字樣，結尾的提議句不算）。
- `uncited_caveats`：其中沒有來源編號的句數（句子含「未提供」「無法確認」
  這類字樣，而且同一行從這一句起到行尾都沒有 `[n]`；行尾的來源編號視為涵蓋同一行前面的句子）。
- `closing_offer`：最後一行是提議下一步的句子（問句，或含「需要的話」這類字樣）。
- `headings`、`chars`：標題行數與字數。

比較題（`is_comparison`：題目問各家看法、比較、差異）另外列一組比率，因為「注意」段與分來源條列只要求這類開放題。
給多個目錄時逐一列出，方便看改動前後的差別。

用法：
  uv run python scripts/eval_answer_format.py <dump-io 目錄> [<dump-io 目錄> ...]
  uv run python scripts/eval_answer_format.py <目錄> --json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

INTERNAL_TERMS = ("片段", "脈絡", "檢索", "上下文")

_CITE_RE = re.compile(r"\[\d+\]")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S")
_BOLD_LINE_RE = re.compile(r"^\s*(?:[-*]\s+)?\*\*[^*]+\*\*[：:]?\s*$")
_COMPARISON_RE = re.compile(r"各家|比較|怎麼看|分歧|差異|有何不同|不同看法")
_OFFER_RE = re.compile(r"需要的話|如果需要|若需要|需要我|要不要|是否需要|可以再|可以幫你|可以幫您|可以進一步")
_INTRO_RE = re.compile(r"^(?:以下|下面)")
# 否定句與提醒句：說研報沒寫什麼、或提醒不能怎麼解讀。這類句子沒有研報內容可對，忠實度查核判不支持。
_CAVEAT_RE = re.compile(
    r"未提供|沒有提供|未列|未提及|未說明|未涵蓋|未給|未更新|並未|尚未|缺少|缺乏|資料不足|不足以|"
    r"無法確認|無法判斷|無法比較|無法查證|無從|找不到|查不到|不能直接|不宜直接|不宜|未必|"
    r"沒有(?:給|列|更新|提|說明|涵蓋|另|明確|相關|可比)|可能已過時|需留意|須留意|應留意"
)
_SENTENCE_END_RE = re.compile(r"[。！？!?；;]")


def is_comparison(question: str) -> bool:
    return bool(_COMPARISON_RE.search(question or ""))


def _is_heading(line: str) -> bool:
    return bool(_HEADING_RE.match(line) or _BOLD_LINE_RE.match(line))


def lead_paragraph(answer: str) -> str:
    """跳過開頭的標題行後的第一個段落（到空行或下一個標題為止）。"""
    lines: list[str] = []
    for raw in (answer or "").splitlines():
        line = raw.strip()
        if not line:
            if lines:
                break
            continue
        if _is_heading(line):
            if lines:
                break
            continue
        lines.append(line)
    return "\n".join(lines)


def last_line(answer: str) -> str:
    for raw in reversed((answer or "").splitlines()):
        if raw.strip():
            return raw.strip()
    return ""


def caveats(answer: str, *, uncited_only: bool = False) -> list[str]:
    """否定句與提醒句；`uncited_only` 時只留沒有來源編號的（定義見模組 docstring）。"""
    lines = [raw.strip() for raw in (answer or "").splitlines() if raw.strip()]
    if lines and (lines[-1].endswith(("？", "?")) or _OFFER_RE.search(lines[-1])):
        lines = lines[:-1]  # 結尾的提議句
    found: list[str] = []
    for line in lines:
        start = 0
        for match in list(_SENTENCE_END_RE.finditer(line)) + [None]:
            end = match.end() if match else len(line)
            sentence = re.sub(r"^(?:[-*]\s+)+", "", _CITE_RE.sub("", line[start:end]).strip())
            cited = bool(_CITE_RE.search(line[start:]))
            if sentence and _CAVEAT_RE.search(sentence) and not (uncited_only and cited):
                found.append(sentence)
            start = end
    return found


def uncited_caveats(answer: str) -> list[str]:
    return caveats(answer, uncited_only=True)


def check_answer(question: str, answer: str) -> dict:
    lead = lead_paragraph(answer)
    plain_lead = re.sub(r"^\*\*[^*]{1,12}[：:]\*\*\s*", "", lead)  # 「**結論：**」這種行內標籤不算內容
    tail = last_line(answer)
    lines = (answer or "").splitlines()
    return {
        "comparison": is_comparison(question),
        "lead_number": bool(re.search(r"\d", _CITE_RE.sub("", plain_lead))),
        "lead_cited": bool(_CITE_RE.search(lead)),
        "lead_intro_only": bool(plain_lead.endswith(("：", ":")) or _INTRO_RE.match(plain_lead)),
        "internal_terms": sum((answer or "").count(term) for term in INTERNAL_TERMS),
        "caution": any("注意" in line and (_is_heading(line) or line.strip().startswith("**")) for line in lines),
        "caveats": len(caveats(answer)),
        "uncited_caveats": len(uncited_caveats(answer)),
        "closing_offer": bool(tail.endswith(("？", "?")) or _OFFER_RE.search(tail)),
        "headings": sum(1 for line in lines if _is_heading(line)),
        "chars": len(re.sub(r"\s", "", answer or "")),
    }


def load_dump_dir(directory: Path) -> list[dict]:
    """讀一個 --dump-io 目錄；略過 manifest 與沒有回答的檔。依 id 排序。"""
    rows = []
    for path in sorted(directory.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("answer"), str):
            continue
        rows.append({"id": doc.get("id") or path.stem, "question": doc.get("question") or "", "answer": doc["answer"]})
    return rows


def _rate(rows: list[dict], key: str) -> float | None:
    return round(sum(1 for r in rows if r[key]) / len(rows), 3) if rows else None


def summarize(checks: list[dict]) -> dict:
    """整組與比較題各一份；`*_answers` 是出現該項的回答數、`*_total` 是總次數。"""
    out: dict = {}
    for name, rows in (("all", checks), ("comparison", [c for c in checks if c["comparison"]])):
        out[name] = {
            "n": len(rows),
            "lead_number": _rate(rows, "lead_number"),
            "lead_cited": _rate(rows, "lead_cited"),
            "lead_intro_only": _rate(rows, "lead_intro_only"),
            "internal_terms_answers": sum(1 for r in rows if r["internal_terms"]),
            "internal_terms_total": sum(r["internal_terms"] for r in rows),
            "caution": _rate(rows, "caution"),
            "caveats_total": sum(r["caveats"] for r in rows),
            "uncited_caveats_answers": sum(1 for r in rows if r["uncited_caveats"]),
            "uncited_caveats_total": sum(r["uncited_caveats"] for r in rows),
            "closing_offer": _rate(rows, "closing_offer"),
            "headings_mean": round(sum(r["headings"] for r in rows) / len(rows), 1) if rows else None,
            "chars_mean": round(sum(r["chars"] for r in rows) / len(rows)) if rows else None,
        }
    return out


def analyze_dir(directory: Path) -> dict:
    rows = load_dump_dir(directory)
    cases = [{"id": r["id"], "question": r["question"], **check_answer(r["question"], r["answer"])} for r in rows]
    return {"dir": str(directory), "summary": summarize(cases), "cases": cases}


_LABELS = (
    ("n", "題數"),
    ("lead_number", "首段有數字"),
    ("lead_cited", "首段有來源編號"),
    ("lead_intro_only", "首段只是引言"),
    ("internal_terms_answers", "出現內部用語的回答數"),
    ("internal_terms_total", "內部用語出現次數"),
    ("caution", "有「注意」段"),
    ("caveats_total", "否定／提醒句數（含有引用的）"),
    ("uncited_caveats_answers", "有無引用否定／提醒句的回答數"),
    ("uncited_caveats_total", "無引用否定／提醒句數"),
    ("closing_offer", "結尾有提議"),
    ("headings_mean", "平均標題行數"),
    ("chars_mean", "平均字數"),
)


def render(results: list[dict]) -> str:
    out: list[str] = []
    for group, title in (("all", "全部題目"), ("comparison", "比較題")):
        out.append(f"## {title}")
        out.append("| 項目 | " + " | ".join(Path(r["dir"]).name for r in results) + " |")
        out.append("|---|" + "---|" * len(results))
        for key, label in _LABELS:
            cells = ["-" if r["summary"][group][key] is None else str(r["summary"][group][key]) for r in results]
            out.append(f"| {label} | " + " | ".join(cells) + " |")
        out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="主答寫法的格式統計（不呼叫 LLM）")
    parser.add_argument("dirs", nargs="+", help="run_ragas.py --dump-io 寫出的目錄，可給多個")
    parser.add_argument("--json", action="store_true", help="輸出逐題結果的 JSON")
    args = parser.parse_args(argv)
    results = []
    for name in args.dirs:
        directory = Path(name)
        if not directory.is_dir():
            print(f"不是目錄：{name}", file=sys.stderr)
            return 2
        result = analyze_dir(directory)
        if not result["cases"]:
            print(f"目錄裡沒有帶回答的 JSON：{name}", file=sys.stderr)
            return 2
        results.append(result)
    print(json.dumps(results, ensure_ascii=False, indent=2) if args.json else render(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
