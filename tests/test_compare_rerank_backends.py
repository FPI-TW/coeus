"""scripts/compare_rerank_backends.py（CPU 與遠端 rerank 的比對）與 bench_load.py 為這組量測加的兩處。

不連網、不需要 DB、不載入模型：遠端一律是 `httpx.MockTransport`，本機後端是假物件。
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.services import rerank  # noqa: E402
from scripts import bench_load  # noqa: E402
from scripts import compare_rerank_backends as crb  # noqa: E402

MODEL = "BAAI/bge-reranker-v2-m3"
BASE = "https://tei.invalid"
SECRET = "-".join(["fixed", "test", "secret", "rerank"])  # 執行期組出，不是真的金鑰


def _logit(text: str) -> float:
    """假的 cross-encoder：分數只看片段長度，決定性且各不相同。"""
    return (len(text) % 11) - 5 + len(text) / 1000.0


class FakeTEI:
    """最小的 TEI：`/info` 與 `/rerank`（回依分數排過序的 `[{index, score}]`）。"""

    def __init__(self, *, model: str = MODEL, require_key: bool = True, fail: bool = False, bias: float = 0.0):
        self.model, self.require_key, self.fail, self.bias = model, require_key, fail, bias
        self.rerank_batches: list[int] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            raise httpx.ConnectError("refused", request=request)
        if request.url.path == "/info":
            return httpx.Response(200, json={"model_id": self.model})
        if request.url.path == "/rerank":
            if self.require_key and request.headers.get("Authorization") != f"Bearer {SECRET}":
                return httpx.Response(401, json={"error": "unauthorized"})
            texts = json.loads(request.content)["texts"]
            self.rerank_batches.append(len(texts))
            items = [{"index": i, "score": _logit(t) + self.bias * i} for i, t in enumerate(texts)]
            return httpx.Response(200, json=sorted(items, key=lambda item: -item["score"]))
        return httpx.Response(404)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


class FakeLocal:
    """本機後端的替身：介面同 `_CrossEncoder.compute_score`。"""

    def __init__(self):
        self.batches: list[int] = []

    def compute_score(self, pairs, normalize=False):
        pairs = list(pairs)
        self.batches.append(len(pairs))
        raw = [_logit(passage) for _query, passage in pairs]
        return [1.0 / (1.0 + math.exp(-s)) for s in raw] if normalize else raw


class RankStatisticsTests(unittest.TestCase):
    def test_identical_and_reversed_orders(self):
        a = [0.9, 0.5, 0.7, 0.1]
        self.assertEqual(crb.kendall_tau(a, a), 1.0)
        self.assertAlmostEqual(crb.spearman(a, a), 1.0)
        reversed_scores = [-x for x in a]
        self.assertEqual(crb.kendall_tau(a, reversed_scores), -1.0)
        self.assertAlmostEqual(crb.spearman(a, reversed_scores), -1.0)

    def test_one_adjacent_swap(self):
        a = [4.0, 3.0, 2.0, 1.0]
        b = [4.0, 2.0, 3.0, 1.0]  # 第 2、3 名對調：6 對裡 1 對不一致
        self.assertAlmostEqual(crb.kendall_tau(a, b), (5 - 1) / 6)
        self.assertAlmostEqual(crb.spearman(a, b), 1 - 6 * 2 / (4 * 15))

    def test_ties_use_tau_b_and_average_ranks(self):
        a = [1.0, 2.0, 3.0]
        b = [1.0, 1.0, 2.0]  # 一對同分：concordant 2、b 邊 tie 1
        self.assertAlmostEqual(crb.kendall_tau(a, b), 2 / math.sqrt(3 * 2))
        self.assertAlmostEqual(crb.spearman(a, b), 0.8660254, places=6)

    def test_undefined_cases_return_none(self):
        self.assertIsNone(crb.kendall_tau([], []))
        self.assertIsNone(crb.kendall_tau([0.5], [0.5]))
        self.assertIsNone(crb.kendall_tau([1.0, 2.0], [3.0, 3.0]))
        self.assertIsNone(crb.spearman([0.5], [0.5]))
        self.assertIsNone(crb.spearman([1.0, 2.0], [3.0, 3.0]))

    def test_length_mismatch_is_an_error(self):
        for fn in (crb.kendall_tau, crb.spearman, crb.compare_scores):
            with self.assertRaises(ValueError):
                fn([1.0, 2.0], [1.0])

    def test_rank_order_is_stable_on_ties(self):
        self.assertEqual(crb.rank_order([0.5, 0.9, 0.5, 0.1]), [1, 0, 2, 3])
        self.assertEqual(crb.ranks([0.5, 0.9, 0.5, 0.1]), [2, 1, 3, 4])

    def test_top_k_overlap_ignores_order_within_top_k(self):
        a = [9, 8, 7, 6, 5, 4, 3]
        b = [5, 6, 7, 8, 9, 4, 3]  # 前 5 名同一批、順序相反
        self.assertEqual(crb.top_k_overlap(a, b, 5), 5)
        self.assertEqual(crb.top_k_overlap(a, [-x for x in a], 3), 0)
        self.assertEqual(crb.top_k_overlap([1.0, 2.0], [2.0, 1.0], 5), 2)  # 候選比 k 少

    def test_compare_scores(self):
        local = [0.90, 0.80, 0.70, 0.60, 0.50, 0.40]
        remote = [0.91, 0.79, 0.70, 0.60, 0.40, 0.50]  # 最後兩名對調
        out = crb.compare_scores(local, remote)
        self.assertEqual(out["n"], 6)
        self.assertFalse(out["order_identical"])
        self.assertEqual(out["top_k_overlap"], 4)
        self.assertAlmostEqual(out["kendall_tau"], (14 - 1) / 15, places=6)
        self.assertAlmostEqual(out["max_abs_score_delta"], 0.1)
        same = crb.compare_scores(local, [x + 1e-6 for x in local])
        self.assertTrue(same["order_identical"])
        self.assertEqual((same["kendall_tau"], same["top_k_overlap"]), (1.0, 5))

    def test_compare_scores_on_empty_input(self):
        out = crb.compare_scores([], [])
        self.assertEqual((out["n"], out["kendall_tau"], out["spearman"]), (0, None, None))
        self.assertEqual((out["top_k_overlap"], out["max_abs_score_delta"]), (0, 0.0))
        self.assertTrue(out["order_identical"])


class SummaryTests(unittest.TestCase):
    def test_percentile_and_timing_summary(self):
        self.assertEqual(crb.percentile([], 0.5), 0.0)
        self.assertEqual(crb.percentile([3.0], 0.95), 3.0)
        self.assertAlmostEqual(crb.percentile([1.0, 2.0, 3.0, 4.0], 0.5), 2.5)
        summary = crb.timing_summary([0.4, 0.1, 0.3, 0.2])
        self.assertEqual((summary["n"], summary["p50_s"], summary["min_s"], summary["max_s"]), (4, 0.25, 0.1, 0.4))
        self.assertAlmostEqual(summary["p95_s"], 0.385)

    def _row(self, size, **kw):
        base = {"requested": size, "n": size, "kendall_tau": 1.0, "spearman": 1.0, "top_k_overlap": 5,
                "order_identical": True, "max_abs_score_delta": 1e-4, "local_s": 4.0, "remote_s": 0.2}
        return {**base, **kw}

    def test_summarize_groups_by_size_and_skips_errors(self):
        rows = [
            self._row(16),
            self._row(16, kendall_tau=0.9, spearman=0.95, top_k_overlap=4, order_identical=False,
                      max_abs_score_delta=2e-3, local_s=6.0, remote_s=0.4),
            {"requested": 16, "n": 16, "error": "ReadTimeout"},
            self._row(50, n=41, kendall_tau=None, spearman=None),
        ]
        out = crb.summarize(rows)
        self.assertEqual(list(out), ["16", "50"])
        s16 = out["16"]
        self.assertEqual((s16["questions"], s16["errors"], s16["order_identical"]), (3, 1, 1))
        self.assertEqual((s16["kendall_tau_min"], s16["kendall_tau_mean"]), (0.9, 0.95))
        self.assertEqual((s16["spearman_min"], s16["top_k_overlap_min"]), (0.95, 4))
        self.assertEqual((s16["max_abs_score_delta"], s16["local_median_s"], s16["remote_median_s"]), (2e-3, 5.0, 0.3))
        self.assertEqual((out["50"]["candidates_min"], out["50"]["kendall_tau_min"]), (41, None))

    def test_summarize_when_every_question_failed(self):
        out = crb.summarize([{"requested": 16, "n": 16, "error": "ConnectError"}])["16"]
        self.assertEqual((out["errors"], out["kendall_tau_min"], out["local_median_s"]), (1, None, None))
        text = crb.format_summary({"summary": {"16": out}, "comparisons": [{"requested": 16, "error": "x"}]})
        self.assertIn("| 16 | 0/1 |", text)

    def test_format_summary_lists_short_candidate_sets(self):
        rows = [self._row(16, id="q001"), self._row(50, n=41, id="q001")]
        text = crb.format_summary({"summary": crb.summarize(rows), "comparisons": rows})
        self.assertIn("| 16 | 1/1 | 1/1 |", text)
        self.assertIn("q001×50（實得 41）", text)


class CompareCandidatesTests(unittest.TestCase):
    def test_same_scores_give_identical_order_and_no_passage_text(self):
        passages = ["甲" * n for n in (40, 7, 123, 64, 301, 18, 250, 99, 512, 33, 5, 77)]
        chunk_ids = [f"chunk-{i}" for i in range(len(passages))]
        tei, local = FakeTEI(), FakeLocal()
        with crb.make_client(SECRET, transport=tei.transport) as client:
            remote = rerank._RemoteCrossEncoder(BASE, client=client)
            out = crb.compare_candidates(
                local, remote, "問題", chunk_ids, passages, local_batch=5, remote_batch=8,
            )
        self.assertEqual((local.batches, tei.rerank_batches), ([5, 5, 2], [8, 4]))  # 各自照線上的批次大小
        self.assertTrue(out["order_identical"])
        self.assertEqual((out["n"], out["kendall_tau"], out["top_k_overlap"]), (12, 1.0, 5))
        self.assertLess(out["max_abs_score_delta"], 1e-9)
        self.assertEqual([c["chunk_id"] for c in out["candidates"]], chunk_ids)
        self.assertEqual(out["candidates"][2]["chars"], 123)
        self.assertEqual(sorted(c["local_rank"] for c in out["candidates"]), list(range(1, 13)))
        self.assertEqual(set(out["candidates"][0]), {
            "chunk_id", "chars", "local_score", "remote_score", "local_rank", "remote_rank",
        })
        self.assertNotIn("甲", json.dumps(out, ensure_ascii=False))  # 片段原文不落地

    def test_remote_disagreement_is_measured(self):
        passages = ["乙" * n for n in (10, 21, 32, 43, 54, 65)]
        tei = FakeTEI(bias=-3.0)  # 遠端把後面的候選往下壓，名次會動
        with crb.make_client(SECRET, transport=tei.transport) as client:
            out = crb.compare_candidates(
                FakeLocal(), rerank._RemoteCrossEncoder(BASE, client=client), "問題",
                [str(i) for i in range(6)], passages, local_batch=16, remote_batch=32,
            )
        self.assertFalse(out["order_identical"])
        self.assertLess(out["kendall_tau"], 1.0)
        self.assertGreater(out["max_abs_score_delta"], 0.01)


class SmokeTests(unittest.TestCase):
    def _run(self, tei, **kw):
        return crb.run_smoke(BASE + "/", SECRET, expected_model=MODEL, repeat=3, transport=tei.transport, **kw)

    def test_passes_against_a_healthy_remote(self):
        tei = FakeTEI()
        result = self._run(tei)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["error"])
        self.assertEqual(result["host"], "tei.invalid")
        self.assertEqual(result["checks"]["model"], {"served": MODEL, "ok": True})
        self.assertEqual(result["checks"]["unauthenticated_rejected"], {"status": 401, "ok": True})
        batch = rerank._RemoteCrossEncoder.batch_size
        for size in (16, 50):
            timing = result["timings"][str(size)]
            self.assertEqual((timing["n"], len(timing["seconds"])), (3, 3))
            self.assertEqual(timing["requests_per_call"], math.ceil(size / batch))
            self.assertLessEqual(timing["p50_s"], timing["p95_s"])
        self.assertEqual(result["timings"]["network_roundtrip"]["n"], 3)
        # 暖機 1 次（16 筆）＋ 16 筆 × 3 ＋ 50 筆 × 3 ＋ 1 筆 × 3；未帶金鑰的那一筆被 401 擋下、不計
        self.assertEqual(sum(tei.rerank_batches), 16 + 16 * 3 + 50 * 3 + 3)
        self.assertLessEqual(max(tei.rerank_batches), batch)

    def test_key_never_reaches_result_or_output(self):
        result = self._run(FakeTEI())
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            crb.print_smoke(result)
        self.assertNotIn(SECRET, json.dumps(result, ensure_ascii=False))
        self.assertNotIn(SECRET, buffer.getvalue())
        self.assertIn("通過", buffer.getvalue())

    def test_wrong_model_fails(self):
        result = self._run(FakeTEI(model="BAAI/bge-reranker-base"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["checks"]["model"], {"served": "BAAI/bge-reranker-base", "ok": False})

    def test_open_endpoint_fails(self):
        result = self._run(FakeTEI(require_key=False))
        self.assertFalse(result["ok"])
        self.assertEqual(result["checks"]["unauthenticated_rejected"], {"status": 200, "ok": False})
        self.assertTrue(result["checks"]["model"]["ok"])

    def test_unreachable_remote_is_reported_not_raised(self):
        result = self._run(FakeTEI(fail=True))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "ConnectError")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            crb.print_smoke(result)
        self.assertIn("未通過", buffer.getvalue())

    def test_rejected_key_is_reported_as_http_status(self):
        result = crb.run_smoke(BASE, "", expected_model=MODEL, repeat=1, transport=FakeTEI().transport)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "http_401")
        self.assertTrue(result["checks"]["unauthenticated_rejected"]["ok"])

    def test_synthetic_passages_are_deterministic(self):
        passages = crb.synthetic_passages(50)
        self.assertEqual(passages, crb.synthetic_passages(50))
        self.assertEqual(len(passages), 50)
        self.assertTrue(all(1 <= len(p) <= 600 for p in passages))


class MainTests(unittest.TestCase):
    def _settings(self, url=BASE):
        return types.SimpleNamespace(rerank_remote_url=url, rerank_remote_api_key=SECRET, rerank_model=MODEL)

    def _main(self, argv, settings):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(crb, "load_env_file") as loader, \
             mock.patch("app.config.get_settings", return_value=settings), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = crb.main(argv)
        return rc, out.getvalue() + err.getvalue(), loader

    def test_missing_url_is_a_precondition_failure(self):
        rc, text, loader = self._main(["--smoke"], self._settings(url=""))
        self.assertEqual(rc, 2)
        self.assertIn("RERANK_REMOTE_URL", text)
        loader.assert_called_once_with(crb.REPO_ROOT / ".env")

    def test_invalid_numbers_stop_before_reading_env(self):
        rc, _text, loader = self._main(["--smoke", "--repeat", "0"], self._settings())
        self.assertEqual(rc, 2)
        loader.assert_not_called()

    def test_smoke_writes_result_without_key(self):
        tei, make_client = FakeTEI(), crb.make_client

        def fake_client(api_key="", *, timeout=60.0, transport=None):
            return make_client(api_key, timeout=timeout, transport=tei.transport)

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(crb, "make_client", fake_client):
            rc, text, _loader = self._main(
                ["--smoke", "--repeat", "2", "--sizes", "16", "--out-dir", folder], self._settings(),
            )
            outputs = list(Path(folder).glob("rerank-smoke-*.json"))
            self.assertEqual(len(outputs), 1)
            written = outputs[0].read_text(encoding="utf-8")
        self.assertEqual(rc, 0, text)
        self.assertNotIn(SECRET, written)
        self.assertNotIn(SECRET, text)
        payload = json.loads(written)
        self.assertEqual((payload["kind"], payload["ok"], list(payload["timings"])),
                         ("rerank_smoke", True, ["16", "network_roundtrip"]))

    def test_url_flag_overrides_env(self):
        seen = {}

        def fake_smoke(url, api_key, **kw):
            seen.update(url=url, **kw)
            return {"ok": False, "checks": {}, "timings": {}, "error": "ConnectError", "host": "x",
                    "expected_model": MODEL}

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(crb, "run_smoke", fake_smoke):
            rc, _text, _loader = self._main(
                ["--smoke", "--url", "https://other.invalid/", "--out-dir", folder], self._settings(),
            )
        self.assertEqual(rc, 1)
        self.assertEqual((seen["url"], seen["expected_model"], seen["repeat"]), ("https://other.invalid", MODEL, 10))

    def test_load_questions(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "q.json"
            path.write_text(json.dumps({"questions": [
                {"id": "q001", "question": "甲"}, {"question": "乙"}, {"id": "q003"}, {"id": "q004", "question": "丁"},
            ]}), encoding="utf-8")
            self.assertEqual(crb.load_questions(path, 2), [
                {"id": "q001", "question": "甲"}, {"id": "q002", "question": "乙"},
            ])
            self.assertEqual(len(crb.load_questions(path, None)), 3)
            with self.assertRaises(RuntimeError):
                crb.load_questions(Path(folder) / "missing.json", 8)
            path.write_text('{"questions": []}', encoding="utf-8")
            with self.assertRaises(RuntimeError):
                crb.load_questions(path, 8)

    def test_sizes_argument(self):
        parser = crb.build_parser()
        self.assertEqual(parser.parse_args([]).sizes, [16, 50])
        self.assertEqual(parser.parse_args(["--sizes", "16, 32"]).sizes, [16, 32])
        for bad in ("abc", "0", ""):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(["--sizes", bad])


class BenchLoadTests(unittest.TestCase):
    """bench_load.py：離線微基準遇到遠端後端要講清楚，HTTP 模式的 --label 原樣進結果。"""

    def test_offline_rerank_rejects_remote_backend(self):
        remote = rerank._RemoteCrossEncoder(BASE, client=object())
        fake_torch = types.SimpleNamespace(set_num_threads=lambda n: None)
        with mock.patch.dict(sys.modules, {"torch": fake_torch}), mock.patch.dict(os.environ), \
             mock.patch.object(sys, "path", list(sys.path)), \
             mock.patch.object(rerank, "_get_model", return_value=remote):
            with self.assertRaises(RuntimeError) as caught:
                bench_load.run_offline_rerank(repeat=1, threads=1, pairs=4)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = bench_load.main(["--offline-rerank", "--limit", "4"])
        self.assertIn("RERANK_REMOTE_URL", str(caught.exception))
        self.assertEqual(rc, 2)
        self.assertIn("RERANK_REMOTE_URL", err.getvalue())

    def _bench(self, argv):
        args = bench_load.build_parser().parse_args(argv)
        record = {"error": None, "total_s": 2.0, "t_token_s": 0.5, "queued": False, "events": {}}
        with mock.patch.object(bench_load, "load_questions", return_value=["甲", "乙"]), \
             mock.patch.object(bench_load, "resolve_credentials", return_value=("bench", "x")), \
             mock.patch.object(bench_load, "login", return_value="cookie"), \
             mock.patch.object(bench_load, "stream_sse", side_effect=lambda *a, **k: dict(record)), \
             contextlib.redirect_stdout(io.StringIO()):
            return bench_load.run_bench(args)

    def test_label_is_written_verbatim(self):
        result = self._bench(["--label", "gpu-c50-p3", "--concurrency", "3"])
        self.assertEqual((result["label"], result["concurrency"]), ("gpu-c50-p3", 3))
        self.assertEqual((result["summary"]["ok"], result["summary"]["first_token_p95_s"]), (2, 0.5))

    def test_label_defaults_to_none(self):
        self.assertIsNone(self._bench([])["label"])


if __name__ == "__main__":
    unittest.main()
