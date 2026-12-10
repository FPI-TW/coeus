"""遠端 rerank 的單次請求牆鐘上限（`RERANK_REMOTE_TIMEOUT`）與同一筆請求內退回本機的單測。

不連網、不載模型：遠端用假的 httpx transport（卡住不回、或回應本體讀不完），本機 `_CrossEncoder` 換成假物件。

不看真實時間：`rerank` 的兩個時鐘換成同一個假時鐘，`_request` 等背景請求的那個 `Event` 換成 `_Sync.Event`，
「逾時」由假遠端宣告（收到請求就呼叫 `overrun()`）而不是真的等。真實的 `Event.wait(0.3)` 在這裡不可靠：
uv 的 CPython 沒有 `sem_clockwait`，鎖的逾時是對系統時鐘（CLOCK_REALTIME）算的，WSL2 在負載下把系統時鐘
往前校正時，等待會提早返回。
"""

import json
import sys
import threading
import time
import types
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
FALLBACK_CANDIDATES = 16
REMOTE_CANDIDATES = 50
REMOTE_TIMEOUT = 0.3
# 同步點的防呆上限（真實秒數）：只在測試本身壞掉、該發生的事沒發生時才會等到，不是任何斷言的時間條件
HANG_GUARD = 30.0


class _Sync:
    """假時鐘，加上 `_request` 等背景請求的同步點。

    `clock()` 取代 `rerank._monotonic`／`_wall_clock`；時間只在一個地方前進：等待端認定逾時的那一刻，
    一次前進整個 `timeout`。等待端（`Event.wait`）不計時，只等兩件事之一：背景請求結束，
    或假遠端對這個請求呼叫了 `overrun()`（「這個請求不會在時限內回來」）。
    """

    def __init__(self):
        self._cond = threading.Condition()
        # 起點用真實的 monotonic：有的呼叫端（`retrieval_pipeline`）自己用真實時鐘算 deadline
        self._now = time.monotonic()
        self._overruns = 0
        self._abandoned = 0
        sync = self

        class Event:
            def __init__(self):
                self._flag = False

            def is_set(self) -> bool:
                return self._flag

            def set(self) -> None:
                with sync._cond:
                    self._flag = True
                    sync._cond.notify_all()

            def wait(self, timeout=None) -> bool:
                with sync._cond:
                    if not sync._cond.wait_for(lambda: self._flag or sync._overruns, HANG_GUARD):
                        raise AssertionError("背景請求沒有結束，假遠端也沒有宣告逾時")
                    if self._flag:
                        return True
                    sync._overruns -= 1
                    sync._now += timeout
                    sync._abandoned += 1
                    sync._cond.notify_all()
                    return False

        self.Event = Event

    def clock(self) -> float:
        with self._cond:
            return self._now

    def overrun(self) -> None:
        """假遠端：這個請求已經收到，而且不會在時限內回來。"""
        with self._cond:
            self._overruns += 1
            self._cond.notify_all()

    def wait_abandoned(self) -> None:
        """假遠端：等到呼叫端已經因逾時放棄某個請求。"""
        with self._cond:
            if not self._cond.wait_for(lambda: self._abandoned, HANG_GUARD):
                raise AssertionError("呼叫端沒有因逾時放棄請求")


def _row(rid, content):
    vals = [None] * len(ChunkRow._fields)
    vals[ChunkRow._fields.index("report_id")] = rid
    vals[ChunkRow._fields.index("content")] = content
    vals[ChunkRow._fields.index("distance")] = 0.0
    return ChunkRow._make(vals)


def _scored(n):
    return [(0, 0.9 - i * 0.001, _row(f"R{i}", f"passage-{i}")) for i in range(n)]


def _ok(request: httpx.Request) -> httpx.Response:
    texts = json.loads(request.content)["texts"]
    return httpx.Response(200, json=[{"index": i, "score": float(i)} for i in range(len(texts))])


