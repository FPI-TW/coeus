# tests/test_signal_extract.py
import json
import sys
import unittest
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.services.signal_extract import (  # noqa: E402
    EXTRACTION_VERSION,
    STANCE_CONSTRUCTIVENESS,
    TARGET_NOTE_IMPLAUSIBLE,
    TARGET_NOTE_INLINE_PRICE,
    TARGET_NOTE_TABLE_COLUMN,
    THESIS_DIMENSIONS,
    ReportContext,
    build_rows,
    drop_implausible_targets,
    implausible_target_note,
    normalize_currency,
    normalize_rating,
    parse_signal,
)


def _ctx(codes, report_id="r1", market="TW", broker="券商甲"):
    return ReportContext(
        report_id=report_id,
        market=market,
        broker=broker,
        report_date=date(2026, 7, 11),
        requested_codes=list(codes),
    )


def _full_signal(code="2330"):
    return {
        "instrument_code": code,
        "rating": {"raw": "買進", "evidence": "維持買進評等，目標價上調"},
        "target_price": {
            "value": 1220,
            "currency": "NT$",
            "horizon": "12M",
            "evidence": "目標價由 1120 元調升至 1220 元",
        },
        "eps_estimates": [
            {
                "fiscal_year": 2026,
                "period": "FY",
                "currency": "NT$",
                "value": 66.4,
                "unit": "per_share",
                "evidence": "預估 2026 年 EPS 66.4 元",
            }
        ],
        "thesis": {
            "outlook": {"stance": "positive", "summary": "需求改善", "evidence": "能見度改善"},
            "catalyst": {"stance": "positive", "summary": "封裝供給", "evidence": "供給趨緩"},
            "risk": {"stance": "rising", "summary": "匯率風險", "evidence": "匯率壓抑毛利"},
            "valuation": {"stance": "fair", "summary": "估值合理", "evidence": "本益比維持"},
        },
    }


def _raw(*signals):
    return json.dumps({"signals": list(signals)}, ensure_ascii=False)


class RatingMapTests(unittest.TestCase):
    def test_buy_family(self):
        for raw in ("買進", "買入", "加碼", "buy", "Strong Buy", "add"):
            self.assertEqual(normalize_rating(raw), "buy", raw)

    def test_overweight_family(self):
        for raw in ("增持", "優於大盤", "outperform", "Accumulate", "區間偏多",
                    "增加持股", "維持增加持股評等", "逢低承接"):  # 實測 KGI 用語
            self.assertEqual(normalize_rating(raw), "overweight", raw)

    def test_neutral_family(self):
        for raw in ("中立", "持有", "區間操作", "hold", "Neutral", "符合大盤"):
            self.assertEqual(normalize_rating(raw), "neutral", raw)

    def test_underweight_family(self):
        for raw in ("減碼", "減持", "劣於大盤", "reduce", "Underperform"):
            self.assertEqual(normalize_rating(raw), "underweight", raw)

    def test_sell_family(self):
        for raw in ("賣出", "sell", "Strong Sell"):
            self.assertEqual(normalize_rating(raw), "sell", raw)

    def test_full_sentence_keyword(self):
        # 整句：子字串命中「買進」
        self.assertEqual(normalize_rating("本次調升評等至買進"), "buy")
        # 「賣出」須先於「賣」命中
        self.assertEqual(normalize_rating("下調至賣出"), "sell")

    def test_case_and_whitespace(self):
        self.assertEqual(normalize_rating("  BUY  "), "buy")
        self.assertEqual(normalize_rating("OutPerform"), "overweight")

    def test_unknown(self):
        for raw in ("未評等", "無評等", "", None, 123, "隨便亂打的字"):
            self.assertEqual(normalize_rating(raw), "unknown", raw)


