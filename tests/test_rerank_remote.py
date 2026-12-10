"""遠端 TEI rerank 後端（`_RemoteCrossEncoder`）的單測：`httpx.MockTransport` 注入，不連網、不載模型。"""

import json
import math
import sys
import unittest
from pathlib import Path
from time import monotonic
from unittest import mock

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import app.config as config  # noqa: E402
import app.services.rerank as rr  # noqa: E402
from app.services.rows import ChunkRow  # noqa: E402

BASE = "https://tei.example.test"
MODEL = "BAAI/bge-reranker-v2-m3"
# 執行期組出來的假祕密（不是真的憑證）
FAKE_KEY = "-".join(["fixed", "test", "secret", "rerank"])


def _row(rid, content):
    vals = [None] * len(ChunkRow._fields)
    vals[ChunkRow._fields.index("report_id")] = rid
    vals[ChunkRow._fields.index("content")] = content
    vals[ChunkRow._fields.index("distance")] = 0.0
    return ChunkRow._make(vals)


def _scored(n):
    return [(0, 0.9 - i * 0.001, _row(f"R{i}", f"passage-{i}")) for i in range(n)]


def _logit(text: str) -> float:
    """passage-<i> 的假 logit：i 越大分數越高，方便驗證排回與排序。"""
    return float(text.rsplit("-", 1)[1]) / 10.0 - 1.0


class _FakeTEI:
    """記錄請求並模擬 TEI：`/rerank` 回依分數降序的 `[{index, score}]`，`/info` 回 model_id。"""

    def __init__(self, *, model_id=MODEL, rerank=None, info=None):
        self.requests: list[httpx.Request] = []
        self.model_id = model_id
        self._rerank = rerank
        self._info = info

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/info":
            if self._info is not None:
                return self._info(request)
            return httpx.Response(200, json={"model_id": self.model_id})
        if request.url.path == "/rerank":
            if self._rerank is not None:
                return self._rerank(request)
            body = json.loads(request.content)
            items = [{"index": i, "score": _logit(t)} for i, t in enumerate(body["texts"])]
            items.sort(key=lambda it: it["score"], reverse=True)
            return httpx.Response(200, json=items)
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def encoder(self, api_key: str = "") -> rr._RemoteCrossEncoder:
        return rr._RemoteCrossEncoder(BASE, api_key, client=self.client())

    def rerank_requests(self):
        return [r for r in self.requests if r.url.path == "/rerank"]


class _ModuleStateCase(unittest.TestCase):
    """還原模組層的模型單例、熔斷旗標與遠端健康狀態，測試之間互不污染。"""

    _STATE = {
        "_model": None, "_load_failed": False,
        "_fallback_model": None, "_fallback_load_failed": False,
        "_remote_failures": 0, "_remote_down": False,
        "_remote_retry_at": 0.0, "_remote_probing": False,
    }

    def setUp(self):
        saved = {name: getattr(rr, name) for name in self._STATE}

        def _restore():
            for name, value in saved.items():
                setattr(rr, name, value)

        self.addCleanup(_restore)
        for name, value in self._STATE.items():
            setattr(rr, name, value)

    def install(self, tei: _FakeTEI, api_key: str = "") -> rr._RemoteCrossEncoder:
        enc = tei.encoder(api_key)
        rr._model = enc
        return enc


class SigmoidTests(unittest.TestCase):
    def test_matches_logistic_and_survives_extreme_logits(self):
        self.assertAlmostEqual(rr._sigmoid(0.0), 0.5)
        self.assertAlmostEqual(rr._sigmoid(2.0), 1 / (1 + math.exp(-2.0)))
        self.assertAlmostEqual(rr._sigmoid(-2.0), 1 / (1 + math.exp(2.0)))
        # 天真寫法 1/(1+exp(-x)) 在 x=-1000 會 OverflowError
        self.assertEqual(rr._sigmoid(-1000.0), 0.0)
        self.assertEqual(rr._sigmoid(1000.0), 1.0)
        self.assertTrue(math.isnan(rr._sigmoid(float("nan"))))