class _StuckTEI:
    """活著但卡住的 Pod：收下請求後不回應，直到 `release()`。"""

    def __init__(self, sync: _Sync):
        self.requests: list[httpx.Request] = []
        self._sync = sync
        self._gate = threading.Event()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self._sync.overrun()
        self._gate.wait(HANG_GUARD)
        return httpx.Response(503, text="released")

    def release(self) -> None:
        self._gate.set()


class _TrickleStream(httpx.SyncByteStream):
    """回應本體分 `chunks` 塊：第一塊馬上給，其餘的等呼叫端逾時放棄之後才給。"""

    def __init__(self, body: bytes, chunks: int, sync: _Sync):
        size = max(1, len(body) // chunks)
        self._parts = [body[i : i + size] for i in range(0, len(body), size)]
        self._sync = sync
        self.served = 0
        self.closed = threading.Event()

    @property
    def total(self) -> int:
        return len(self._parts)

    def __iter__(self):
        for part in self._parts:
            if self.served:
                self._sync.wait_abandoned()
            self.served += 1
            yield part

    def close(self) -> None:
        self.closed.set()


class _SlowBodyTransport(httpx.BaseTransport):
    """連線、送出、標頭都馬上完成，回應本體一塊一塊慢慢來：httpx 的任何一個階段逾時都不會觸發
    （假 transport 根本不拋），但整個請求在時限內讀不完。"""

    def __init__(self, n_texts: int, *, chunks: int, sync: _Sync):
        body = json.dumps([{"index": i, "score": float(i)} for i in range(n_texts)]).encode()
        self.stream = _TrickleStream(body, chunks, sync)
        self._sync = sync
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self._sync.overrun()
        return httpx.Response(200, stream=self.stream)


class _FakeLocal:
    """本機 cross-encoder 的替身：記錄每次收到幾對。"""

    def __init__(self):
        self.calls: list[int] = []

    def compute_score(self, pairs, normalize=False):
        self.calls.append(len(pairs))
        return [0.5] * len(pairs)


class _Case(unittest.TestCase):
    """遠端模式的共同佈置：固定設定、假本機退路、假時鐘與同步點（`self.sync`）；結束時還原模組層狀態。"""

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
            rerank_remote_retry_seconds=60.0,
            rerank_remote_timeout=REMOTE_TIMEOUT,
            rerank_fallback_candidates=FALLBACK_CANDIDATES,
        )
        patcher = mock.patch.object(rr, "get_settings", lambda: self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.local = _FakeLocal()
        rr._fallback_model = self.local

        self.sync = _Sync()
        # `rerank` 只用 `threading.Thread`／`Event`（鎖在 import 時就建好了）：執行緒照舊是真的，只換 Event
        shim = types.SimpleNamespace(Thread=threading.Thread, Event=self.sync.Event)
        for name, value in (("threading", shim), ("_monotonic", self.sync.clock), ("_wall_clock", self.sync.clock)):
            patcher = mock.patch.object(rr, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def now(self) -> float:
        return self.sync.clock()

    def install(self, transport) -> rr._RemoteCrossEncoder:
        if not isinstance(transport, httpx.BaseTransport):
            transport = httpx.MockTransport(transport)
        enc = rr._RemoteCrossEncoder(BASE, client=httpx.Client(transport=transport))
        rr._model = enc
        return enc

    def install_stuck(self) -> _StuckTEI:
        tei = _StuckTEI(self.sync)
        self.addCleanup(tei.release)
        self.install(tei)
        return tei

    def install_failing(self) -> list[httpx.Request]:
        seen: list[httpx.Request] = []

        def _down(request):
            seen.append(request)
            return httpx.Response(503, text="pod gone")

        self.install(_down)
        return seen

    def ask(self, n, **kwargs):
        """一筆請求：回 (輸出, 輸入)；輸出與輸入是同一個物件＝fail-open。"""
        scored = _scored(n)
        return rr.rerank_scored("q", scored, top_m=n, **kwargs), scored


class WallClockCapTests(_Case):
    """`_RemoteCrossEncoder` 的逾時是整個請求的牆鐘上限，不是 httpx 各階段的上限。"""

    def test_stuck_remote_raises_after_the_limit(self):
        tei = self.install_stuck()
        started = self.now()
        with self.assertRaises(TimeoutError):
            rr._model.compute_score([("q", "passage-1")], timeout=REMOTE_TIMEOUT)
        self.assertAlmostEqual(self.now() - started, REMOTE_TIMEOUT)  # 等的就是給它的時限
        self.assertEqual(len(tei.requests), 1)

    def test_slow_body_with_no_phase_timeout_is_still_capped(self):
        transport = _SlowBodyTransport(3, chunks=20, sync=self.sync)
        enc = self.install(transport)
        started = self.now()
        with self.assertRaises(TimeoutError):
            enc.compute_score([("q", f"passage-{i}") for i in range(3)], timeout=REMOTE_TIMEOUT)
        self.assertAlmostEqual(self.now() - started, REMOTE_TIMEOUT)
        phases = transport.requests[0].extensions["timeout"]
        self.assertEqual(phases["read"], REMOTE_TIMEOUT)  # 階段逾時沒被觸發：擋下來的是牆鐘
        # 被放棄的背景請求自己也收手，不把回應讀完
        self.assertTrue(transport.stream.closed.wait(HANG_GUARD))
        self.assertLess(transport.stream.served, transport.stream.total)

    def test_probe_is_capped_too(self):
        tei = self.install_stuck()
        started = self.now()
        with self.assertRaises(TimeoutError):
            rr._model.served_model(timeout=REMOTE_TIMEOUT)
        self.assertAlmostEqual(self.now() - started, REMOTE_TIMEOUT)
        self.assertEqual(tei.requests[0].url.path, "/info")

    def test_fast_response_is_unaffected(self):
        enc = self.install(_ok)
        out = enc.compute_score([("q", "a"), ("q", "b")], timeout=REMOTE_TIMEOUT)
        self.assertEqual(out, [0.0, 1.0])

    def test_errors_from_the_request_are_raised_as_is(self):
        def _refused(request):
            raise httpx.ConnectError("connection refused", request=request)

        with self.assertRaises(httpx.ConnectError):
            self.install(_refused).compute_score([("q", "a")], timeout=REMOTE_TIMEOUT)
        with self.assertRaises(httpx.HTTPStatusError):
            self.install(lambda r: httpx.Response(500)).compute_score([("q", "a")], timeout=REMOTE_TIMEOUT)


class RequestTimeoutTests(_Case):
    """`rerank_scores` 帶給遠端的逾時＝min(剩餘 deadline, `RERANK_REMOTE_TIMEOUT`)。"""

    def _sent_timeout(self, deadline_in):
        seen = []

        def _handler(request):
            seen.append(request.extensions["timeout"]["read"])
            return _ok(request)

        self.install(_handler)
        rr.rerank_scores("q", ["passage-1"], deadline=None if deadline_in is None else self.now() + deadline_in)
        return seen[0]

    def test_long_deadline_uses_remote_timeout(self):
        self.assertEqual(self._sent_timeout(60.0), REMOTE_TIMEOUT)

    def test_short_deadline_wins(self):
        self.assertAlmostEqual(self._sent_timeout(0.2), 0.2)

    def test_no_deadline_uses_remote_timeout(self):
        self.assertEqual(self._sent_timeout(None), REMOTE_TIMEOUT)

    def test_stuck_remote_does_not_hold_the_request_until_the_deadline(self):
        tei = self.install_stuck()
        started = self.now()
        with self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(REMOTE_CANDIDATES, deadline=started + 60.0)
        self.assertIs(out, scored)
        self.assertAlmostEqual(self.now() - started, REMOTE_TIMEOUT)
        self.assertEqual(len(tei.requests), 1)  # 逾時後不再送下一批


class TimeoutCountsAsFailureTests(_Case):
    def test_timeouts_reach_the_threshold_and_mark_remote_down(self):
        self.install_stuck()
        with self.assertLogs(rr.logger, level="WARNING") as logs:
            self.ask(REMOTE_CANDIDATES, deadline=self.now() + 60.0)
            self.assertEqual(rr._remote_failures, 1)
            self.assertFalse(rr._remote_down)
            self.ask(REMOTE_CANDIDATES, deadline=self.now() + 60.0)
        self.assertEqual(rr._remote_failures, THRESHOLD)
        self.assertTrue(rr._remote_down)
        self.assertEqual(len([m for m in logs.output if "remote rerank unavailable" in m]), 1)
        self.assertEqual(rr.candidate_limit(REMOTE_CANDIDATES), FALLBACK_CANDIDATES)
        self.assertFalse(rr._load_failed)  # 逾時不熔斷


class SameRequestFallbackTests(_Case):
    def test_small_head_is_scored_locally_in_the_same_request(self):
        seen = self.install_failing()
        with rr.track_backend() as report, self.assertLogs(rr.logger, level="WARNING") as logs:
            out, scored = self.ask(FALLBACK_CANDIDATES, deadline=self.now() + 60.0)
        self.assertIsNot(out, scored)  # rerank 有套用
        self.assertEqual(len(out), FALLBACK_CANDIDATES)
        self.assertEqual(self.local.calls, [FALLBACK_CANDIDATES])
        self.assertEqual(report, {"backend": "local"})
        self.assertEqual(len(seen), 1)
        self.assertEqual(rr._remote_failures, 1)  # 改用本機不抹掉這次失敗
        self.assertFalse(rr._remote_down)
        self.assertTrue(any("locally in the same request" in m for m in logs.output))

    def test_timeout_also_falls_back_locally(self):
        self.install_stuck()
        started = self.now()
        with rr.track_backend() as report, self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(FALLBACK_CANDIDATES, deadline=started + 60.0)
        self.assertIsNot(out, scored)
        self.assertEqual(report, {"backend": "local"})
        self.assertEqual(self.local.calls, [FALLBACK_CANDIDATES])
        self.assertAlmostEqual(self.now() - started, REMOTE_TIMEOUT)

    def test_no_deadline_falls_back_locally(self):
        self.install_failing()
        with self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(3)
        self.assertIsNot(out, scored)
        self.assertEqual(self.local.calls, [3])

    def test_fifty_candidates_fail_open(self):
        self.install_failing()
        with rr.track_backend() as report, self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(REMOTE_CANDIDATES, deadline=self.now() + 60.0)
        self.assertIs(out, scored)
        self.assertEqual(self.local.calls, [])
        self.assertEqual(report, {})
        self.assertEqual(rr._remote_failures, 1)

    def test_one_over_the_limit_fails_open(self):
        self.install_failing()
        with self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(FALLBACK_CANDIDATES + 1)
        self.assertIs(out, scored)
        self.assertEqual(self.local.calls, [])

    def test_without_fallback_model_fails_open(self):
        self.install_failing()
        rr._fallback_model = None
        ctor = mock.Mock(side_effect=AssertionError("不可以在請求裡載入本機模型"))
        with mock.patch.object(rr, "_CrossEncoder", ctor), self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(FALLBACK_CANDIDATES, deadline=self.now() + 60.0)
        self.assertIs(out, scored)
        ctor.assert_not_called()

    def test_too_little_deadline_left_fails_open(self):
        self.install_failing()
        deadline = self.now() + rr._LOCAL_FALLBACK_MIN_SECONDS - 1.0
        with self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(FALLBACK_CANDIDATES, deadline=deadline)
        self.assertIs(out, scored)
        self.assertEqual(self.local.calls, [])

    def test_local_failure_after_remote_failure_fails_open(self):
        self.install_failing()
        self.local.compute_score = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertLogs(rr.logger, level="WARNING"):
            out, scored = self.ask(FALLBACK_CANDIDATES)
        self.assertIs(out, scored)
        self.assertEqual(rr._remote_failures, 1)
        self.assertFalse(rr._load_failed)

    def test_remote_success_never_touches_local(self):
        self.install(_ok)
        with rr.track_backend() as report:
            out, scored = self.ask(FALLBACK_CANDIDATES)
        self.assertIsNot(out, scored)
        self.assertEqual(report, {"backend": "remote"})
        self.assertEqual(self.local.calls, [])


class BackendStatTests(_Case, unittest.IsolatedAsyncioTestCase):
    """`qa_timing` 的 `rerank_backend`：同筆退回本機時照實際記 `local`。"""

    async def _stage(self, n):
        stats: dict = {}
        _out, applied = await rp._rerank_stage(
            "q", _scored(n), top_m=n, timeout=60.0, timer=None, stats=stats
        )
        return stats, applied

    async def test_same_request_fallback_is_recorded_as_local(self):
        self.install_failing()
        stats, applied = await self._stage(FALLBACK_CANDIDATES)
        self.assertTrue(applied)
        self.assertEqual(rp.rerank_backend_label(stats), "local")

    async def test_oversized_head_is_recorded_as_none(self):
        self.install_failing()
        stats, applied = await self._stage(REMOTE_CANDIDATES)
        self.assertFalse(applied)
        self.assertEqual(rp.rerank_backend_label(stats), "none")


class LocalModeUnchangedTests(_Case):
    """`RERANK_REMOTE_URL` 空：主模型就是本機 cross-encoder，沒有遠端逾時、退路與健康狀態可言。"""

    def setUp(self):
        super().setUp()
        self.settings.rerank_remote_url = ""
        # 讀到遠端專屬設定就讓測試失敗
        type(self.settings).rerank_remote_timeout = mock.PropertyMock(
            side_effect=AssertionError("本機模式不該讀 RERANK_REMOTE_TIMEOUT")
        )
        self.addCleanup(lambda: delattr(type(self.settings), "rerank_remote_timeout"))
        rr._model = self.local
        rr._fallback_model = None

    def test_scores_locally_without_threads_or_remote_state(self):
        with rr.track_backend() as report, mock.patch.object(rr.threading, "Thread") as thread:
            out, scored = self.ask(REMOTE_CANDIDATES, deadline=self.now() + 60.0)
        self.assertIsNot(out, scored)
        self.assertEqual(self.local.calls, [16, 16, 16, 2])  # 本機的分批不變
        self.assertEqual(report, {"backend": "local"})
        thread.assert_not_called()
        self.assertEqual((rr._remote_failures, rr._remote_down), (0, False))

    def test_local_failure_fails_open_and_stays_out_of_remote_health(self):
        self.local.compute_score = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertLogs(rr.logger, level="WARNING") as logs:
            out, scored = self.ask(3)
        self.assertIs(out, scored)
        self.assertEqual(self.local.compute_score.call_count, 1)  # 沒有第二次「退路」嘗試
        self.assertFalse(any("same request" in m for m in logs.output))
        self.assertEqual((rr._remote_failures, rr._remote_down), (0, False))


class TimeoutSettingTests(unittest.TestCase):
    """直接呼叫 `_load()`：不動 `get_settings()` 的模組層快取。"""

    def test_default_is_ten_seconds(self):
        with mock.patch.dict("os.environ"):
            config.os.environ.pop("RERANK_REMOTE_TIMEOUT", None)
            self.assertEqual(config._load().rerank_remote_timeout, 10.0)

    def test_override_and_floor(self):
        with mock.patch.dict("os.environ", {"RERANK_REMOTE_TIMEOUT": "4.5"}):
            self.assertEqual(config._load().rerank_remote_timeout, 4.5)
        with mock.patch.dict("os.environ", {"RERANK_REMOTE_TIMEOUT": "0"}):
            self.assertEqual(config._load().rerank_remote_timeout, 0.1)

    def test_shorter_than_the_rerank_budget_by_default(self):
        with mock.patch.dict("os.environ"):
            for key in ("RERANK_REMOTE_TIMEOUT", "ASK_RERANK_TIMEOUT"):
                config.os.environ.pop(key, None)
            s = config._load()
        # 遠端逾時之後還要留得下一輪本機打分
        self.assertGreaterEqual(s.ask_rerank_timeout - s.rerank_remote_timeout, rr._LOCAL_FALLBACK_MIN_SECONDS)


if __name__ == "__main__":
    unittest.main()
