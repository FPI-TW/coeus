"""遠端 rerank 不可用時退回本機 CPU、候選數降到 `RERANK_FALLBACK_CANDIDATES` 的單測。

不連網、不載模型：遠端用 `httpx.MockTransport`，本機 `_CrossEncoder` 換成假物件，時間用假時鐘。
"""

import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import app.config as config  # noqa: E402
import app.services.rerank as rr  # noqa: E402
import app.services.retrieval_pipeline as rp  # noqa: E402
from app.services.rows import ChunkRow  # noqa: E402

BASE = "https://tei.example.test"
MODEL = "BAAI/bge-reranker-v2-m3"
THRESHOLD = 2
RETRY_SECONDS = 60.0
FALLBACK_CANDIDATES = 16
REMOTE_CANDIDATES = 50


def _row(rid, content):
    vals = [None] * len(ChunkRow._fields)
    vals[ChunkRow._fields.index("report_id")] = rid
    vals[ChunkRow._fields.index("content")] = content
    vals[ChunkRow._fields.index("distance")] = 0.0
    return ChunkRow._make(vals)


def _scored(n):
    return [(0, 0.9 - i * 0.001, _row(f"R{i}", f"passage-{i}")) for i in range(n)]


class _Clock:
    """假時鐘。從真實的 monotonic 起算：`retrieval_pipeline._rerank_stage` 用真實時鐘算 deadline，
    起點寫死的話，開機時間比它短的機器上 deadline 會落在假時鐘之前、rerank 直接中止。"""

    def __init__(self):
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


class _FakeTEI:
    """可切換好壞的假 TEI：`up=False` 時 `/rerank` 與 `/info` 都回 503。"""

    def __init__(self, *, model_id=MODEL):
        self.up = True
        self.model_id = model_id
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.up:
            return httpx.Response(503, text="pod gone")
        if request.method == "GET":  # /info
            return httpx.Response(200, json={"model_id": self.model_id})
        texts = json.loads(request.content)["texts"]
        return httpx.Response(200, json=[{"index": i, "score": float(i)} for i in range(len(texts))])

    def paths(self):
        return [r.url.path for r in self.requests]


class _FakeLocal:
    """本機 cross-encoder 的替身：記錄每次收到幾對。"""

    def __init__(self):
        self.calls: list[int] = []

    def compute_score(self, pairs, normalize=False):
        self.calls.append(len(pairs))
        return [0.5] * len(pairs)