class CurrencyTests(unittest.TestCase):
    def test_twd_synonyms(self):
        for raw in ("NT$", "台幣", "新台幣", "TWD", "twd"):
            self.assertEqual(normalize_currency(raw), "TWD", raw)

    def test_usd_synonyms(self):
        for raw in ("US$", "美元", "USD"):
            self.assertEqual(normalize_currency(raw), "USD", raw)

    def test_other_currencies(self):
        self.assertEqual(normalize_currency("港元"), "HKD")
        self.assertEqual(normalize_currency("人民幣"), "CNY")
        self.assertEqual(normalize_currency("RMB"), "CNY")

    def test_never_converts(self):
        # 給 USD 絕不會變成 TWD（只正規化、不換算）
        self.assertEqual(normalize_currency("USD"), "USD")
        self.assertNotEqual(normalize_currency("美元"), "TWD")

    def test_unknown_passthrough(self):
        self.assertEqual(normalize_currency("gbp"), "GBP")  # 未知代碼原樣大寫
        self.assertIsNone(normalize_currency(""))
        self.assertIsNone(normalize_currency(None))


class StanceContractTests(unittest.TestCase):
    """thesis stance 詞彙契約：四維齊全、各維度序位 +1/0/−1 完整。"""

    def test_four_dimensions(self):
        self.assertEqual(set(THESIS_DIMENSIONS), set(STANCE_CONSTRUCTIVENESS.keys()))

    def test_each_dimension_has_full_scale(self):
        for dim, m in STANCE_CONSTRUCTIVENESS.items():
            self.assertEqual(sorted(m.values()), [-1, 0, 1], dim)


class BuildRowsValidTests(unittest.TestCase):
    def test_full_signal_is_valid(self):
        parsed = parse_signal(_raw(_full_signal()), ["2330"])
        rows = build_rows(_ctx(["2330"]), parsed)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r.instrument_code, "2330")
        self.assertEqual(r.extraction_status, "valid")
        self.assertIsNone(r.error_detail)
        self.assertEqual(r.rating_raw, "買進")
        self.assertEqual(r.rating_normalized, "buy")
        self.assertEqual(r.target_price, 1220.0)
        self.assertEqual(r.target_currency, "TWD")  # NT$ → TWD
        self.assertEqual(len(r.eps_estimates), 1)
        self.assertEqual(r.eps_estimates[0]["currency"], "TWD")
        self.assertEqual(set(r.thesis_dimensions.keys()), set(THESIS_DIMENSIONS))
        self.assertEqual(r.extraction_version, EXTRACTION_VERSION)
        self.assertEqual(r.broker, "券商甲")
        self.assertEqual(r.report_date, date(2026, 7, 11))
        # 原始 payload 保留供追溯
        self.assertEqual(r.raw_payload["instrument_code"], "2330")


class BuildRowsPartialTests(unittest.TestCase):
    def test_target_missing_currency_downgrades_partial(self):
        sig = _full_signal()
        sig["target_price"] = {"value": 1220, "evidence": "目標價 1220"}  # 無 currency
        rows = build_rows(_ctx(["2330"]), parse_signal(_raw(sig), ["2330"]))
        r = rows[0]
        self.assertEqual(r.extraction_status, "partial")
        self.assertEqual(r.target_price, 1220.0)  # 價仍保留
        self.assertIsNone(r.target_currency)
        self.assertIn("缺幣別", r.error_detail)

    def test_eps_missing_field_dropped(self):
        sig = _full_signal()
        sig["eps_estimates"] = [
            {"fiscal_year": 2026, "period": "FY", "value": 66.4},  # 缺 currency/unit
        ]
        rows = build_rows(_ctx(["2330"]), parse_signal(_raw(sig), ["2330"]))
        r = rows[0]
        self.assertEqual(r.eps_estimates, [])  # 缺欄整筆丟棄
        self.assertEqual(r.extraction_status, "partial")
        self.assertIn("eps", r.error_detail)

    def test_requested_but_not_returned_is_partial_empty(self):
        # requested 兩檔，payload 只回一檔 → 另一檔 partial 空列（非 rejected）
        parsed = parse_signal(_raw(_full_signal("2330")), ["2330", "2317"])
        rows = build_rows(_ctx(["2330", "2317"]), parsed)
        by_code = {r.instrument_code: r for r in rows}
        self.assertEqual(by_code["2330"].extraction_status, "valid")
        self.assertEqual(by_code["2317"].extraction_status, "partial")
        self.assertEqual(by_code["2317"].rating_normalized, "unknown")
        self.assertIn("無可擷取內容", by_code["2317"].error_detail)