class ComputeScoreTests(unittest.TestCase):
    def test_scores_restored_to_input_order(self):
        tei = _FakeTEI()
        texts = ["passage-3", "passage-30", "passage-12"]
        out = tei.encoder().compute_score([("q", t) for t in texts])
        # TEI 依分數降序回傳（30、12、3），結果要排回輸入順序
        self.assertEqual(out, [_logit(t) for t in texts])

    def test_request_body_asks_for_raw_scores_and_truncation(self):
        tei = _FakeTEI()
        tei.encoder().compute_score([("問題", "passage-1"), ("問題", "passage-2")])
        (req,) = tei.requests
        self.assertEqual(str(req.url), f"{BASE}/rerank")
        self.assertEqual(
            json.loads(req.content),
            {"query": "問題", "texts": ["passage-1", "passage-2"], "raw_scores": True, "truncate": True},
        )

    def test_normalize_applies_sigmoid_locally(self):
        tei = _FakeTEI()
        pairs = [("q", "passage-0"), ("q", "passage-25")]
        raw = tei.encoder().compute_score(pairs, normalize=False)
        norm = tei.encoder().compute_score(pairs, normalize=True)
        self.assertEqual(raw, [-1.0, 1.5])
        self.assertEqual(norm, [rr._sigmoid(-1.0), rr._sigmoid(1.5)])
        self.assertTrue(all(0.0 < s < 1.0 for s in norm))

    def test_extreme_logit_does_not_overflow(self):
        tei = _FakeTEI(
            rerank=lambda r: httpx.Response(
                200, json=[{"index": 0, "score": 900.0}, {"index": 1, "score": -900.0}]
            )
        )
        out = tei.encoder().compute_score([("q", "a"), ("q", "b")], normalize=True)
        self.assertEqual(out, [1.0, 0.0])

    def test_bearer_header_sent_when_key_set(self):
        tei = _FakeTEI()
        enc = tei.encoder(FAKE_KEY)
        enc.compute_score([("q", "passage-1")])
        enc.served_model()
        self.assertEqual(
            [r.headers.get("authorization") for r in tei.requests],
            [f"Bearer {FAKE_KEY}"] * 2,
        )
        self.assertNotIn(FAKE_KEY, repr(enc))

    def test_no_authorization_header_without_key(self):
        tei = _FakeTEI()
        enc = tei.encoder()
        enc.compute_score([("q", "passage-1")])
        enc.served_model()
        self.assertEqual(len(tei.requests), 2)
        for req in tei.requests:
            self.assertNotIn("authorization", req.headers)

    def test_trailing_slash_in_base_url_is_normalised(self):
        tei = _FakeTEI()
        rr._RemoteCrossEncoder(BASE + "/", client=tei.client()).compute_score([("q", "passage-1")])
        self.assertEqual(str(tei.requests[0].url), f"{BASE}/rerank")

    def test_empty_pairs_sends_nothing(self):
        tei = _FakeTEI()
        self.assertEqual(tei.encoder().compute_score([]), [])
        self.assertEqual(tei.requests, [])

    def test_mixed_queries_rejected(self):
        tei = _FakeTEI()
        with self.assertRaises(ValueError):
            tei.encoder().compute_score([("q1", "a"), ("q2", "b")])
        self.assertEqual(tei.requests, [])

    def test_timeout_argument_becomes_request_timeout(self):
        tei = _FakeTEI()
        tei.encoder().compute_score([("q", "passage-1")], timeout=3.5)
        t = tei.requests[0].extensions["timeout"]
        self.assertEqual(t["read"], 3.5)
        self.assertEqual(t["connect"], 3.5)  # 連線階段不超過總逾時

    def test_default_timeout_caps_connect(self):
        tei = _FakeTEI()
        tei.encoder().compute_score([("q", "passage-1")])
        t = tei.requests[0].extensions["timeout"]
        self.assertEqual(t["read"], rr._REMOTE_DEFAULT_TIMEOUT)
        self.assertEqual(t["connect"], rr._REMOTE_CONNECT_TIMEOUT)

    def test_malformed_responses_raise(self):
        bad_bodies = {
            "少一筆": [{"index": 0, "score": 0.1}],
            "多一筆": [{"index": 0, "score": 0.1}, {"index": 1, "score": 0.2}, {"index": 1, "score": 0.3}],
            "index 重複": [{"index": 0, "score": 0.1}, {"index": 0, "score": 0.2}],
            "index 越界": [{"index": 0, "score": 0.1}, {"index": 2, "score": 0.2}],
            "負的 index": [{"index": 0, "score": 0.1}, {"index": -1, "score": 0.2}],
            "不是陣列": {"error": "boom"},
            "缺欄位": [{"index": 0}, {"index": 1}],
        }
        for label, body in bad_bodies.items():
            with self.subTest(label):
                tei = _FakeTEI(rerank=lambda r, body=body: httpx.Response(200, json=body))
                with self.assertRaises(Exception):
                    tei.encoder().compute_score([("q", "a"), ("q", "b")])

    def test_http_error_and_invalid_json_raise(self):
        for label, resp in {
            "500": httpx.Response(500, text="boom"),
            "401": httpx.Response(401),
            "非 JSON": httpx.Response(200, text="<html>bad gateway</html>"),
        }.items():
            with self.subTest(label):
                tei = _FakeTEI(rerank=lambda r, resp=resp: resp)
                with self.assertRaises(Exception):
                    tei.encoder().compute_score([("q", "a")])