class _FallbackCase(unittest.TestCase):
    """遠端模式的共同佈置：假 TEI 當主後端、假本機模型當退路、假時鐘、固定設定；結束時還原模組層狀態。"""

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

        self.settings = mock.Mock(
            rerank_model=MODEL, rerank_remote_url=BASE, rerank_remote_api_key="",
            rerank_remote_failure_threshold=THRESHOLD,
            rerank_remote_retry_seconds=RETRY_SECONDS,
            rerank_remote_timeout=10.0,
            rerank_fallback_candidates=FALLBACK_CANDIDATES,
        )
        self.clock = _Clock()
        for target, value in (("get_settings", lambda: self.settings), ("_monotonic", self.clock)):
            patcher = mock.patch.object(rr, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.tei = _FakeTEI()
        self.remote = rr._RemoteCrossEncoder(
            BASE, client=httpx.Client(transport=httpx.MockTransport(self.tei))
        )
        self.addCleanup(self.remote.close)
        self.local = _FakeLocal()
        rr._model = self.remote
        rr._fallback_model = self.local

    def ask(self, n):
        """一筆請求：回 (輸出, 輸入)；輸出與輸入是同一個物件＝fail-open。"""
        scored = _scored(n)
        return rr.rerank_scored("q", scored, top_m=n), scored

    def fail_remote(self, times):
        self.tei.up = False
        for _ in range(times):
            out, scored = self.ask(REMOTE_CANDIDATES)
            self.assertIs(out, scored)


class RemoteHealthTests(_FallbackCase):
    def test_below_threshold_stays_remote(self):
        with self.assertNoLogs(rr.logger, level="ERROR"):
            self.fail_remote(THRESHOLD - 1)
        self.assertFalse(rr._remote_down)
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), REMOTE_CANDIDATES)
        self.tei.up = True
        out, scored = self.ask(REMOTE_CANDIDATES)
        self.assertIsNot(out, scored)
        self.assertEqual(rr._remote_failures, 0)  # 成功把連續失敗數歸零
        self.assertEqual(self.local.calls, [])

    def test_success_between_failures_resets_the_count(self):
        self.fail_remote(1)
        self.tei.up = True
        self.ask(REMOTE_CANDIDATES)
        self.fail_remote(1)
        self.assertFalse(rr._remote_down)

    def test_reaching_threshold_switches_to_local_with_fewer_candidates(self):
        with self.assertLogs(rr.logger, level="WARNING") as logs:
            self.fail_remote(THRESHOLD)
        self.assertTrue(rr._remote_down)
        down = [m for m in logs.output if "remote rerank unavailable" in m]
        self.assertEqual(len(down), 1)
        self.assertIn(f"after {THRESHOLD} consecutive failures", down[0])
        self.assertIn("tei.example.test", down[0])
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), FALLBACK_CANDIDATES)
        self.assertEqual(rr.candidate_limit(8), 8)  # 本來就比上限小的不放大
        self.assertEqual(rr.candidate_limit(0), 0)  # rerank 關著的維持關

        before = len(self.tei.requests)
        with rr.track_backend() as report:
            out, scored = self.ask(FALLBACK_CANDIDATES)
        self.assertIsNot(out, scored)
        self.assertEqual(self.local.calls, [FALLBACK_CANDIDATES])
        self.assertEqual(report, {"backend": "local"})
        self.assertEqual(len(self.tei.requests), before)  # 重試間隔內不碰遠端

    def test_failing_request_over_local_limit_fails_open_without_running_local(self):
        self.fail_remote(THRESHOLD)  # 每一筆（50 候選）都斷言回同一個 list 物件
        self.assertEqual(self.local.calls, [])  # 超過本機上限的不在同一筆裡改跑 CPU

    def test_remote_failures_never_trip_the_permanent_breaker(self):
        self.fail_remote(THRESHOLD + 3)
        self.assertFalse(rr._load_failed)
        self.assertIs(rr._model, self.remote)
        self.assertIs(rr._get_model(), self.remote)

    def test_connect_error_and_bad_payload_count_as_failures(self):
        def _boom(request):
            raise httpx.ConnectError("connection refused", request=request)

        self.remote._client = httpx.Client(transport=httpx.MockTransport(_boom))
        out, scored = self.ask(REMOTE_CANDIDATES)
        self.assertIs(out, scored)
        self.remote._client = httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[]))
        )
        out, scored = self.ask(REMOTE_CANDIDATES)
        self.assertIs(out, scored)
        self.assertTrue(rr._remote_down)

    def test_oversized_head_during_fallback_fails_open(self):
        """候選數算好（50）之後遠端才被標記不可用：不讓 CPU 跑 50 筆。"""
        self.fail_remote(THRESHOLD)
        with self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(REMOTE_CANDIDATES)
        self.assertIs(out, scored)
        self.assertEqual(self.local.calls, [])