class ThesisEvidenceTests(unittest.TestCase):
    def test_dimension_without_evidence_dropped(self):
        sig = _full_signal()
        sig["thesis"]["risk"] = {"stance": "rising", "summary": "匯率"}  # 缺 evidence
        rows = build_rows(_ctx(["2330"]), parse_signal(_raw(sig), ["2330"]))
        r = rows[0]
        self.assertNotIn("risk", r.thesis_dimensions)  # 未取得證據 → 該維留空
        self.assertIn("risk", r.error_detail)  # error_detail 記錄「thesis:risk 缺 evidence」
        self.assertEqual(r.extraction_status, "partial")

    def test_invalid_stance_dropped(self):
        sig = _full_signal()
        sig["thesis"]["valuation"] = {"stance": "positive", "evidence": "x"}  # valuation 詞表外
        rows = build_rows(_ctx(["2330"]), parse_signal(_raw(sig), ["2330"]))
        r = rows[0]
        self.assertNotIn("valuation", r.thesis_dimensions)
        self.assertIn("valuation", r.error_detail)

    def test_valid_stance_kept(self):
        sig = _full_signal()
        rows = build_rows(_ctx(["2330"]), parse_signal(_raw(sig), ["2330"]))
        thesis = rows[0].thesis_dimensions
        self.assertEqual(thesis["risk"]["stance"], "rising")
        self.assertEqual(thesis["valuation"]["stance"], "fair")


class ParseRobustnessTests(unittest.TestCase):
    def test_strips_code_fence(self):
        raw = "```json\n" + _raw(_full_signal()) + "\n```"
        parsed = parse_signal(raw, ["2330"])
        self.assertTrue(parsed.ok)
        self.assertIn("2330", parsed.signals)

    def test_extracts_json_from_noise(self):
        raw = "以下是結果：\n" + _raw(_full_signal()) + "\n（以上）"
        parsed = parse_signal(raw, ["2330"])
        self.assertTrue(parsed.ok)
        self.assertIn("2330", parsed.signals)

    def test_ignores_codes_outside_requested(self):
        parsed = parse_signal(_raw(_full_signal("2330"), _full_signal("9999")), ["2330"])
        self.assertIn("2330", parsed.signals)
        self.assertNotIn("9999", parsed.signals)  # 不在 requested → 忽略

    def test_never_raises_on_garbage(self):
        for raw in ("", "   ", "這不是 JSON", "{壞掉的 json,,,}", "null", "[]"):
            parsed = parse_signal(raw, ["2330"])  # 不可 raise
            self.assertIsInstance(parsed.ok, bool)


class RejectedTests(unittest.TestCase):
    def test_unparseable_all_rejected(self):
        parsed = parse_signal("這不是 JSON", ["2330", "2317"])
        self.assertFalse(parsed.ok)
        rows = build_rows(_ctx(["2330", "2317"]), parsed)
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertEqual(r.extraction_status, "rejected")
            self.assertEqual(r.rating_normalized, "unknown")
            self.assertEqual(r.eps_estimates, [])
            self.assertEqual(r.thesis_dimensions, {})
            self.assertIn("raw_text", r.raw_payload)  # 原文保留供追溯
            self.assertIsNotNone(r.error_detail)

    def test_bad_json_rejected(self):
        parsed = parse_signal("{signals: [oops}", ["2330"])
        self.assertFalse(parsed.ok)
        rows = build_rows(_ctx(["2330"]), parsed)
        self.assertEqual(rows[0].extraction_status, "rejected")