class RemoteRerankScoresTests(_ModuleStateCase):
    def test_fifty_candidates_go_in_one_request(self):
        tei = _FakeTEI()
        self.install(tei)
        passages = [f"passage-{i}" for i in range(50)]
        out = rr.rerank_scores("q", passages)
        self.assertEqual(len(tei.requests), 1)
        self.assertEqual(out, [rr._sigmoid(_logit(p)) for p in passages])

    def test_more_than_batch_size_is_split_and_order_kept(self):
        self.assertEqual(rr._RemoteCrossEncoder.batch_size, 64)
        tei = _FakeTEI()
        self.install(tei)
        passages = [f"passage-{i}" for i in range(150)]
        out = rr.rerank_scores("q", passages)
        sizes = [len(json.loads(r.content)["texts"]) for r in tei.requests]
        self.assertEqual(sizes, [64, 64, 22])
        self.assertEqual(out, [rr._sigmoid(_logit(p)) for p in passages])

    def test_deadline_becomes_http_timeout(self):
        tei = _FakeTEI()
        self.install(tei)
        with mock.patch.object(rr, "_monotonic", lambda: 1000.0):
            rr.rerank_scores("q", ["passage-1"], deadline=1007.5)
        t = tei.requests[0].extensions["timeout"]
        self.assertEqual(t["read"], 7.5)
        self.assertEqual(t["connect"], 7.5)

    def test_long_deadline_is_capped_by_remote_timeout(self):
        tei = _FakeTEI()
        self.install(tei)
        settings = mock.Mock(rerank_remote_timeout=4.0)
        with mock.patch.object(rr, "_monotonic", lambda: 1000.0), \
             mock.patch.object(rr, "get_settings", lambda: settings):
            rr.rerank_scores("q", ["passage-1"], deadline=1060.0)
        t = tei.requests[0].extensions["timeout"]
        self.assertEqual(t["read"], 4.0)
        self.assertEqual(t["connect"], 4.0)

    def test_nearly_expired_deadline_uses_floor(self):
        tei = _FakeTEI()
        self.install(tei)
        ticks = iter([1000.0, 1000.0])  # 迴圈檢查時還沒到期、換算時只剩 0.01 秒
        with mock.patch.object(rr, "_monotonic", lambda: next(ticks)):
            rr.rerank_scores("q", ["passage-1"], deadline=1000.01)
        self.assertAlmostEqual(tei.requests[0].extensions["timeout"]["read"], 0.1)

    def test_expired_deadline_sends_nothing(self):
        tei = _FakeTEI()
        self.install(tei)
        self.assertEqual(rr.rerank_scores("q", ["passage-1"], deadline=monotonic() - 1), [])
        self.assertEqual(tei.requests, [])

    def test_no_deadline_uses_remote_timeout(self):
        tei = _FakeTEI()
        self.install(tei)
        settings = mock.Mock(rerank_remote_timeout=4.0)
        with mock.patch.object(rr, "get_settings", lambda: settings):
            rr.rerank_scores("q", ["passage-1"])
        self.assertEqual(tei.requests[0].extensions["timeout"]["read"], 4.0)


