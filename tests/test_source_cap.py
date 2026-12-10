"""選篇的每來源上限（ASK_MAX_REPORTS_PER_SOURCE）：select_reports、build_context、rerank head、設定解析。

不需要 DB、不載入模型：全部是純函式與假資料列。
"""

import os
import random
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import app.services.answer as ans  # noqa: E402
import app.services.retrieval_pipeline as rp  # noqa: E402
from app.services.rows import ChunkRow  # noqa: E402

_NOW = datetime(2026, 7, 8, tzinfo=timezone.utc)


def _row(cid, rid, source, *, rdate="2026-07-01", content=None):
    # 位置由 _fields 推導：ChunkRow 中段插欄時寫死的索引會無聲指向錯欄。
    vals = [None] * len(ChunkRow._fields)
    for key, value in (
        ("chunk_id", cid), ("report_id", rid), ("file_name", f"{rid}.pdf"), ("source", source),
        ("report_date", rdate), ("content", content or f"{rid} 段 {cid}"), ("distance", 0.0),
    ):
        vals[ChunkRow._fields.index(key)] = value
    return ChunkRow._make(vals)


def _scored(spec, *, tier=2):
    """spec：[(report_id, source), …]，融合分由高到低，每篇一個 chunk。"""
    return [
        (tier, 0.99 - 0.01 * i, _row(f"c{i}", rid, source))
        for i, (rid, source) in enumerate(spec)
    ]


def _select(scored, **overrides):
    kw = dict(
        max_reports=4, max_passages=3, max_chars=10_000, now=_NOW.date(), half_life_days=90.0,
        min_reports=0, relevance_floor=0.62, stale_age_days=365, max_stale=2,
    )
    kw.update(overrides)
    return [s.report_id for s in ans.select_reports(scored, **kw)]


_DOMINATED = [
    ("k1", "kgi"), ("k2", "kgi"), ("k3", "kgi"), ("k4", "kgi"), ("k5", "kgi"),
    ("y1", "yuanta"), ("y2", "yuanta"), ("s1", "sinopac"),
]


class SelectReportsSourceCapTests(unittest.TestCase):
    def test_without_cap_one_source_fills_the_context(self):
        self.assertEqual(_select(_scored(_DOMINATED)), ["k1", "k2", "k3", "k4"])

    def test_cap_hands_slots_to_other_sources(self):
        self.assertEqual(_select(_scored(_DOMINATED), max_per_source=2), ["k1", "k2", "y1", "y2"])
        self.assertEqual(_select(_scored(_DOMINATED), max_per_source=1), ["k1", "y1", "s1", "k2"])

    def test_backfills_same_source_when_others_run_out(self):
        only = [("k1", "kgi"), ("k2", "kgi"), ("k3", "kgi"), ("k4", "kgi"), ("k5", "kgi")]
        self.assertEqual(_select(_scored(only), max_per_source=2), ["k1", "k2", "k3", "k4"])
        mixed = only + [("y1", "yuanta")]
        self.assertEqual(_select(_scored(mixed), max_per_source=2), ["k1", "k2", "y1", "k3"])

    def test_none_source_is_not_capped(self):
        spec = [("n1", None), ("n2", None), ("n3", None), ("k1", "kgi")]
        self.assertEqual(_select(_scored(spec), max_per_source=1), ["n1", "n2", "n3", "k1"])

    def test_zero_and_negative_mean_unlimited(self):
        scored = _scored(_DOMINATED)
        base = _select(scored)
        self.assertEqual(_select(scored, max_per_source=0), base)

    def test_backfill_still_honours_relevance_floor(self):
        # tier 0：k1、k2 過下限，k3 不過；y1 過。上限 1 時 k2 被擱著後補回，k3 補回時仍被下限擋掉。
        scored = [
            (0, 0.90, _row("a", "k1", "kgi")),
            (0, 0.80, _row("b", "k2", "kgi")),
            (0, 0.70, _row("c", "y1", "yuanta")),
            (0, 0.50, _row("d", "k3", "kgi")),
        ]
        self.assertEqual(_select(scored, max_per_source=1), ["k1", "y1", "k2"])

    def test_backfill_still_honours_stale_quota(self):
        # 過舊配額 1：k1（新）、k2 與 k3（過舊）、y1（過舊）。上限 1 → k1、y1 佔掉過舊配額，k2/k3 補不回來。
        old = "2025-03-01"
        scored = [
            (2, 0.90, _row("a", "k1", "kgi")),
            (2, 0.89, _row("b", "k2", "kgi", rdate=old)),
            (2, 0.88, _row("c", "k3", "kgi", rdate=old)),
            (2, 0.87, _row("d", "y1", "yuanta", rdate=old)),
        ]
        got = _select(scored, max_per_source=1, stale_age_days=180, max_stale=1, half_life_days=10_000.0)
        self.assertEqual(got, ["k1", "y1"])

    def test_cap_never_shrinks_the_context_and_matches_uncapped_when_loose(self):
        rng = random.Random(20261210)
        sources = ["kgi", "yuanta", "sinopac", None]
        for _ in range(200):
            n = rng.randint(1, 14)
            spec = [(f"r{i}", rng.choice(sources)) for i in range(n)]
            scored = [
                (rng.choice([0, 1, 2]), round(rng.uniform(0.4, 0.99), 3), _row(f"c{i}", rid, src))
                for i, (rid, src) in enumerate(spec)
            ]
            max_reports = rng.randint(1, 8)
            base = _select(scored, max_reports=max_reports, min_reports=2)
            for cap in (1, 2, 3):
                got = _select(scored, max_reports=max_reports, min_reports=2, max_per_source=cap)
                self.assertEqual(len(got), len(base), (spec, cap))
                self.assertEqual(len(set(got)), len(got))
            # 上限不小於任何來源的篇數＝沒有東西被擱著，結果逐項相同
            self.assertEqual(
                _select(scored, max_reports=max_reports, min_reports=2, max_per_source=n), base,
            )

    def test_cap_respected_while_other_sources_have_candidates(self):
        got = _select(_scored(_DOMINATED), max_reports=5, max_per_source=2)
        self.assertEqual(got, ["k1", "k2", "y1", "y2", "s1"])