class SimplifiedLookupTests(unittest.TestCase):
    """評等／幣別查表前先轉繁（遷移 PR-15），但存進 DB 的原值與逐字證據一律不轉。"""

    def test_simplified_ratings_classified(self):
        self.assertEqual(normalize_rating("买入"), "buy")
        self.assertEqual(normalize_rating("卖出"), "sell")
        self.assertEqual(normalize_rating("减持"), "underweight")
        self.assertEqual(normalize_rating("调升评等至买入"), "buy")  # 子字串那一層也吃轉過的鍵
        self.assertEqual(normalize_rating("区间操作"), "neutral")

    def test_traditional_ratings_unchanged(self):
        self.assertEqual(normalize_rating("區間操作"), "neutral")
        self.assertEqual(normalize_rating("優於大盤"), "overweight")

    def test_simplified_currency(self):
        self.assertEqual(normalize_currency("人民币"), "CNY")
        self.assertEqual(normalize_currency("港币"), "HKD")

    def test_unknown_currency_returns_original_not_converted(self):
        """查不到時回原值大寫：轉過的鍵只用來查表，不外流。"""
        self.assertEqual(normalize_currency("越南盾币"), "越南盾币")

    def test_raw_string_matched_before_conversion(self):
        """回歸：原字串能命中就不能因轉繁而失手。整串過 opencc 會把表裡的「布局」改成「佈局」，
        「逢低布局（维持）」在 PR-15 初版因此從 overweight 退成 unknown。"""
        self.assertEqual(normalize_rating("逢低布局（维持）"), "overweight")
        self.assertEqual(normalize_rating("逢低布局"), "overweight")

    def test_all_table_keys_match_pre_conversion_behavior(self):
        """表裡每個鍵（含大寫變體與子字串關鍵字）原樣查詢，結果都與加轉繁之前的實作逐字一致。"""
        from app.services.signal_extract import _CURRENCY_MAP, RATING_KEYWORDS, RATING_MAP

        def pre_rating(raw):  # 加轉繁前（b1bd81f 之前）的 normalize_rating
            v = raw.strip().lower()
            if not v:
                return "unknown"
            if v in RATING_MAP:
                return RATING_MAP[v]
            for kw, level in RATING_KEYWORDS:
                if kw in v:
                    return level
            return "unknown"

        def pre_currency(raw):  # 加轉繁前的 normalize_currency
            v = raw.strip()
            return _CURRENCY_MAP.get(v.lower(), v.upper()) if v else None

        rating_keys = set(RATING_MAP) | {kw for kw, _ in RATING_KEYWORDS}
        for key in sorted(rating_keys | {k.upper() for k in rating_keys}):
            with self.subTest(rating=key):
                self.assertEqual(normalize_rating(key), pre_rating(key))
        # 表鍵後接簡體字尾（整串因此會被轉繁）：加轉繁前命中的，現在也要命中同一級
        for key in sorted(rating_keys):
            with self.subTest(rating_suffixed=key):
                before = pre_rating(key + "（维持）")
                if before != "unknown":
                    self.assertEqual(normalize_rating(key + "（维持）"), before)
        for key in sorted(set(_CURRENCY_MAP) | {k.upper() for k in _CURRENCY_MAP}):
            with self.subTest(currency=key):
                self.assertEqual(normalize_currency(key), pre_currency(key))

    def test_row_keeps_raw_values_and_evidence(self):
        sig = _full_signal()
        sig["rating"] = {"raw": "买入", "evidence": "维持买入评级"}
        sig["thesis"]["outlook"] = {"stance": "positive", "summary": "需求改善", "evidence": "订单能见度改善"}
        r = build_rows(_ctx(["2330"]), parse_signal(_raw(sig), ["2330"]))[0]
        self.assertEqual(r.rating_normalized, "buy")
        self.assertEqual(r.rating_raw, "买入")  # 存的是原值
        self.assertEqual(r.thesis_dimensions["outlook"]["evidence"], "订单能见度改善")  # 逐字證據不轉
        self.assertEqual(r.raw_payload["rating"]["raw"], "买入")