class ProbeAndRecoveryTests(_FallbackCase):
    def setUp(self):
        super().setUp()
        self.fail_remote(THRESHOLD)
        self.tei.requests.clear()

    def test_no_probe_before_retry_interval(self):
        self.tei.up = True
        self.clock.now += RETRY_SECONDS - 1
        self.ask(FALLBACK_CANDIDATES)
        self.assertEqual(self.tei.requests, [])
        self.assertTrue(rr._remote_down)

    def test_successful_probe_restores_remote_and_candidates(self):
        self.tei.up = True
        self.clock.now += RETRY_SECONDS
        with self.assertLogs(rr.logger, level="INFO") as logs, rr.track_backend() as report:
            out, scored = self.ask(FALLBACK_CANDIDATES)
        self.assertIsNot(out, scored)
        self.assertEqual(self.tei.paths(), ["/info", "/rerank"])
        self.assertEqual(report, {"backend": "remote"})
        self.assertEqual(self.local.calls, [])
        self.assertFalse(rr._remote_down)
        recovered = [m for m in logs.output if "remote rerank recovered" in m]
        self.assertEqual(len(recovered), 1)
        self.assertIn(f"after {THRESHOLD} consecutive failures", recovered[0])
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), REMOTE_CANDIDATES)

    def test_failed_probe_uses_local_and_waits_another_interval(self):
        self.clock.now += RETRY_SECONDS
        out, scored = self.ask(FALLBACK_CANDIDATES)
        self.assertIsNot(out, scored)  # 試探失敗的那一筆仍由本機打分
        self.assertEqual(self.tei.paths(), ["/info"])
        self.assertEqual(self.local.calls, [FALLBACK_CANDIDATES])
        self.assertTrue(rr._remote_down)
        self.ask(FALLBACK_CANDIDATES)
        self.assertEqual(self.tei.paths(), ["/info"])  # 間隔重新起算，下一筆不再試探
        self.clock.now += RETRY_SECONDS
        self.ask(FALLBACK_CANDIDATES)
        self.assertEqual(self.tei.paths(), ["/info", "/info"])

    def test_only_one_request_probes_at_a_time(self):
        self.clock.now += RETRY_SECONDS
        self.assertTrue(rr._claim_probe())
        self.assertFalse(rr._claim_probe())  # 第一個還在試探：第二個直接走本機
        out, scored = self.ask(FALLBACK_CANDIDATES)
        self.assertIsNot(out, scored)
        self.assertEqual(self.tei.requests, [])
        self.assertEqual(self.local.calls, [FALLBACK_CANDIDATES])

    def test_probe_with_wrong_model_stays_on_local_without_breaker(self):
        self.tei.up = True
        self.tei.model_id = "BAAI/bge-reranker-base"
        self.clock.now += RETRY_SECONDS
        self.ask(FALLBACK_CANDIDATES)
        self.assertEqual(self.tei.paths(), ["/info"])
        self.assertTrue(rr._remote_down)
        self.assertFalse(rr._load_failed)
        self.assertEqual(self.local.calls, [FALLBACK_CANDIDATES])

    def test_logs_carry_no_query_string_or_key(self):
        fake_key = "-".join(["fixed", "test", "secret", "fallback"])
        remote = rr._RemoteCrossEncoder(
            f"{BASE}/v1?token={fake_key}", fake_key,
            client=httpx.Client(transport=httpx.MockTransport(self.tei)),
        )
        self.addCleanup(remote.close)
        rr._model = remote
        rr._remote_down, rr._remote_failures = False, 0
        with self.assertLogs(rr.logger, level="INFO") as logs:
            self.fail_remote(THRESHOLD)
            self.tei.up = True
            self.clock.now += RETRY_SECONDS
            self.ask(FALLBACK_CANDIDATES)
        # 只看狀態轉換那兩行（既有的 fail-open 警告帶 traceback，不在這個契約內）
        text = "\n".join(
            r.getMessage() for r in logs.records if r.getMessage().startswith("remote rerank ")
        )
        self.assertIn("remote rerank unavailable", text)
        self.assertIn("remote rerank recovered", text)
        self.assertNotIn(fake_key, text)
        self.assertNotIn("token=", text)


class NoFallbackModelTests(_FallbackCase):
    """本機退路載入失敗：遠端照用，只是沒有退路，也不套候選數上限。"""

    def setUp(self):
        super().setUp()
        rr._fallback_model = None

    def test_load_failure_is_cached_and_leaves_remote_working(self):
        ctor = mock.Mock(side_effect=RuntimeError("no weights"))
        with mock.patch.object(rr, "_CrossEncoder", ctor), \
             self.assertLogs(rr.logger, level="WARNING") as logs:
            self.assertIsNone(rr._get_fallback_model())
            self.assertIsNone(rr._get_fallback_model())
        ctor.assert_called_once_with(MODEL)
        self.assertIn("no fallback", logs.output[0])
        self.assertTrue(rr._fallback_load_failed)
        self.assertFalse(rr._load_failed)
        out, scored = self.ask(REMOTE_CANDIDATES)
        self.assertIsNot(out, scored)

    def test_down_without_fallback_keeps_trying_remote_at_full_size(self):
        rr._fallback_load_failed = True
        self.fail_remote(THRESHOLD)
        self.assertTrue(rr._remote_down)
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), REMOTE_CANDIDATES)
        self.tei.up = True
        with self.assertLogs(rr.logger, level="INFO"):
            out, scored = self.ask(REMOTE_CANDIDATES)  # 不等重試間隔：每筆都試遠端
        self.assertIsNot(out, scored)
        self.assertFalse(rr._remote_down)


