# tests/test_extraction_figures.py
"""圖表區塊（docs/EXTRACTION.md §13）：圖區內的資料標籤另外組成 `figure` 區塊，只進檢索片段。

釘四件事：
1. 版面層——圖說到資料來源之間的詞組成一個區塊；同一圖說底下的幾個圖區是同一張圖。
2. 刻度與資料標籤分開——等差且等距的一欄／一列是座標軸刻度，不當資料；年份軸是類別。
3. 對不上類別就不硬配——只列出圖上的數值。
4. `full_text` 不變——`figure` 區塊不在 `Page.blocks` 裡，`serialize` 的輸出與索引不受影響；
   切塊時圖表片段接在正文片段之後、各自成塊、不套 overlap。

座標取自凱基個股報告的實測值（3324 2024-07-30 第 4 頁、6669 2026-11-06 第 2 頁）。
"""
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.services.chunk import CHUNK_OVERLAP, chunk_document, chunk_figures, chunk_text  # noqa: E402
from app.services.extraction import layout as L  # noqa: E402
from app.services.extraction import model as M  # noqa: E402


def _w(text: str, x0: float, top: float, h: float = 6.0, w: float | None = None, **extra) -> dict:
    width = w if w is not None else 4.0 * len(text)
    return {"text": text, "x0": x0, "x1": x0 + width, "top": top, "bottom": top + h, **extra}


QUARTERS = ["1Q22", "2Q22", "3Q22", "4Q22", "1Q23", "2Q23"]
REVENUE = ["3,786", "3,309", "3,335", "3,428", "3,280", "2,596"]
REGION = (68.0, 293.0, 180.0, 375.0)


def _bar_chart(with_ticks: bool = False) -> list[dict]:
    """單一序列長條圖：圖說、副標、每支 bar 上方的資料標籤、類別軸、資料來源。"""
    words = [
        _w("圖8：季營業收入", 42, 259, h=8, w=60),
        _w("季營業收入，百萬元", 42, 273, h=8, w=70),
        _w("資料來源：凱基", 41, 396, h=8, w=55),
    ]
    for i, (q, v) in enumerate(zip(QUARTERS, REVENUE)):
        cx = 76.0 + 18.0 * i
        words.append(_w(q, cx - 7, 381, w=14))
        words.append(_w(v, cx - 6, 300 + 4 * (i % 3), w=12))
    if with_ticks:
        for k, t in enumerate(["5,000", "4,000", "3,000", "2,000", "1,000", "0"]):
            words.append(_w(t, 62 - 4 * len(t), 295 + 15 * k, w=4.0 * len(t)))
    return words


class FigureValueTests(unittest.TestCase):
    def test_numbers(self):
        cases = {"4,283": 4283.0, "5.71": 5.71, "37%": 37.0, "(1.5)": -1.5, "-2.3": -2.3, "0": 0.0}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(L._fig_value(text), want)

    def test_not_numbers(self):
        for text in ("1Q24", "2026F", "Nov-24", "004", "AWS", "28.9-42.8"):
            with self.subTest(text=text):
                self.assertIsNone(L._fig_value(text))