class RemoteFailOpenTests(_ModuleStateCase):
    """遠端錯誤：rerank_scored 回同一個輸入 list 物件，且不熔斷。"""

    def _assert_fail_open(self, tei: _FakeTEI):
        enc = self.install(tei)
        scored = _scored(3)
        with self.assertLogs(rr.logger, level="WARNING"):
            out = rr.rerank_scored("q", scored, top_m=3, deadline=monotonic() + 30)
        self.assertIs(out, scored)
        self.assertFalse(rr._load_failed)
        self.assertIs(rr._model, enc)  # 單例還在，下一個請求照常嘗試
        self.assertEqual(len(tei.rerank_requests()), 1)

    def test_http_500(self):
        self._assert_fail_open(_FakeTEI(rerank=lambda r: httpx.Response(500, text="boom")))

    def test_http_401(self):
        self._assert_fail_open(_FakeTEI(rerank=lambda r: httpx.Response(401)))

    def test_batch_too_large_rejection(self):
        self._assert_fail_open(
            _FakeTEI(rerank=lambda r: httpx.Response(422, json={"error": "batch size 64 > 32"}))
        )

    def test_connect_error(self):
        def _boom(request):
            raise httpx.ConnectError("connection refused", request=request)

        self._assert_fail_open(_FakeTEI(rerank=_boom))

    def test_read_timeout(self):
        def _slow(request):
            raise httpx.ReadTimeout("timed out", request=request)

        self._assert_fail_open(_FakeTEI(rerank=_slow))

    def test_invalid_json(self):
        self._assert_fail_open(_FakeTEI(rerank=lambda r: httpx.Response(200, text="<html></html>")))

    def test_count_mismatch(self):
        self._assert_fail_open(
            _FakeTEI(rerank=lambda r: httpx.Response(200, json=[{"index": 0, "score": 1.0}]))
        )

    def test_nan_score(self):
        body = '[{"index":0,"score":NaN},{"index":1,"score":0.1},{"index":2,"score":0.2}]'
        tei = _FakeTEI(
            rerank=lambda r: httpx.Response(
                200, content=body.encode(), headers={"content-type": "application/json"}
            )
        )
        enc = self.install(tei)
        scored = _scored(3)
        out = rr.rerank_scored("q", scored, top_m=3)
        self.assertIs(out, scored)
        self.assertFalse(rr._load_failed)
        self.assertIs(rr._model, enc)

    def test_recovers_on_next_request_after_failure(self):
        state = {"fail": True}

        def _flaky(request):
            if state["fail"]:
                return httpx.Response(503)
            texts = json.loads(request.content)["texts"]
            return httpx.Response(
                200, json=[{"index": i, "score": _logit(t)} for i, t in enumerate(texts)]
            )

        tei = _FakeTEI(rerank=_flaky)
        self.install(tei)
        scored = _scored(3)
        with self.assertLogs(rr.logger, level="WARNING"):
            self.assertIs(rr.rerank_scored("q", scored, top_m=3), scored)
        state["fail"] = False
        out = rr.rerank_scored("q", scored, top_m=3)
        self.assertIsNot(out, scored)
        # passage-2 的 logit 最高，重排後排第一
        self.assertEqual([row.report_id for (_t, _s, row) in out], ["R2", "R1", "R0"])
        self.assertEqual(out[0][1], rr._sigmoid(_logit("passage-2")))

    def test_success_returns_new_list_and_keeps_tail(self):
        tei = _FakeTEI()
        self.install(tei)
        scored = _scored(5)
        out = rr.rerank_scored("q", scored, top_m=3)
        self.assertIsNot(out, scored)
        self.assertEqual(json.loads(tei.requests[0].content)["texts"], ["passage-0", "passage-1", "passage-2"])
        self.assertEqual(out[3:], scored[3:])


class RemoteWarmupTests(_ModuleStateCase):
    def setUp(self):
        super().setUp()
        # 暖機會載入本機退路模型：換成假的，不載真的權重
        patcher = mock.patch.object(rr, "_CrossEncoder", return_value=object())
        self.local_ctor = patcher.start()
        self.addCleanup(patcher.stop)

    def _settings(self):
        settings = mock.Mock(
            rerank_model=MODEL, rerank_remote_failure_threshold=2,
            rerank_remote_retry_seconds=60.0, rerank_fallback_candidates=16,
        )
        return mock.patch.object(rr, "get_settings", lambda: settings)

    def test_matching_model_keeps_rerank_on(self):
        tei = _FakeTEI(model_id=MODEL)
        enc = self.install(tei)
        with self._settings():
            self.assertTrue(rr.warmup())
        self.assertEqual([r.url.path for r in tei.requests], ["/info"])
        self.assertIs(rr._model, enc)
        self.assertFalse(rr._load_failed)

    def test_model_mismatch_trips_breaker(self):
        tei = _FakeTEI(model_id="BAAI/bge-reranker-base")
        self.install(tei)
        with self._settings(), self.assertLogs(rr.logger, level="ERROR") as logs:
            self.assertFalse(rr.warmup())
        self.assertIn("BAAI/bge-reranker-base", logs.output[0])
        self.assertIsNone(rr._model)
        self.assertTrue(rr._load_failed)
        # 熔斷之後的請求不再打遠端，直接 fail-open
        scored = _scored(2)
        self.assertEqual(rr.rerank_scores("q", ["passage-1"]), [])
        self.assertIs(rr.rerank_scored("q", scored, top_m=2), scored)
        self.assertEqual(tei.rerank_requests(), [])

    def test_missing_model_id_trips_breaker(self):
        tei = _FakeTEI(info=lambda r: httpx.Response(200, json={}))
        self.install(tei)
        with self._settings(), self.assertLogs(rr.logger, level="ERROR"):
            self.assertFalse(rr.warmup())
        self.assertTrue(rr._load_failed)

    def _assert_unreachable_is_tolerated(self, tei):
        enc = self.install(tei)
        with self._settings(), self.assertLogs(rr.logger, level="WARNING"):
            self.assertTrue(rr.warmup())
        self.assertIs(rr._model, enc)
        self.assertFalse(rr._load_failed)

    def test_unreachable_does_not_trip_breaker(self):
        def _boom(request):
            raise httpx.ConnectError("connection refused", request=request)

        self._assert_unreachable_is_tolerated(_FakeTEI(info=_boom))

    def test_http_error_does_not_trip_breaker(self):
        self._assert_unreachable_is_tolerated(_FakeTEI(info=lambda r: httpx.Response(503)))

    def test_invalid_json_does_not_trip_breaker(self):
        self._assert_unreachable_is_tolerated(
            _FakeTEI(info=lambda r: httpx.Response(200, text="<html></html>"))
        )