class WarmupTests(_FallbackCase):
    def setUp(self):
        super().setUp()
        rr._fallback_model = None
        patcher = mock.patch.object(rr, "_CrossEncoder", return_value=self.local)
        self.local_ctor = patcher.start()
        self.addCleanup(patcher.stop)

    def test_remote_mode_also_loads_local_model(self):
        self.assertTrue(rr.warmup())
        self.local_ctor.assert_called_once_with(MODEL)
        self.assertIs(rr._fallback_model, self.local)
        self.assertIs(rr._model, self.remote)
        self.assertFalse(rr._remote_down)

    def test_unreachable_remote_starts_on_local(self):
        self.tei.up = False
        with self.assertLogs(rr.logger, level="WARNING"):
            self.assertTrue(rr.warmup())
        self.assertTrue(rr._remote_down)
        self.assertFalse(rr._load_failed)
        self.assertIs(rr._fallback_model, self.local)
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), FALLBACK_CANDIDATES)

    def test_model_mismatch_trips_breaker_and_skips_local_load(self):
        self.tei.model_id = "BAAI/bge-reranker-base"
        with self.assertLogs(rr.logger, level="ERROR"):
            self.assertFalse(rr.warmup())
        self.assertTrue(rr._load_failed)
        self.local_ctor.assert_not_called()

    def test_fallback_load_failure_keeps_remote(self):
        self.local_ctor.side_effect = RuntimeError("no weights")
        with self.assertLogs(rr.logger, level="WARNING"):
            self.assertTrue(rr.warmup())
        self.assertFalse(rr._load_failed)
        self.assertTrue(rr._fallback_load_failed)
        out, scored = self.ask(REMOTE_CANDIDATES)
        self.assertIsNot(out, scored)


class LocalModeTests(_FallbackCase):
    """`RERANK_REMOTE_URL` 空：主後端就是本機模型，不載第二份、不碰健康狀態；候選數同樣受本機上限限制。"""

    def setUp(self):
        super().setUp()
        self.settings.rerank_remote_url = ""
        rr._model = self.local
        rr._fallback_model = None

    def test_scoring_unchanged_and_candidates_capped(self):
        with mock.patch.object(rr, "_CrossEncoder", side_effect=AssertionError("不該再載一份")):
            self.assertTrue(rr.warmup())
            with rr.track_backend() as report:
                out, scored = self.ask(REMOTE_CANDIDATES)
        self.assertIsNot(out, scored)
        self.assertEqual(sum(self.local.calls), REMOTE_CANDIDATES)
        self.assertEqual(report, {"backend": "local"})
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), FALLBACK_CANDIDATES)
        self.assertIsNone(rr._fallback_model)
        self.assertEqual(self.tei.requests, [])

    def test_cap_follows_the_setting_and_never_raises_the_count(self):
        self.assertEqual(rr.candidate_limit(8), 8)  # 本來就比上限小的不放大
        self.assertEqual(rr.candidate_limit(0), 0)  # rerank 關著的維持關
        self.settings.rerank_fallback_candidates = 24
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), 24)

    def test_remote_health_flags_do_not_matter_in_local_mode(self):
        # 遠端模式留下的狀態（例如 `.env` 清空網址前 Pod 已經掛了）不影響本機模式的上限
        rr._remote_down = True
        rr._fallback_load_failed = True
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), FALLBACK_CANDIDATES)

    def test_tripped_local_model_keeps_the_configured_count(self):
        rr._load_failed = True  # 已熔斷：不打分，上限沒有意義，維持原值
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), REMOTE_CANDIDATES)

    def test_local_failure_does_not_touch_remote_health(self):
        self.local.compute_score = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(4)
        self.assertIs(out, scored)
        self.assertEqual(rr._remote_failures, 0)
        self.assertFalse(rr._remote_down)