class FigureBlockTests(unittest.TestCase):
    def test_bar_chart_labels_are_aligned_to_categories(self):
        blocks = L._figure_blocks(_bar_chart(), [], [REGION], 4)
        self.assertEqual(len(blocks), 1)
        b = blocks[0]
        self.assertEqual((b.type, b.page_no), ("figure", 4))
        lines = b.text.split("\n")
        self.assertEqual(lines[0], "【圖表】圖8：季營業收入（季營業收入，百萬元）")
        self.assertIn("1Q22：3,786", lines)
        self.assertIn("2Q23：2,596", lines)
        self.assertEqual(lines[-1], "資料來源：凱基")
        self.assertNotIn("", lines, "區塊內不可以有空行：切塊依空行分段")

    def test_axis_ticks_are_not_data(self):
        """左軸刻度（5,000 … 0，等差、等距、右緣對齊）不可以出現在區塊裡。"""
        text = L._figure_blocks(_bar_chart(with_ticks=True), [], [REGION], 4)[0].text
        for tick in ("5,000", "4,000", "1,000"):
            self.assertNotIn(tick, text)
        self.assertIn("3Q22：3,335", text)
        self.assertNotIn("2,000", text.replace("2,596", ""))

    def test_data_labels_that_are_not_evenly_stepped_survive(self):
        """堆疊長條同一類別上下排的標籤（8、3、39、50）對齊成一欄，但不等差，不是刻度。"""
        col = [{**_w(t, 269, y, w=7), "_v": float(t)} for t, y in (("8", 423), ("3", 428), ("39", 446), ("50", 485))]
        self.assertEqual(L._tick_words(col), set())

    def test_chart_with_only_ticks_emits_nothing(self):
        """沒有資料標籤的折線圖：刻度拿掉後沒有數值，不產生區塊（圖說本來就在正文）。"""
        words = [w for w in _bar_chart(with_ticks=True) if w["text"] not in REVENUE]
        self.assertEqual(L._figure_blocks(words, [], [REGION], 4), [])

    def test_year_axis_is_category_not_data(self):
        words = [_w("圖2：工業用水", 42, 259, h=8, w=60), _w("資料來源：水利署", 41, 396, h=8, w=60)]
        for i, y in enumerate(["2017", "2018", "2019", "2020"]):
            words.append(_w(y, 70 + 25 * i, 381, w=16))
        self.assertEqual(L._figure_blocks(words, [], [REGION], 2), [], "只有年份軸、沒有資料標籤")
        for i, v in enumerate(["12.5", "13.1", "15.8", "17.2"]):
            words.append(_w(v, 72 + 25 * i, 310 - 5 * i, w=12))
        text = L._figure_blocks(words, [], [REGION], 2)[0].text
        self.assertIn("2017：12.5", text)
        self.assertIn("2020：17.2", text)

    def test_unalignable_labels_are_listed_not_paired(self):
        """圓餅圖：沒有類別軸，只列出圖例與圖上的數值，不配對。"""
        words = [
            _w("圖7：營收比重", 311, 89, h=8, w=60),
            _w("智慧型手機", 401, 115, w=30), _w("其他", 437, 115, w=12), _w("筆電", 481, 153, w=12),
            _w("3", 427, 130, w=3), _w("30", 454, 157, w=7), _w("37", 400, 165, w=7), _w("19", 424, 203, w=6),
            _w("資料來源：公司資料", 310, 230, h=8, w=70),
        ]
        text = L._figure_blocks(words, [], [(392.0, 118.0, 479.0, 206.0)], 4)[0].text
        self.assertIn("未對應類別", text)
        self.assertIn("圖例與標籤：智慧型手機、其他、筆電", text)
        for v in ("3", "30", "37", "19"):
            self.assertRegex(text, rf"(^|[、\n]){v}($|[、\n])")
        self.assertNotIn("：3\n", text)

    def test_regions_under_one_caption_are_one_chart(self):
        """分組長條被聚成數個圖區：同一個圖說底下只出一個區塊，類別橫跨各圖區。"""
        words = [_w("圖3：客戶組合", 227, 394, h=8, w=60), _w("資料來源：公司資料", 226, 534, h=8, w=70)]
        cats = [("2021", 273), ("2022", 313), ("2024", 394), ("2025", 434)]
        for i, (c, cx) in enumerate(cats):
            words.append(_w(c, cx - 7, 513, w=14))
            words.append(_w(str(50 - i), cx - 3.5, 485, w=7))
            words.append(_w(str(8 + i), cx - 3.5, 424, w=7))
        blocks = L._figure_blocks(words, [], [(262.0, 420.0, 366.0, 525.0), (383.0, 420.0, 446.0, 525.0)], 2)
        self.assertEqual(len(blocks), 1)
        self.assertIn("2021：8、50", blocks[0].text)
        self.assertIn("2025：11、47", blocks[0].text)

    def test_table_words_and_rotated_text_are_ignored(self):
        words = _bar_chart() + [
            _w("9,999", 100, 320, w=12, upright=False),  # 直排字
            _w("8,888", 500, 320, w=12),  # 在表格裡
        ]
        text = L._figure_blocks(words, [(480.0, 300.0, 560.0, 340.0)], [REGION], 4)[0].text
        self.assertNotIn("9,999", text)
        self.assertNotIn("8,888", text)

    def test_uncaptioned_region_needs_more_labels(self):
        """沒有圖說的圖區：兩三個數字不成一個片段（期貨晨報實測「0、-40」）。"""
        few = [_w("0", 100, 320, w=4), _w("-40", 130, 340, w=10)]
        self.assertEqual(L._figure_blocks(few, [], [REGION], 7), [])
        many = few + [_w("12", 90, 300, w=7), _w("57", 150, 310, w=7)]
        text = L._figure_blocks(many, [], [REGION], 7)[0].text
        self.assertTrue(text.startswith("【圖表】第 7 頁的圖表"))

    def test_no_regions_no_blocks(self):
        self.assertEqual(L._figure_blocks(_bar_chart(), [], [], 4), [])