class BuildContextSourceCapTests(unittest.TestCase):
    def test_default_reads_module_constant_at_call_time(self):
        scored = _scored(_DOMINATED)
        self.assertEqual(ans.ASK_MAX_REPORTS_PER_SOURCE, 0)  # 預設不限
        base, base_ctx = ans.build_context(scored, max_reports=4, now=_NOW)
        self.assertEqual([s.report_id for s in base], ["k1", "k2", "k3", "k4"])
        with mock.patch.object(ans, "ASK_MAX_REPORTS_PER_SOURCE", 2):
            capped, _ctx = ans.build_context(scored, max_reports=4, now=_NOW)
            explicit, explicit_ctx = ans.build_context(scored, max_reports=4, now=_NOW, max_per_source=0)
        self.assertEqual([s.report_id for s in capped], ["k1", "k2", "y1", "y2"])
        self.assertEqual((explicit, explicit_ctx), (base, base_ctx))

    def test_selection_order_puts_within_cap_reports_first(self):
        order = ans.selection_order(_scored(_DOMINATED), max_reports=8, now=_NOW, max_per_source=2)
        self.assertEqual(order, ["k1", "k2", "y1", "y2", "s1", "k3", "k4", "k5"])

    def test_resolve_max_per_source(self):
        self.assertEqual(ans.resolve_max_per_source(3), 3)
        self.assertEqual(ans.resolve_max_per_source(-1), 0)
        with mock.patch.object(ans, "ASK_MAX_REPORTS_PER_SOURCE", 2):
            self.assertEqual(ans.resolve_max_per_source(), 2)
            self.assertEqual(ans.resolve_max_per_source(0), 0)