class RatingCodeAndChangeTests(unittest.TestCase):
    """語料實測：外資與表格縮寫落 unknown、評等變動判成舊評等（2026-11-04 盤點）。"""

    def test_broker_short_codes(self):
        cases = {
            "OW": "overweight", "UW": "underweight", "EW": "neutral", "OP": "overweight", "O-PF": "overweight",
            "B": "buy", "N": "neutral", "H": "neutral", "降低持股": "underweight",
        }
        for raw, level in cases.items():
            self.assertEqual(normalize_rating(raw), level, raw)

    def test_short_codes_only_match_whole_string(self):
        """縮寫不進子字串表：含 b、n 的一般字串不能被當成評等。"""
        for raw in ("Top Pick", "not rated", "首選", "受法規限制", "NC", "1"):
            self.assertEqual(normalize_rating(raw), "unknown", raw)

    def test_rating_change_takes_the_new_rating(self):
        cases = {
            "買進轉中立": "neutral", "中立轉買進": "buy", "N→B": "buy", "B->N": "neutral",
            "由買進調降至中立": "neutral", "調升至買進": "buy",
            "downgrade to neutral from buy": "neutral", "upgrade to EW from UW": "neutral",
        }
        for raw, level in cases.items():
            self.assertEqual(normalize_rating(raw), level, raw)

    def test_separator_without_rating_keeps_keyword_match(self):
        """分隔符右邊不是評等時不能把整串判丟：這些都是維持原評等。"""
        self.assertEqual(normalize_rating("買進(目標價調升至300)"), "buy")
        self.assertEqual(normalize_rating("持有-超越同業"), "neutral")
        self.assertEqual(normalize_rating("買進(調升評等)"), "buy")