class GetModelSelectionTests(_ModuleStateCase):
    def test_remote_url_builds_remote_encoder_without_loading_local_model(self):
        settings = mock.Mock(
            rerank_remote_url=BASE, rerank_remote_api_key=FAKE_KEY, rerank_model=MODEL
        )
        with mock.patch.object(rr, "get_settings", lambda: settings), \
             mock.patch.object(rr, "_CrossEncoder", side_effect=AssertionError("不該載本機模型")):
            model = rr._get_model()
            self.addCleanup(model.close)
            self.assertIsInstance(model, rr._RemoteCrossEncoder)
            self.assertIs(rr._get_model(), model)  # 單例
        self.assertEqual(model._base, BASE)
        self.assertEqual(model._headers, {"Authorization": f"Bearer {FAKE_KEY}"})
        self.assertFalse(rr._load_failed)

    def test_empty_remote_url_keeps_local_cross_encoder(self):
        settings = mock.Mock(rerank_remote_url="", rerank_remote_api_key="", rerank_model=MODEL)
        sentinel = object()
        with mock.patch.object(rr, "get_settings", lambda: settings), \
             mock.patch.object(rr, "_CrossEncoder", return_value=sentinel) as local, \
             mock.patch.object(rr, "_RemoteCrossEncoder", side_effect=AssertionError("不該建遠端")):
            self.assertIs(rr._get_model(), sentinel)
        local.assert_called_once_with(MODEL)

    def test_local_warmup_does_not_touch_network(self):
        class _Local:
            def compute_score(self, pairs, normalize=False):
                return [0.5] * len(pairs)

        rr._model = _Local()
        self.assertTrue(rr.warmup())
        self.assertEqual(rr.rerank_scores("q", ["a", "b"]), [0.5, 0.5])


class RemoteSettingsTests(unittest.TestCase):
    """直接呼叫 `_load()`：不動 `get_settings()` 的模組層快取。"""

    def test_defaults_are_empty(self):
        env = {"RERANK_REMOTE_URL": "", "RERANK_REMOTE_API_KEY": ""}
        with mock.patch.dict("os.environ", env):
            s = config._load()
        self.assertEqual(s.rerank_remote_url, "")
        self.assertEqual(s.rerank_remote_api_key, "")

    def test_values_are_trimmed_and_key_stays_out_of_repr(self):
        env = {"RERANK_REMOTE_URL": f"  {BASE}/ ", "RERANK_REMOTE_API_KEY": f" {FAKE_KEY}\n"}
        with mock.patch.dict("os.environ", env):
            s = config._load()
        self.assertEqual(s.rerank_remote_url, BASE)
        self.assertEqual(s.rerank_remote_api_key, FAKE_KEY)
        self.assertIn(BASE, repr(s))
        self.assertNotIn(FAKE_KEY, repr(s))

    def test_cached_settings_repr_has_no_key(self):
        env = {"RERANK_REMOTE_URL": BASE, "RERANK_REMOTE_API_KEY": FAKE_KEY}
        with mock.patch.dict("os.environ", env), mock.patch.object(config, "_SETTINGS", None):
            s = config.get_settings()
            self.assertEqual(s.rerank_remote_api_key, FAKE_KEY)
            self.assertNotIn(FAKE_KEY, repr(s))


if __name__ == "__main__":
    unittest.main()