class FullTextUnchangedTests(unittest.TestCase):
    """守門：圖表區塊不可以進 `full_text`。"""

    def _doc(self, figures: tuple) -> M.Document:
        blocks = (
            M.Block(type="title", page_no=1, order=0, bbox=(40, 40, 300, 60), text="季報"),
            M.Block(type="figure_caption", page_no=1, order=1, bbox=(40, 250, 300, 260), text="圖8：季營業收入"),
            M.Block(type="paragraph", page_no=1, order=2, bbox=(40, 400, 300, 420), text="正文段落。"),
        )
        return M.Document("pdfplumber", "v", (M.Page(1, 595.0, 842.0, blocks, figures=figures),))

    def test_serialize_ignores_figure_blocks(self):
        text = "【圖表】圖8：季營業收入\n1Q22：3,786"
        fig = M.Block(type="figure", page_no=1, order=0, bbox=(40, 250, 300, 400), text=text)
        without, with_fig = self._doc(()), self._doc((fig,))
        self.assertEqual(M.serialize_with_index(with_fig), M.serialize_with_index(without))
        self.assertEqual(M.serialize(with_fig, drop=()), M.serialize(without, drop=()))
        self.assertEqual(len(with_fig.blocks()), 3)
        self.assertEqual(M.figure_texts(with_fig), ((1, fig.text),))
        self.assertEqual(M.figure_texts(without), ())

    def test_figure_block_text_starts_with_the_mark(self):
        text = L._figure_blocks(_bar_chart(), [], [REGION], 4)[0].text
        self.assertTrue(text.startswith(M.FIGURE_MARK))


class ChunkFiguresTests(unittest.TestCase):
    FIG = "\n".join(
        [
            "【圖表】圖8：季營業收入（百萬元）",
            "各類別的數值（同一類別由上到下）：",
            "1Q22：3,786",
            "2Q22：3,309",
            "資料來源：凱基",
        ]
    )

    def test_one_chunk_per_figure_with_caption(self):
        chunks = chunk_figures([self.FIG, (5, self.FIG.replace("圖8", "圖9"))])
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0], self.FIG)
        self.assertTrue(chunks[1].startswith("【圖表】圖9"))

    def test_long_figure_is_split_by_line_and_every_piece_carries_the_caption(self):
        head = "【圖表】圖1：很多類別"
        body = [f"類別{i:03d}：{1000 + i}、{2000 + i}" for i in range(120)]
        chunks = chunk_figures(["\n".join([head, *body])], size=300)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertTrue(c.startswith(head + "\n"))
            self.assertLessEqual(len(c), 300)
        got = [ln for c in chunks for ln in c.split("\n")[1:]]
        self.assertEqual(got, body, "每一行只出現一次、順序不變、不從行中間切")

    def test_document_chunks_are_text_chunks_then_figures(self):
        prose = "\n\n".join(f"第{i}段。" + "內容" * 150 for i in range(4))
        base = chunk_text(prose)
        chunks = chunk_document(prose, [(2, self.FIG)])
        self.assertEqual(chunks[: len(base)], base, "正文片段的內容與順序不因圖表而變")
        self.assertEqual(chunks[len(base):], [self.FIG])
        self.assertNotIn(base[-1][-CHUNK_OVERLAP:], chunks[-1], "圖表片段不接前一塊的尾巴")
        self.assertEqual(chunk_document(prose), base)

    def test_figures_alone_do_not_make_a_document(self):
        self.assertEqual(chunk_document("", [self.FIG]), [])

    def test_empty_and_nul(self):
        self.assertEqual(chunk_figures(["", "  \n "]), [])
        self.assertEqual(chunk_figures(["【圖表】圖1\x00\n1Q22：1"]), ["【圖表】圖1\n1Q22：1"])


if __name__ == "__main__":
    unittest.main()