class TargetPriceGateTests(unittest.TestCase):
    """目標價誤讀的確定性閘門；證據字串都取自語料。"""

    def _row(self, value, evidence):
        sig = _full_signal()
        sig["target_price"] = {"value": value, "currency": "TWD", "horizon": "12M", "evidence": evidence}
        return build_rows(_ctx(["2330"]), parse_signal(_raw(sig), ["2330"]))[0]

    def test_inline_current_price_dropped(self):
        for value, evidence in [
            (1355, "台達電 (2308 TT，NT$1,355，增加持股)"),
            (4745, "台光電 (2383 TT, NT$4, 745, 增加持股)"),
            (1175, "欣興（3037 TT, NT$1,175, 增加持股）"),
            (81.7, "豐泰(9910 TT, NT$ 81.7, 持有)"),
        ]:
            with self.subTest(evidence=evidence):
                r = self._row(value, evidence)
                self.assertIsNone(r.target_price)
                self.assertIsNone(r.target_currency)
                self.assertIsNone(r.target_price_evidence)
                self.assertEqual(r.extraction_status, "partial")
                self.assertIn(TARGET_NOTE_INLINE_PRICE, r.error_detail)
                self.assertEqual(r.raw_payload["target_price"]["value"], value)  # 原始值留著追溯

    def test_target_next_to_inline_price_kept(self):
        """同一句有現價也有目標價時，等於目標價的那個數字是對的。"""
        r = self._row(1305, "我們維持亞德客-KY (1590 TT, NT$1,010, 增加持股) 評等，目標價分別為 1,305 元與 316 元。")
        self.assertEqual(r.target_price, 1305)

    def test_sinopac_inline_third_field_is_target(self):
        """永豐的 (代碼，評等，目標價) 沒有 $，第三欄就是目標價，不能擋。"""
        self.assertEqual(self._row(850, "金像電(2368 TT，B，850)").target_price, 850)
        self.assertEqual(self._row(795, "日月光投控 (3711 TT，B，755→795；upside：16%)").target_price, 795)

    def test_table_price_column_dropped(self):
        r = self._row(3770, "世芯 -KY 3661 TT 增加持股 6,180 10,225 3,770.0")
        self.assertIsNone(r.target_price)
        self.assertIn(TARGET_NOTE_TABLE_COLUMN, r.error_detail)
        r = self._row(3770, "世芯-KY 3661 TT | 增加持股 | 6,180 10,225 3,770.0")
        self.assertIsNone(r.target_price)

    def test_table_target_columns_kept(self):
        """表格取到目標價欄（第一個或現價後面那個）都不能擋。"""
        self.assertEqual(self._row(6180, "世芯-KY 3661 TT | 增加持股 | 6,180").target_price, 6180)
        self.assertEqual(self._row(6600, "聯發科 2454 TT 增加持股 6,600 266,567 5,285.0").target_price, 6600)
        self.assertEqual(self._row(419, "儒鴻 1476 TT 持有 360.50 419.0 16.2").target_price, 419)
        self.assertEqual(self._row(445, "雙鴻 3324 TT 增加持股 445.0 1,266 445.00 0.0").target_price, 445)

    def test_explicit_target_kept(self):
        r = self._row(2505, "凱基維持台達電「增加持股」評等並下調 12 個月目標價至 2,505 元")
        self.assertEqual(r.target_price, 2505)
        self.assertEqual(r.extraction_status, "valid")

    def test_implausible_target_needs_two_neighbors(self):
        self.assertIsNone(implausible_target_note(72, "TWD", [(720, "TWD")]))
        self.assertEqual(
            implausible_target_note(72, "TWD", [(720, "TWD"), (720, "TWD")]), TARGET_NOTE_IMPLAUSIBLE
        )

    def test_correct_value_next_to_wrong_one_not_flagged(self):
        """720 的鄰居有一個錯的 72：中位數不會把對的值連坐。"""
        self.assertIsNone(implausible_target_note(720, "TWD", [(72, "TWD"), (720, "TWD")]))

    def test_large_but_real_revision_kept(self):
        self.assertIsNone(implausible_target_note(4000, "TWD", [(2165, "TWD"), (2320, "TWD")]))

    def test_other_currency_not_compared(self):
        """同標的的 ADR 目標價是美元，不能跟台幣比。"""
        self.assertIsNone(implausible_target_note(300, "USD", [(1500, "TWD"), (1500, "TWD")]))

    def test_drop_implausible_targets_updates_row(self):
        row = self._row(72, "南亞科 2408 目標價 72")
        drop_implausible_targets([row], {"2330": [(720.0, "TWD"), (720.0, "TWD")]})
        self.assertIsNone(row.target_price)
        self.assertEqual(row.extraction_status, "partial")
        self.assertEqual(row.error_detail, TARGET_NOTE_IMPLAUSIBLE)


class RawPayloadModelTests(unittest.TestCase):
    """raw_payload.model 記產出模型（遷移 PR-15）。"""

    def test_model_recorded_on_every_row(self):
        parsed = parse_signal(_raw(_full_signal("2330")), ["2330", "2317"])
        rows = build_rows(_ctx(["2330", "2317"]), parsed, model="gpt-6-luna")
        self.assertEqual([r.raw_payload["model"] for r in rows], ["gpt-6-luna", "gpt-6-luna"])
        self.assertEqual(rows[0].raw_payload["instrument_code"], "2330")  # 原始物件仍在
        self.assertNotIn("model", parsed.signals["2330"])  # 不改動 parse 結果

    def test_rejected_row_records_model(self):
        parsed = parse_signal("不是 JSON", ["2330"])
        r = build_rows(_ctx(["2330"]), parsed, model="gpt-6-luna")[0]
        self.assertEqual(r.extraction_status, "rejected")
        self.assertEqual(r.raw_payload["model"], "gpt-6-luna")
        self.assertIn("raw_text", r.raw_payload)

    def test_no_model_no_key(self):
        r = build_rows(_ctx(["2330"]), parse_signal(_raw(_full_signal()), ["2330"]))[0]
        self.assertNotIn("model", r.raw_payload)


if __name__ == "__main__":
    unittest.main()