class RerankHeadSourceCapTests(unittest.TestCase):
    def _scored(self):
        # k1 有兩個 chunk；融合序 k1 k1 k2 k3 k4 y1 s1
        return [
            (2, 0.99, _row("k1a", "k1", "kgi")),
            (2, 0.98, _row("k1b", "k1", "kgi")),
            (2, 0.97, _row("k2a", "k2", "kgi")),
            (2, 0.96, _row("k3a", "k3", "kgi")),
            (2, 0.95, _row("k4a", "k4", "kgi")),
            (2, 0.94, _row("y1a", "y1", "yuanta")),
            (2, 0.93, _row("s1a", "s1", "sinopac")),
        ]

    def _head(self, **kw):
        arranged, head_n = rp.rerank_head_first(
            self._scored(), max_passages=4, now=_NOW, relative_window_days=0, **kw,
        )
        return [r.chunk_id for (_t, _f, r) in arranged[:head_n]], [r.chunk_id for (_t, _f, r) in arranged]

    def test_uncapped_head_is_the_fused_head(self):
        scored = self._scored()
        arranged, head_n = rp.rerank_head_first(
            scored, top_m=4, max_passages=4, now=_NOW, relative_window_days=0,
        )
        self.assertIs(arranged, scored)
        self.assertEqual(head_n, 4)

    def test_capped_head_takes_within_cap_reports_first(self):
        head, arranged = self._head(top_m=4, max_per_source=2)
        self.assertEqual(head, ["k1a", "k1b", "k2a", "y1a"])
        # 其餘 chunk 相對序不變
        self.assertEqual(arranged[4:], ["k3a", "k4a", "s1a"])

    def test_capped_head_fills_up_in_fused_order(self):
        head, _arranged = self._head(top_m=6, max_per_source=2)
        self.assertEqual(head, ["k1a", "k1b", "k2a", "k3a", "y1a", "s1a"])

    def test_head_reads_module_constant_like_build_context(self):
        with mock.patch.object(ans, "ASK_MAX_REPORTS_PER_SOURCE", 1):
            head, arranged = self._head(top_m=3)
            sources, _ctx = ans.build_context(
                [(t, f, r) for (t, f, r) in self._scored()], max_reports=3, now=_NOW, relative_window_days=0,
            )
        self.assertEqual(head, ["k1a", "k1b", "y1a"])
        self.assertEqual([s.report_id for s in sources], ["k1", "y1", "s1"])

    def test_head_and_selection_agree_under_cap(self):
        # head 涵蓋的研報＝同一個上限下選篇會先選的那幾篇（top_m 夠大時）
        arranged, head_n = rp.rerank_head_first(
            self._scored(), top_m=5, max_passages=4, now=_NOW, relative_window_days=0, max_per_source=2,
        )
        head_reports = {r.report_id for (_t, _f, r) in arranged[:head_n]}
        sources, _ctx = ans.build_context(
            arranged, max_reports=4, now=_NOW, relative_window_days=0, max_per_source=2,
        )
        self.assertEqual(head_reports, {s.report_id for s in sources})


class ConfigTests(unittest.TestCase):
    def test_env_parsing(self):
        from app.config import _load

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ASK_MAX_REPORTS_PER_SOURCE", None)
            self.assertEqual(_load().ask_max_reports_per_source, 0)
        for raw, want in (("2", 2), ("0", 0), ("-1", 0), ("x", 0), ("", 0)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"ASK_MAX_REPORTS_PER_SOURCE": raw}):
                self.assertEqual(_load().ask_max_reports_per_source, want)


class DiversityScriptTests(unittest.TestCase):
    """scripts/eval_source_diversity.py 的純函式（不連 DB、不載入模型）。"""

    @classmethod
    def setUpClass(cls):
        from scripts import eval_source_diversity as esd

        cls.esd = esd

    def test_distribution_counts_each_report_once(self):
        source_of = {"a": "kgi", "b": "kgi", "c": "yuanta", "d": None}
        got = self.esd.distribution(["a", "a", "b", "c", "d"], source_of)
        self.assertEqual(got["reports"], 4)
        self.assertEqual(got["sources"], 3)
        self.assertEqual(got["top_share"], 0.5)
        self.assertEqual(list(got["by_source"].items()), [("kgi", 2), ("(未標來源)", 1), ("yuanta", 1)])
        empty = {"reports": 0, "sources": 0, "top_share": None, "by_source": {}}
        self.assertEqual(self.esd.distribution([], {}), empty)

    def test_summarize_averages_per_cap(self):
        def _case(sources_0, sources_2):
            def _d(n):
                return {"reports": 4, "sources": n, "top_share": 0.5, "by_source": {}}
            return {"caps": {
                "0": {"selected": _d(sources_0), "head": _d(1)},
                "2": {"selected": _d(sources_2), "head": _d(2)},
            }}

        got = self.esd.summarize([_case(1, 3), _case(2, 4)], [0, 2])
        self.assertEqual(got["0"]["sources_mean"], 1.5)
        self.assertEqual(got["2"]["sources_mean"], 3.5)
        self.assertEqual(got["2"]["min_sources"], 3)
        self.assertEqual(got["2"]["head_sources_mean"], 2.0)

    def test_parse_caps(self):
        import argparse

        self.assertEqual(self.esd.parse_caps("0,2,2,3"), [0, 2, 3])
        for bad in ("", "-1", "0,-2"):
            with self.subTest(bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                self.esd.parse_caps(bad)


if __name__ == "__main__":
    unittest.main()