class AskRerankTopMTests(_FallbackCase, unittest.IsolatedAsyncioTestCase):
    """`ask_rerank_top_m`：首輪與 agentic 補查共用的候選數，由本機 CPU 打分時（遠端不可用、或本機模式）降到本機上限。"""

    async def _top_m(self, configured, *, flag=True):
        from app.services import feature_flags

        with mock.patch.object(feature_flags, "policy", mock.AsyncMock(return_value=flag)):
            return await rp.ask_rerank_top_m(configured)

    async def test_candidates_drop_while_down_and_come_back(self):
        self.assertEqual(await self._top_m(REMOTE_CANDIDATES), REMOTE_CANDIDATES)
        self.fail_remote(THRESHOLD)
        self.assertEqual(await self._top_m(REMOTE_CANDIDATES), FALLBACK_CANDIDATES)
        self.assertEqual(await self._top_m(0), 0)
        self.assertEqual(await self._top_m(REMOTE_CANDIDATES, flag=False), 0)
        self.tei.up = True
        self.clock.now += RETRY_SECONDS
        self.ask(FALLBACK_CANDIDATES)  # 試探成功
        self.assertEqual(await self._top_m(REMOTE_CANDIDATES), REMOTE_CANDIDATES)

    async def test_local_mode_is_capped(self):
        self.settings.rerank_remote_url = ""
        rr._model = self.local
        rr._fallback_model = None
        self.assertEqual(await self._top_m(REMOTE_CANDIDATES), FALLBACK_CANDIDATES)
        self.assertEqual(await self._top_m(8), 8)
        self.assertEqual(await self._top_m(REMOTE_CANDIDATES, flag=False), 0)


class RerankBackendStatTests(_FallbackCase, unittest.IsolatedAsyncioTestCase):
    """`qa_timing` 的 `rerank_backend`：經 `_rerank_stage` 的真實執行緒路徑取得。"""

    async def _stage(self, n):
        stats: dict = {}
        scored = _scored(n)
        _out, applied = await rp._rerank_stage(
            "q", scored, top_m=n, timeout=30.0, timer=None, stats=stats
        )
        return stats, applied

    async def test_remote(self):
        stats, applied = await self._stage(REMOTE_CANDIDATES)
        self.assertTrue(applied)
        self.assertEqual(rp.rerank_backend_label(stats), "remote")

    async def test_local_after_fallback(self):
        self.fail_remote(THRESHOLD)
        stats, applied = await self._stage(FALLBACK_CANDIDATES)
        self.assertTrue(applied)
        self.assertEqual(rp.rerank_backend_label(stats), "local")

    async def test_none_when_remote_request_fails_open(self):
        self.tei.up = False
        stats, applied = await self._stage(REMOTE_CANDIDATES)
        self.assertFalse(applied)
        self.assertEqual(rp.rerank_backend_label(stats), "none")

    def test_label_edge_cases(self):
        self.assertEqual(rp.rerank_backend_label({}), "none")  # rerank 關著：沒有任何欄位
        # 逾時後背景工作才寫進後端：沒套用就是 none
        self.assertEqual(
            rp.rerank_backend_label({"rerank_applied": False, "rerank_backend": "remote"}), "none"
        )
        self.assertEqual(
            rp.rerank_backend_label({"rerank_applied": True, "rerank_backend": None}), "none"
        )


class FallbackSettingsTests(unittest.TestCase):
    """直接呼叫 `_load()`：不動 `get_settings()` 的模組層快取。"""

    _KEYS = ("RERANK_REMOTE_FAILURE_THRESHOLD", "RERANK_REMOTE_RETRY_SECONDS", "RERANK_FALLBACK_CANDIDATES")

    def test_defaults(self):
        with mock.patch.dict("os.environ"):
            for key in (*self._KEYS, "ASK_RERANK_CANDIDATES"):
                config.os.environ.pop(key, None)
            s = config._load()
        self.assertEqual(s.rerank_remote_failure_threshold, 2)
        self.assertEqual(s.rerank_remote_retry_seconds, 60.0)
        self.assertEqual(s.rerank_fallback_candidates, 16)
        self.assertEqual(s.ask_rerank_candidates, 16)  # 50 是部署設定，不是程式預設

    def test_overrides_and_floors(self):
        env = dict(zip(self._KEYS, ("5", "12.5", "8")))
        with mock.patch.dict("os.environ", env):
            s = config._load()
        self.assertEqual(
            (s.rerank_remote_failure_threshold, s.rerank_remote_retry_seconds, s.rerank_fallback_candidates),
            (5, 12.5, 8),
        )
        with mock.patch.dict("os.environ", dict(zip(self._KEYS, ("0", "-1", "0")))):
            s = config._load()
        self.assertEqual(
            (s.rerank_remote_failure_threshold, s.rerank_remote_retry_seconds, s.rerank_fallback_candidates),
            (1, 0.0, 1),
        )


if __name__ == "__main__":
    unittest.main()
