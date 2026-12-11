"""scripts/eval_answer_format.py：主答寫法的格式統計（純文字規則）。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import eval_answer_format as fmt  # noqa: E402

STRUCTURED = """各家對甲公司 2027 年資本支出的估計落在 650 億至 800 億美元 [1][2]。

### 各家看法
- 乙投顧（2026/10/7）：800 億美元 [1]
- 丙投顧（2026/7/1）：650 億至 700 億美元 [2]

### 解讀時要注意
- 最新一份報告是 2026/10/7 [1]。

需要把各家數字整理成對照表嗎？"""

LEGACY = """## 甲公司資本支出

**結論：**參考片段中只有兩家提出明確金額 [1][2]。

### 券商預估
- 乙投顧：800 億美元 [1]

**整體比較：**片段未提供其他券商的數字。"""


class CheckAnswerTests(unittest.TestCase):
    def test_structured_answer_passes_every_check(self):
        c = fmt.check_answer("甲公司 2027 年的資本支出，各家券商怎麼看？", STRUCTURED)
        self.assertTrue(c["comparison"])
        self.assertTrue(c["lead_number"])
        self.assertTrue(c["lead_cited"])
        self.assertFalse(c["lead_intro_only"])
        self.assertEqual(c["internal_terms"], 0)
        self.assertTrue(c["caution"])
        self.assertTrue(c["closing_offer"])
        self.assertEqual(c["headings"], 2)

    def test_legacy_answer_is_flagged(self):
        c = fmt.check_answer("甲公司的營運展望如何", LEGACY)
        self.assertFalse(c["comparison"])
        self.assertFalse(c["lead_number"])  # 來源編號裡的數字不算
        self.assertEqual(c["internal_terms"], 2)
        self.assertFalse(c["caution"])
        self.assertFalse(c["closing_offer"])

    def test_lead_skips_headings_and_detects_intro_only(self):
        text = "# 標題\n\n**小標**\n\n第一段。\n第二行。\n\n第三段。"
        self.assertEqual(fmt.lead_paragraph(text), "第一段。\n第二行。")
        c = fmt.check_answer("問", "以下整理各家看法：\n\n- 甲：800 億 [1]")
        self.assertTrue(c["lead_intro_only"])
        self.assertFalse(c["lead_number"])

    def test_closing_offer_accepts_statement_form(self):
        self.assertTrue(fmt.check_answer("問", "答案是 5% [1]。\n\n需要的話可以整理成對照表。")["closing_offer"])
        self.assertFalse(fmt.check_answer("問", "答案是 5% [1]。")["closing_offer"])

    def test_caution_needs_a_heading_or_bold_line(self):
        self.assertFalse(fmt.check_answer("問", "這點值得注意，毛利率是 5% [1]。")["caution"])
        self.assertTrue(fmt.check_answer("問", "毛利率 5% [1]。\n\n**解讀時要注意**\n- 資料到 7 月 [1]。")["caution"])


class UncitedCaveatTests(unittest.TestCase):
    def test_counts_negative_sentences_without_a_citation(self):
        answer = (
            "甲投顧估 800 億美元 [1]。\n\n"
            "### 解讀時要注意\n"
            "- 現有資料缺少其他機構的可比數字，也沒有提供管理層指引。\n"
            "- 乙投顧的報告未列 2027 年金額 [3]。\n"
            "- 兩份報告口徑不同，不能直接比較。最新一份是 10 月 7 日 [2]\n"
            "- 無法確認是否更新。另見丙投顧的估計 [4]。這部分資料不足。\n\n"
            "需要把沒有提供數字的機構也列進對照表嗎？"
        )
        found = fmt.uncited_caveats(answer)
        # 第一點沒有編號；第二、三點行尾有編號；第四點只有最後一句落在編號之後；提議句不算。
        self.assertEqual(found, ["現有資料缺少其他機構的可比數字，也沒有提供管理層指引。", "這部分資料不足。"])
        checked = fmt.check_answer("問", answer)
        self.assertEqual(checked["uncited_caveats"], 2)
        self.assertEqual(checked["caveats"], 5)  # 另含有編號的「未列」「不能直接比較」「無法確認」

    def test_positive_scope_statement_is_not_a_caveat(self):
        self.assertEqual(fmt.uncited_caveats("以下依甲、乙、丙三家的報告整理 [2][4][5]。"), [])
        self.assertEqual(fmt.uncited_caveats("以下依甲、乙兩家的報告整理。"), [])


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, name, doc):
        (self.dir / name).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def test_summary_splits_comparison_questions(self):
        self._write("q001.json", {"id": "q001", "question": "各家券商怎麼看？", "answer": STRUCTURED})
        self._write("q002.json", {"id": "q002", "question": "甲公司的營運展望如何", "answer": LEGACY})
        self._write("manifest.json", {"dataset": "x"})  # 沒有 answer 的檔略過
        (self.dir / "broken.json").write_text("{", encoding="utf-8")
        result = fmt.analyze_dir(self.dir)
        self.assertEqual([c["id"] for c in result["cases"]], ["q001", "q002"])
        self.assertEqual(result["summary"]["all"]["n"], 2)
        self.assertEqual(result["summary"]["all"]["caution"], 0.5)
        self.assertEqual(result["summary"]["all"]["internal_terms_answers"], 1)
        self.assertEqual(result["summary"]["all"]["uncited_caveats_answers"], 1)
        self.assertEqual(result["summary"]["all"]["uncited_caveats_total"], 1)
        self.assertEqual(result["summary"]["comparison"]["n"], 1)
        self.assertEqual(result["summary"]["comparison"]["closing_offer"], 1.0)
        self.assertIn("比較題", fmt.render([result]))

    def test_main_rejects_missing_or_empty_dir(self):
        self.assertEqual(fmt.main([str(self.dir / "nope")]), 2)
        self.assertEqual(fmt.main([str(self.dir)]), 2)


if __name__ == "__main__":
    unittest.main()
