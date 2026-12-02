"""app/services/llm_http.py：Chat Completions 的 HTTP 客戶端。

全程不連網：一律以 `httpx.MockTransport` 注入（`llm_http._transport`）。金鑰只用 gitleaks
allowlist 內的假值（`fixed-test-secret-…`），而且以 `mock.patch.dict` 限定在單一測試內——
conftest 在最上方把 `OPENAI_API_KEY` 強制成空字串，這裡的每一條都要自己給。
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.services import llm_http as lh  # noqa: E402
from app.services import llm_models as lm  # noqa: E402

FAKE_KEY = "fixed-test-secret-openai0"
ENV = {"OPENAI_API_KEY": FAKE_KEY, "OPENAI_BASE_URL": "https://api.example.test"}


def _sse(*events, done: bool = True) -> bytes:
    out = []
    for ev in events:
        out.append(ev if isinstance(ev, str) else "data: " + json.dumps(ev, ensure_ascii=False))
        out.append("")
    if done:
        out += ["data: [DONE]", ""]
    return ("\n".join(out) + "\n").encode("utf-8")


def _chunk(content=None, reasoning=None, finish=None, usage=None, model="gpt-6-luna"):
    delta = {}
    if content is not None:
        delta["content"] = content
    if reasoning is not None:
        delta["reasoning_content"] = reasoning
    obj = {"model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    obj["usage"] = usage
    return obj


USAGE = {
    "prompt_tokens": 12, "completion_tokens": 3, "prompt_cache_hit_tokens": 0,
    "prompt_cache_miss_tokens": 12, "completion_tokens_details": {"reasoning_tokens": 0},
}


class _TransportMixin:
    """把 handler 裝進 llm_http，記下每一個送出的請求。"""

    def install(self, handler):
        self.requests: list[httpx.Request] = []

        def recording(request: httpx.Request):
            self.requests.append(request)
            return handler(request)

        lh._transport = httpx.MockTransport(recording)
        lh._reset_clients()

    def uninstall(self):
        lh._transport = None
        lh._reset_clients()

    def body(self, i: int = 0) -> dict:
        return json.loads(self.requests[i].content)


# ── 純函式 ───────────────────────────────────────────────────────────────────
class WhitelistTests(unittest.TestCase):
    def test_only_explicit_names_go_http(self):
        self.assertTrue(lh.is_http_model("gpt-6-luna"))
        # 打錯字、別名、舊模型名、空值都不得被送到付費端點
        for name in ("gpt-6-lun", "sonnet", "haiku", "claude-sonnet-5", "", None, "deepseek-flash", "deepseek-chat"):
            self.assertFalse(lh.is_http_model(name), name)


class BuildBodyTests(unittest.TestCase):
    def test_reasoning_off_without_thinking(self):
        """推理只靠 `reasoning_effort=none` 關掉；`thinking` 不是 OpenAI 參數，Go 對這顆模型回 400。"""
        body = lh.build_body("gpt-6-luna", "q", max_tokens=512)
        self.assertNotIn("thinking", body)
        self.assertEqual(body["reasoning_effort"], "none")

    def test_max_tokens_and_usage_option(self):
        body = lh.build_body("gpt-6-luna", "q", max_tokens=16384)
        self.assertEqual(body["max_completion_tokens"], 16384)
        self.assertNotIn("max_tokens", body)  # 官方已標為 deprecated
        self.assertTrue(body["stream"])
        self.assertEqual(body["stream_options"], {"include_usage": True})

    def test_non_stream_has_no_stream_options(self):
        """官方：stream_options 沒搭配 stream:true 會回 400。"""
        body = lh.build_body("gpt-6-luna", "q", max_tokens=16, stream=False)
        self.assertNotIn("stream_options", body)

    def test_system_optional_and_sanitized(self):
        body = lh.build_body("gpt-6-luna", "a\x00b\ud800", max_tokens=16, system="s\x00ys")
        self.assertEqual(body["messages"][0], {"role": "system", "content": "sys"})
        self.assertEqual(body["messages"][1]["content"], "ab\ufffd")
        body = lh.build_body("gpt-6-luna", "q", max_tokens=16)
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])

    def test_sanitized_body_is_utf8_encodable(self):
        body = lh.build_body("gpt-6-luna", "x\udfff", max_tokens=16)
        json.dumps(body, ensure_ascii=False).encode("utf-8")

    def test_no_provider_specific_fields_in_body(self):
        """openai 與 opencode_go 的 body 一字不差：差異（Go 的 session header）只在 header，沒有 `user_id` 參數。

        `provider` 參數是給其他 provider 的（Azure、Anthropic、自架的 body 形狀不同，tests/test_llm_providers.py）。
        """
        body = lh.build_body("gpt-6-luna", "q", max_tokens=16)
        self.assertNotIn("user_id", body)
        params = inspect.signature(lh.build_body).parameters
        self.assertNotIn("user_id", params)
        for kw in ({}, {"stream": False, "temperature": 0, "response_format": {"type": "json_object"}}):
            with self.subTest(kw=kw):
                self.assertEqual(
                    json.dumps(lh.build_body("gpt-6-luna", "q", max_tokens=16, provider="openai", **kw)),
                    json.dumps(lh.build_body("gpt-6-luna", "q", max_tokens=16, provider="opencode_go", **kw)),
                )

    def test_session_id_shape(self):
        self.assertRegex(lh._session_id("web ask/主答"), r"^[A-Za-z0-9_-]+$")
        self.assertEqual(len(lh._session_id("x" * 600)), 512)
        self.assertIsNone(lh._session_id(""))
        self.assertIsNone(lh._session_id(None))


class ParseSseTests(unittest.TestCase):
    def test_skips_blank_comment_and_other_fields(self):
        for line in ("", ": keep-alive", ":", "event: x", "id: 3", "\r"):
            self.assertIsNone(lh.parse_sse_line(line), repr(line))

    def test_done_and_json(self):
        self.assertIs(lh.parse_sse_line("data: [DONE]"), lh.DONE)
        self.assertEqual(lh.parse_sse_line('data: {"a": 1}\r'), {"a": 1})

    def test_malformed_becomes_error(self):
        self.assertIn("error", lh.parse_sse_line("data: {oops"))


class ConnectTimeoutKnobTests(unittest.TestCase):
    def test_invalid_values_fall_back_to_default(self):
        """`LLM_CONNECT_TIMEOUT` 非數字、nan／inf、≤0 退回 10 秒；合法值照用、仍受 cap 約束。"""
        for raw, want in (("", 10.0), ("3", 3.0), ("abc", 10.0), ("0", 10.0), ("-1", 10.0),
                          ("nan", 10.0), ("inf", 10.0), ("-inf", 10.0)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"LLM_CONNECT_TIMEOUT": raw}):
                self.assertEqual(lh._timeout(60.0).connect, want)
        with mock.patch.dict(os.environ, {"LLM_CONNECT_TIMEOUT": "nan"}):
            self.assertEqual(lh._timeout(60.0, cap=2.0).connect, 2.0)


class ClassifyStatusTests(unittest.TestCase):
    def test_table(self):
        cases = [
            (401, {"error": {"message": "Authentication Fails"}}, lh.AUTH),
            (402, {"error": {"message": "Insufficient Balance"}}, lh.QUOTA),
            (404, "", lh.CONFIG),
            (400, {"error": {"message": "Rejected by our safety system", "type": "invalid_request_error"}},
             lh.CONTENT_FILTER),
            (400, {"error": {"message": "Model Not Exist"}}, lh.CONFIG),
            (400, {"error": {"message": "Invalid request: messages[0]"}}, lh.BAD_REQUEST),
            (422, {"error": {"message": "Invalid Parameters"}}, lh.BAD_REQUEST),
            (429, "", lh.OVERLOADED),
            (500, "", lh.OVERLOADED),
            (503, "Server Busy", lh.OVERLOADED),
            (418, "", lh.OTHER),
        ]
        for status, payload, kind in cases:
            raw = json.dumps(payload) if isinstance(payload, dict) else payload
            with self.subTest(status=status, payload=payload):
                self.assertEqual(lh.classify_status(status, raw)[0], kind)

    def test_quota_codes_win_at_any_status(self):
        """額度用完不看狀態碼看 `error.code`：OpenAI 的 429 同時代表限流與額度用完，後者重試不會好、要整批中止。"""
        for prov in lm.PROVIDERS:
            for code in ("insufficient_quota", "billing_hard_limit_reached"):
                for status in (429, 400, 403, 500):
                    with self.subTest(provider=prov, code=code, status=status):
                        raw = json.dumps({"error": {"message": "You exceeded your current quota", "code": code}})
                        self.assertEqual(lh.classify_status(status, raw, prov)[0], lh.QUOTA)

    def test_403_is_auth_on_both_providers(self):
        """權限或地區限制每一篇都會踩到：歸帳號層級（整批中止），不是單篇失敗。"""
        for prov in lm.PROVIDERS:
            with self.subTest(provider=prov):
                raw = json.dumps({"error": {"message": "Country, region, or territory not supported"}})
                self.assertEqual(lh.classify_status(403, raw, prov)[0], lh.AUTH)
                self.assertIn(lh.AUTH, lh.ACCOUNT_KINDS)

    def test_plain_429_is_overloaded_on_both_providers(self):
        """限流重試就好，不得升級成 QUOTA（會整批中止）；`_is_go_quota` 明確排除「rate limit」。"""
        for prov in lm.PROVIDERS:
            for raw in (
                json.dumps({"error": {"message": "Rate limit reached for requests", "code": "rate_limit_exceeded"}}),
                json.dumps({"error": {"message": "Rate limit reached"}}),
                "",
            ):
                with self.subTest(provider=prov, raw=raw):
                    self.assertEqual(lh.classify_status(429, raw, prov)[0], lh.OVERLOADED)

    def test_go_quota_message_only_counts_on_go(self):
        """Go 沒有 `error.code` 可看才比對訊息；同一句話在 OpenAI 路徑沒有 code，照限流處理。"""
        raw = json.dumps({"error": {"message": "Monthly usage limit reached for this model"}})
        self.assertEqual(lh.classify_status(429, raw, lm.PROVIDER_OPENCODE_GO)[0], lh.QUOTA)
        self.assertEqual(lh.classify_status(429, raw, lm.PROVIDER_OPENAI)[0], lh.OVERLOADED)

    def test_content_policy_codes_and_messages(self):
        for code in ("content_policy_violation", "content_filter", "moderation_blocked", "invalid_prompt"):
            with self.subTest(code=code):
                raw = json.dumps({"error": {"message": "x", "code": code}})
                self.assertEqual(lh.classify_status(400, raw)[0], lh.CONTENT_FILTER)
        # 訊息比對接住沒帶 code 的回應（Go 轉送時可能丟掉）
        for message in ("This request may violate our usage policies.", "Rejected by our safety system",
                        "filtered due to the content management policy"):
            with self.subTest(message=message):
                raw = json.dumps({"error": {"message": message}})
                self.assertEqual(lh.classify_status(400, raw)[0], lh.CONTENT_FILTER)

    def test_model_not_found_code_is_config(self):
        raw = json.dumps({"error": {"message": "x", "code": "model_not_found"}})
        self.assertEqual(lh.classify_status(400, raw)[0], lh.CONFIG)

    def test_deepseek_vocabulary_no_longer_means_anything(self):
        """舊供應商的審查訊息不在詞彙內：照一般 400 處理。"""
        raw = json.dumps({"error": {"message": "Content Exists Risk"}})
        self.assertEqual(lh.classify_status(400, raw)[0], lh.BAD_REQUEST)

    def test_detail_redacts_echoed_key(self):
        # 執行期組字串：寫成字面值的話，gitleaks 內建的 generic-api-key 規則會抓這個測試檔
        echoed = "sk-" + "abcd1234" + "efgh"
        _, detail = lh.classify_status(
            401, json.dumps({"error": {"message": "Your api key: " + echoed + " is invalid"}})
        )
        self.assertNotIn("abcd1234", detail)
        self.assertIn("HTTP 401", detail)


class ErrorStringTests(unittest.TestCase):
    def test_prefix_and_single_line(self):
        s = lh.error_string(lh.OVERLOADED, "HTTP 503\tbusy\nline2")
        self.assertTrue(s.startswith("API[overloaded] "))
        self.assertNotIn("\t", s)
        self.assertNotIn("\n", s)

    def test_every_kind_distinct(self):
        kinds = [lh.AUTH, lh.QUOTA, lh.CONFIG, lh.CONTENT_FILTER, lh.BAD_REQUEST, lh.OVERLOADED,
                 lh.NETWORK, lh.TIMEOUT, lh.TRUNCATED, lh.EMPTY, lh.OTHER]
        strings = {lh.error_string(k) for k in kinds}
        self.assertEqual(len(strings), len(kinds))

    def test_length_capped_and_redacted(self):
        s = lh.error_string(lh.OTHER, "sk-0123456789abcdef " + "x" * 1000)
        self.assertLessEqual(len(s), 300)
        self.assertNotIn("0123456789abcdef", s)

    def test_account_and_transient_sets(self):
        self.assertEqual(lh.ACCOUNT_KINDS, {lh.AUTH, lh.QUOTA, lh.CONFIG})
        self.assertEqual(lh.TRANSIENT_KINDS, {lh.OVERLOADED, lh.NETWORK})
        # 決定性的失敗不可列為可重試：重打只是再付一次錢
        for kind in (lh.TRUNCATED, lh.CONTENT_FILTER, lh.EMPTY, lh.BAD_REQUEST, lh.TIMEOUT):
            self.assertNotIn(kind, lh.TRANSIENT_KINDS)


# ── 線上串流 ─────────────────────────────────────────────────────────────────
async def _collect(agen) -> tuple[list[str], lh.ChatOutcome]:
    """收齊文字；結局物件必須恰好一個、而且在最後。"""
    texts: list[str] = []
    outcomes: list[lh.ChatOutcome] = []
    async for item in agen:
        if isinstance(item, lh.ChatOutcome):
            outcomes.append(item)
        else:
            if outcomes:
                raise AssertionError("ChatOutcome 之後不得再有文字")
            texts.append(item)
    if len(outcomes) != 1:
        raise AssertionError(f"ChatOutcome 應恰好一個，實際 {len(outcomes)}")
    return texts, outcomes[0]


class AstreamChatTests(_TransportMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, ENV)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.uninstall()

    def _stream(self, **kw):
        kw.setdefault("max_tokens", 256)
        kw.setdefault("first_token_timeout", 5.0)
        return lh.astream_chat("gpt-6-luna", "問題", **kw)

    async def test_happy_path_filters_reasoning_and_keepalive(self):
        payload = _sse(
            ": keep-alive",
            _chunk(reasoning="思考中……"),
            _chunk(content="台積電"),
            ": keep-alive",
            _chunk(content="目標價"),
            _chunk(content="", finish="stop"),
            {"model": "gpt-6-luna", "choices": [], "usage": USAGE},
        )
        self.install(lambda req: httpx.Response(200, content=payload))
        texts, out = await _collect(self._stream(system="系統", task="t", user_id="web-ask"))
        self.assertEqual(texts, ["台積電", "目標價"])
        self.assertIsNone(out.kind)
        self.assertTrue(out.streamed)
        self.assertEqual(out.usage, USAGE)
        self.assertEqual(out.reasoning_chars, len("思考中……"))
        self.assertEqual(out.model_resp, "gpt-6-luna")
        self.assertIsNotNone(out.ttft_ms)
        # 請求形狀
        req = self.requests[0]
        self.assertEqual(str(req.url), "https://api.example.test/chat/completions")
        self.assertEqual(req.headers["authorization"], f"Bearer {FAKE_KEY}")
        body = self.body()
        self.assertNotIn("thinking", body)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["max_completion_tokens"], 256)
        self.assertEqual(body["messages"][0]["content"], "系統")

    async def test_missing_key_sends_nothing(self):
        self.install(lambda req: httpx.Response(200, content=_sse()))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            texts, out = await _collect(self._stream())
        self.assertEqual(texts, [])
        self.assertEqual(out.kind, lh.AUTH)
        self.assertEqual(self.requests, [])

    async def test_error_statuses(self):
        cases = [
            (402, {"error": {"message": "Insufficient Balance"}}, {}, lh.QUOTA, None),
            (429, {"error": {"message": "Rate Limit"}}, {"Retry-After": "5"}, lh.OVERLOADED, 5.0),
            (400, {"error": {"message": "Rejected by our safety system"}}, {}, lh.CONTENT_FILTER, None),
            (401, {"error": {"message": "Authentication Fails"}}, {}, lh.AUTH, None),
        ]
        for status, payload, headers, kind, retry_after in cases:
            with self.subTest(status=status):
                self.install(lambda req, s=status, p=payload, h=headers: httpx.Response(s, json=p, headers=h))
                texts, out = await _collect(self._stream())
                self.assertEqual(texts, [])
                self.assertEqual(out.kind, kind)
                self.assertEqual(out.status, status)
                self.assertEqual(out.retry_after, retry_after)
                self.assertFalse(out.streamed)

    async def test_length_after_text_is_truncated_but_streamed(self):
        payload = _sse(_chunk(content="一半"), _chunk(content="", finish="length", usage=USAGE))
        self.install(lambda req: httpx.Response(200, content=payload))
        texts, out = await _collect(self._stream())
        self.assertEqual(texts, ["一半"])
        self.assertEqual(out.kind, lh.TRUNCATED)
        self.assertTrue(out.streamed)

    async def test_content_filter_finish_reason(self):
        payload = _sse(_chunk(content="部分"), _chunk(content="", finish="content_filter"))
        self.install(lambda req: httpx.Response(200, content=payload))
        _, out = await _collect(self._stream())
        self.assertEqual(out.kind, lh.CONTENT_FILTER)

    async def test_reasoning_only_is_empty_never_substituted(self):
        """content 空時絕不拿 reasoning 補位——它會經純文字 fallback 寫進 DB。"""
        payload = _sse(_chunk(reasoning="長長的推理"), _chunk(content="", finish="stop"))
        self.install(lambda req: httpx.Response(200, content=payload))
        texts, out = await _collect(self._stream())
        self.assertEqual(texts, [])
        self.assertEqual(out.kind, lh.EMPTY)
        self.assertNotIn("推理", "".join(texts))

    async def test_stream_cut_without_done_is_network(self):
        payload = _sse(_chunk(content="開頭"), done=False)
        self.install(lambda req: httpx.Response(200, content=payload))
        texts, out = await _collect(self._stream())
        self.assertEqual(texts, ["開頭"])
        self.assertEqual(out.kind, lh.NETWORK)

    async def test_in_stream_error_objects(self):
        for message, kind in (("Rejected by our safety system", lh.CONTENT_FILTER), ("server error", lh.OVERLOADED)):
            with self.subTest(message=message):
                payload = _sse({"error": {"message": message}})
                self.install(lambda req, p=payload: httpx.Response(200, content=p))
                texts, out = await _collect(self._stream())
                self.assertEqual(texts, [])
                self.assertEqual(out.kind, kind)

    async def test_connect_error_is_network(self):
        def boom(req):
            raise httpx.ConnectError("refused", request=req)

        self.install(boom)
        _, out = await _collect(self._stream())
        self.assertEqual(out.kind, lh.NETWORK)

    async def test_first_token_deadline_under_keepalive(self):
        """伺服器排隊時一直送 keep-alive：read 逾時永遠不觸發，只能靠首字期限收手。"""

        async def queued():
            # 有上限：期限機制若被改壞，測試要以斷言失敗收場，而不是卡住整個 pytest
            for _ in range(150):
                yield b": keep-alive\n\n"
                await asyncio.sleep(0.02)

        self.install(lambda req: httpx.Response(200, content=queued()))
        t0 = time.monotonic()
        texts, out = await _collect(self._stream(first_token_timeout=0.2))
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertEqual(texts, [])
        self.assertEqual(out.kind, lh.TIMEOUT)

    async def test_deadline_does_not_cut_after_first_token(self):
        """首字期限只管到第一個字；之後的慢串流不得被靜默截斷。"""

        async def slow_answer():
            yield _sse(_chunk(content="第一段"), done=False)
            await asyncio.sleep(0.4)
            yield _sse(_chunk(content="第二段"), _chunk(content="", finish="stop"))

        self.install(lambda req: httpx.Response(200, content=slow_answer()))
        texts, out = await _collect(self._stream(first_token_timeout=0.15))
        self.assertEqual(texts, ["第一段", "第二段"])
        self.assertIsNone(out.kind)

    async def test_deadline_holds_when_driven_by_with_heartbeat(self):
        """生產的驅動方式：`_with_heartbeat` 每次 `__anext__` 開新 Task。

        跨 yield 的 `asyncio.timeout` 在這種驅動下第一個 yield 之後就失效；llm_http 的期限
        必須在這裡也準時生效。
        """
        from web import deps

        async def queued():
            # 有上限：期限機制若被改壞，測試要以斷言失敗收場，而不是卡住整個 pytest
            for _ in range(150):
                yield b": keep-alive\n\n"
                await asyncio.sleep(0.02)

        self.install(lambda req: httpx.Response(200, content=queued()))
        t0 = time.monotonic()
        items = []
        async for item in deps._with_heartbeat(self._stream(first_token_timeout=0.2), interval=0.05):
            items.append(item)
        self.assertLess(time.monotonic() - t0, 2.0)
        outcomes = [i for i in items if isinstance(i, lh.ChatOutcome)]
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].kind, lh.TIMEOUT)

    async def test_consumer_close_releases_response(self):
        closed = asyncio.Event()

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield _sse(_chunk(content="a"), done=False)
                await asyncio.sleep(10)
                yield b""

            async def aclose(self):
                closed.set()

        self.install(lambda req: httpx.Response(200, stream=Stream()))
        agen = self._stream()
        first = await agen.__anext__()
        self.assertEqual(first, "a")
        await agen.aclose()
        self.assertTrue(closed.is_set(), "中途關閉產生器時必須釋放 HTTP 回應")

    async def test_cancel_releases_response(self):
        closed = asyncio.Event()
        started = asyncio.Event()

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                await asyncio.sleep(10)
                yield b""

            async def aclose(self):
                closed.set()

        self.install(lambda req: httpx.Response(200, stream=Stream()))

        async def consume():
            async for _ in self._stream():
                pass

        task = asyncio.ensure_future(consume())
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())


class EventLoopIsolationTests(_TransportMixin, unittest.TestCase):
    """批次的 asyncio.run 與測試每次都換 loop；全域 client 綁在舊 loop 上會出錯。"""

    def tearDown(self):
        self.uninstall()

    def test_two_loops_in_a_row(self):
        payload = _sse(_chunk(content="ok"), _chunk(content="", finish="stop"))
        self.install(lambda req: httpx.Response(200, content=payload))
        with mock.patch.dict(os.environ, ENV):
            for _ in range(2):
                texts, out = asyncio.run(_collect(lh.astream_chat(
                    "gpt-6-luna", "q", max_tokens=16, first_token_timeout=5)))
                self.assertEqual(texts, ["ok"])
                self.assertIsNone(out.kind)


# ── 批次同步 ─────────────────────────────────────────────────────────────────
class CompleteChatTests(_TransportMixin, unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, ENV)
        self._env.start()
        self.sleeps: list[float] = []

    def tearDown(self):
        self._env.stop()
        self.uninstall()

    def _call(self, **kw):
        kw.setdefault("max_tokens", 512)
        kw.setdefault("timeout", 30.0)
        kw.setdefault("sleep", self.sleeps.append)
        return lh.complete_chat("gpt-6-luna", "標註這篇", **kw)

    def _seq(self, *responses):
        it = iter(responses)
        self.install(lambda req: next(it)())

    def test_success_joins_content(self):
        payload = _sse(
            _chunk(content='{"a"'), _chunk(content=": 1}"), _chunk(content="", finish="stop"),
            {"choices": [], "usage": USAGE},
        )
        self.install(lambda req: httpx.Response(200, content=payload))
        res = self._call(task="tag", system="系統", user_id="batch-tag", max_tokens=16384)
        self.assertEqual(res.text, '{"a": 1}')
        self.assertIsNone(res.error)
        self.assertEqual(res.attempts, 1)
        self.assertEqual(res.outcome.usage, USAGE)
        # 請求形狀：批次改壞 stream／system／max_tokens 時，這裡要紅
        req = self.requests[0]
        self.assertEqual(str(req.url), "https://api.example.test/chat/completions")
        self.assertEqual(req.headers["authorization"], f"Bearer {FAKE_KEY}")
        body = self.body()
        self.assertIs(body["stream"], True)
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertNotIn("thinking", body)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["max_completion_tokens"], 16384)
        self.assertEqual(body["messages"][0], {"role": "system", "content": "系統"})
        self.assertNotIn("user_id", body)

    def test_transient_retried_with_retry_after(self):
        ok = _sse(_chunk(content="好"), _chunk(content="", finish="stop"))
        self._seq(
            lambda: httpx.Response(429, json={"error": {"message": "Rate Limit"}}, headers={"Retry-After": "3"}),
            lambda: httpx.Response(200, content=ok),
        )
        res = self._call()
        self.assertEqual(res.text, "好")
        self.assertEqual(res.attempts, 2)
        self.assertEqual(self.sleeps, [3.0])

    def test_transient_exhausted(self):
        self._seq(*[lambda: httpx.Response(503, text="busy")] * 3)
        res = self._call()
        self.assertIsNone(res.text)
        self.assertTrue(res.error.startswith("API[overloaded]"))
        self.assertEqual(res.attempts, 3)
        self.assertEqual(len(self.sleeps), 2)

    def test_deterministic_failures_not_retried(self):
        """截斷、審查、空回應、400、402：重打只是再付一次錢，一律只打一次。"""
        cases = [
            (lambda: httpx.Response(400, json={"error": {"message": "Rejected by our safety system"}}),
             "API[content_filter]"),
            (lambda: httpx.Response(200, content=_sse(_chunk(content="半"), _chunk(content="", finish="length"))),
             "API[truncated]"),
            (lambda: httpx.Response(200, content=_sse(_chunk(reasoning="r"), _chunk(content="", finish="stop"))),
             "API[empty]"),
            (lambda: httpx.Response(400, json={"error": {"message": "bad"}}), "API[bad_request]"),
            (lambda: httpx.Response(402, json={"error": {"message": "Insufficient Balance"}}), "API[quota]"),
        ]
        for make, prefix in cases:
            with self.subTest(prefix=prefix):
                self.install(lambda req, m=make: m())
                res = self._call()
                self.assertIsNone(res.text)
                self.assertTrue(res.error.startswith(prefix), res.error)
                self.assertEqual(len(self.requests), 1)

    def test_truncated_reports_max_tokens(self):
        payload = _sse(_chunk(content="半"), _chunk(content="", finish="length"))
        self.install(lambda req: httpx.Response(200, content=payload))
        res = self._call(max_tokens=16384)
        self.assertIn("max_tokens=16384", res.error)
        self.assertEqual(res.kind, lh.TRUNCATED)
        self.assertIsNone(res.text, "截斷不是部分成功")
        self.assertEqual(res.partial, "半", "截斷時帶回已收到的文字，給呼叫端留診斷")

    def test_partial_only_on_truncation(self):
        self.install(lambda req: httpx.Response(200, content=_sse(_chunk(content="", finish="stop"))))
        self.assertIsNone(self._call().partial)
        full = _sse(_chunk(content="完整"), _chunk(content="", finish="stop"))
        self.install(lambda req: httpx.Response(200, content=full))
        self.assertIsNone(self._call().partial)

    def test_missing_key_sends_nothing(self):
        self.install(lambda req: httpx.Response(200, content=_sse()))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "  "}):
            res = self._call()
        self.assertTrue(res.error.startswith("API[auth]"))
        self.assertEqual(self.requests, [])

    def test_total_deadline_under_keepalive(self):
        """排隊時的 keep-alive 會一直重置 read 逾時；總期限要靠逐行檢查 monotonic。"""

        def queued():
            for _ in range(150):  # 有上限，理由同上
                yield b": keep-alive\n\n"
                time.sleep(0.02)

        self.install(lambda req: httpx.Response(200, content=queued()))
        t0 = time.monotonic()
        res = self._call(timeout=0.3)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertTrue(res.error.startswith("API[timeout]"))
        # 伺服器完全不送位元組時只能靠 read 逾時收手；它不得超過呼叫端給的總期限
        timeouts = self.requests[0].extensions["timeout"]
        for name in ("connect", "read", "write"):
            self.assertLessEqual(timeouts[name], 0.3, name)

    def test_backoff_never_sleeps_past_deadline(self):
        self._seq(*[lambda: httpx.Response(429, headers={"Retry-After": "50"})] * 3)
        res = self._call(timeout=5.0)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(res.attempts, 1)
        self.assertTrue(res.error.startswith("API[overloaded]"))

    def test_error_strings_are_single_line(self):
        self.install(lambda req: httpx.Response(400, json={"error": {"message": "a\tb\nc"}}))
        res = self._call()
        self.assertNotIn("\t", res.error)
        self.assertNotIn("\n", res.error)


# ── 審查補強：串流中途、設定錯誤、分行、連線回收 ───────────────────────────────
class _AsyncStream(httpx.AsyncByteStream):
    """依序吐出 chunks；遇到例外物件就拋出（模擬串流中途斷線）。"""

    def __init__(self, *chunks, on_consumed=None):
        self.chunks = chunks
        self.on_consumed = on_consumed

    async def __aiter__(self):
        for c in self.chunks:
            if isinstance(c, BaseException):
                raise c
            yield c
        if self.on_consumed:
            self.on_consumed()


class _SyncStream(httpx.SyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    def __iter__(self):
        for c in self.chunks:
            if isinstance(c, BaseException):
                raise c
            yield c


class LineSplitterTests(unittest.TestCase):
    def test_only_cr_lf_split_lines(self):
        """SSE 只以 CRLF／LF／CR 分行；U+2028 等在 JSON 裡可以不跳脫，不能拿來切。"""
        sp = lh._LineSplitter()
        self.assertEqual(sp.feed("a\u2028b\nc\u0085d\r\ne\u2029f\rg"), ["a\u2028b", "c\u0085d", "e\u2029f"])
        self.assertEqual(sp.flush(), ["g"])

    def test_crlf_split_across_chunks(self):
        sp = lh._LineSplitter()
        self.assertEqual(sp.feed("data: 1\r"), [])
        self.assertEqual(sp.feed("\ndata: 2\r\n"), ["data: 1", "data: 2"])
        self.assertEqual(sp.flush(), [])


class StreamEdgeTests(_TransportMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, ENV)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.uninstall()

    def _stream(self, **kw):
        kw.setdefault("max_tokens", 256)
        kw.setdefault("first_token_timeout", 5.0)
        return lh.astream_chat("gpt-6-luna", "問題", **kw)

    async def test_unicode_line_separator_inside_content(self):
        payload = _sse(_chunk(content="甲\u2028乙"), _chunk(content="", finish="stop"))
        self.install(lambda req: httpx.Response(200, content=payload))
        texts, out = await _collect(self._stream())
        self.assertEqual("".join(texts), "甲\u2028乙")
        self.assertIsNone(out.kind)

    async def test_refusal_is_content_filter(self):
        """模型拒答（delta.refusal）不是內容：歸內容審查，不重試。"""
        for label, events in (
            ("refusal_only", [{"model": "gpt-6-luna",
                               "choices": [{"index": 0, "delta": {"refusal": "I can't"}, "finish_reason": None}]}]),
            ("after_text", [_chunk(content="一半"),
                            {"model": "gpt-6-luna",
                             "choices": [{"index": 0, "delta": {"refusal": "I can't"}, "finish_reason": None}]}]),
        ):
            with self.subTest(label):
                self.install(lambda req, e=events: httpx.Response(200, content=_sse(*e)))
                _, out = await _collect(self._stream())
                self.assertEqual(out.kind, lh.CONTENT_FILTER)
                self.assertIn("refusal", out.detail)
                self.assertEqual(len(self.requests), 1)

    async def test_error_object_after_text(self):
        payload = _sse(_chunk(content="一半"), {"error": {"message": "server error"}})
        self.install(lambda req: httpx.Response(200, content=payload))
        texts, out = await _collect(self._stream())
        self.assertEqual(texts, ["一半"])
        self.assertEqual(out.kind, lh.OVERLOADED)
        self.assertTrue(out.streamed)

    async def test_disconnect_after_finish_reason_is_success(self):
        """finish_reason 已到才斷線：答案完整，不得判成網路錯誤（批次會因此重打、丟掉答案）。"""
        stream = _AsyncStream(
            _sse(_chunk(content="完整答案"), _chunk(content="", finish="stop"), done=False),
            httpx.RemoteProtocolError("incomplete chunked read"),
        )
        self.install(lambda req: httpx.Response(200, stream=stream))
        texts, out = await _collect(self._stream())
        self.assertEqual(texts, ["完整答案"])
        self.assertIsNone(out.kind)

    async def test_disconnect_before_finish_is_network(self):
        stream = _AsyncStream(_sse(_chunk(content="一半"), done=False), httpx.ReadError("reset"))
        self.install(lambda req: httpx.Response(200, stream=stream))
        texts, out = await _collect(self._stream())
        self.assertEqual(texts, ["一半"])
        self.assertEqual(out.kind, lh.NETWORK)
        self.assertTrue(out.streamed)

    async def test_read_timeout_before_first_token_is_timeout(self):
        """首字前伺服器沉默（httpx read 逾時）歸 TIMEOUT：外層不重試（見模組 docstring）。
        標頭之前與標頭之後、首字之前兩個時點都一樣；首字之後的 read 逾時仍是 NETWORK（截斷）。"""

        def silent_headers(req):
            raise httpx.ReadTimeout("no bytes", request=req)

        for name, handler in (
            ("send", silent_headers),
            ("body", lambda req: httpx.Response(
                200, stream=_AsyncStream(b": keep-alive\n\n", httpx.ReadTimeout("no bytes")))),
        ):
            with self.subTest(at=name):
                self.install(handler)
                texts, out = await _collect(self._stream())
                self.assertEqual(texts, [])
                self.assertEqual(out.kind, lh.TIMEOUT)
                self.assertFalse(out.streamed)
                self.assertIn("ReadTimeout", out.detail)
        self.install(lambda req: httpx.Response(
            200, stream=_AsyncStream(_sse(_chunk(content="一半"), done=False), httpx.ReadTimeout("no bytes"))))
        texts, out = await _collect(self._stream())
        self.assertEqual((texts, out.kind, out.streamed), (["一半"], lh.NETWORK, True))

    async def test_read_timeout_after_reasoning_names_reasoning(self):
        """收到 reasoning 後才沉默：detail 要說伺服器回應過（不是「未送出任何位元組」），分類不變。"""
        self.install(lambda req: httpx.Response(200, stream=_AsyncStream(
            _sse(_chunk(reasoning="想一想"), done=False), httpx.ReadTimeout("no bytes"))))
        texts, out = await _collect(self._stream())
        self.assertEqual((texts, out.kind, out.streamed), ([], lh.TIMEOUT, False))
        self.assertIn("reasoning", out.detail)
        self.assertIn("ReadTimeout", out.detail)
        self.assertNotIn("未送出任何位元組", out.detail)
        self.assertEqual(out.reasoning_chars, 3)

    async def test_total_timeout_counts_from_call_start_not_first_token(self):
        """總時限從呼叫開始算：首字 0.3 秒才到、總時限 0.4 秒、之後慢速滴字 → 約 0.4 秒截斷。
        若在首字時重設期限（從首字起算），會拖到約 0.7 秒。"""
        async def late_then_drip():
            await asyncio.sleep(0.3)
            for i in range(100):
                yield _sse(_chunk(content=f"{i}"), done=False)
                await asyncio.sleep(0.05)
            yield _sse(_chunk(content="", finish="stop"))

        self.install(lambda req: httpx.Response(200, content=late_then_drip()))
        t0 = time.monotonic()
        texts, out = await _collect(self._stream(first_token_timeout=5.0, total_timeout=0.4))
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.35)
        self.assertLess(elapsed, 0.6)
        self.assertTrue(0 < len(texts) < 100)
        self.assertEqual((out.kind, out.streamed), (lh.TIMEOUT, True))
        self.assertIn("總時限", out.detail)

    async def test_total_timeout_after_text(self):
        """吐字後的牆鐘總時限：到期＝TIMEOUT 且 streamed（呼叫端當截斷）；None＝不設。"""
        async def drip():
            for i in range(100):
                yield _sse(_chunk(content=f"{i}"), done=False)
                await asyncio.sleep(0.02)
            yield _sse(_chunk(content="", finish="stop"))

        self.install(lambda req: httpx.Response(200, content=drip()))
        t0 = time.monotonic()
        texts, out = await _collect(self._stream(total_timeout=0.3))
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertTrue(0 < len(texts) < 100)
        self.assertEqual(out.kind, lh.TIMEOUT)
        self.assertTrue(out.streamed)
        self.assertIn("總時限", out.detail)

    async def test_total_timeout_after_finish_reason_keeps_success(self):
        """finish_reason 已到、只差 [DONE] 時到期：答案完整，以 finish_reason 為準。"""
        async def finished_then_hang():
            yield _sse(_chunk(content="完整"), _chunk(content="", finish="stop"), done=False)
            await asyncio.sleep(5)
            yield b""

        self.install(lambda req: httpx.Response(200, content=finished_then_hang()))
        texts, out = await _collect(self._stream(total_timeout=0.2))
        self.assertEqual(texts, ["完整"])
        self.assertIsNone(out.kind)

    async def test_total_timeout_shorter_than_first_token_bounds_first_token(self):
        async def queued():
            for _ in range(100):
                yield b": keep-alive\n\n"
                await asyncio.sleep(0.02)

        self.install(lambda req: httpx.Response(200, content=queued()))
        t0 = time.monotonic()
        texts, out = await _collect(self._stream(first_token_timeout=5.0, total_timeout=0.2))
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual((texts, out.kind, out.streamed), ([], lh.TIMEOUT, False))

    async def test_first_token_deadline_covers_send(self):
        """TLS 或代理卡在標頭之前：也要受首字期限約束，不是等 connect／read 逾時。"""

        async def hang(req):
            await asyncio.sleep(10)
            return httpx.Response(200, content=_sse())

        self.install(hang)
        t0 = time.monotonic()
        _, out = await _collect(self._stream(first_token_timeout=0.2))
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertEqual(out.kind, lh.TIMEOUT)

    async def test_first_token_deadline_covers_error_body(self):
        class Slow(httpx.AsyncByteStream):
            async def __aiter__(self):
                await asyncio.sleep(10)
                yield b"{}"

        self.install(lambda req: httpx.Response(503, stream=Slow()))
        t0 = time.monotonic()
        _, out = await _collect(self._stream(first_token_timeout=0.2))
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertEqual(out.kind, lh.OVERLOADED)
        self.assertEqual(out.status, 503)

    async def test_drains_after_done_so_connection_can_be_reused(self):
        """讀到 [DONE] 後要把結尾讀完：否則 h11 狀態不是 DONE，httpcore 直接關連線、不回池。"""
        consumed = []
        stream = _AsyncStream(
            _sse(_chunk(content="好"), _chunk(content="", finish="stop")),
            b"\n",
            on_consumed=lambda: consumed.append(True),
        )
        self.install(lambda req: httpx.Response(200, stream=stream))
        _, out = await _collect(self._stream())
        self.assertIsNone(out.kind)
        self.assertEqual(consumed, [True])

    async def test_config_errors_become_outcomes(self):
        """設定錯誤一律回帳號層級的 outcome、不往外拋，也不送出請求。"""
        cases = [
            ({"OPENAI_API_KEY": "\u201c" + FAKE_KEY + "\u201d"}, lh.AUTH),
            ({"OPENAI_API_KEY": FAKE_KEY + "\u200b"}, lh.AUTH),
            ({"OPENAI_BASE_URL": "api.openai.com"}, lh.CONFIG),
            ({"OPENAI_BASE_URL": "https://api.openai.com:abc"}, lh.CONFIG),
        ]
        for env, kind in cases:
            with self.subTest(env=env):
                self.install(lambda req: httpx.Response(200, content=_sse()))
                with mock.patch.dict(os.environ, env):
                    texts, out = await _collect(self._stream())
                self.assertEqual(out.kind, kind)
                self.assertIn(kind, lh.ACCOUNT_KINDS)
                self.assertEqual(self.requests, [])

    async def test_call_log_has_no_key_and_no_prompt(self):
        payload = _sse(_chunk(content="好"), _chunk(content="", finish="stop"), {"choices": [], "usage": USAGE})
        self.install(lambda req: httpx.Response(200, content=payload))
        with self.assertLogs("app.services.llm_http", "INFO") as logs:
            await _collect(lh.astream_chat(
                "gpt-6-luna", "機密提問內容", max_tokens=16, first_token_timeout=5, task="ask"))
        text = "\n".join(logs.output)
        self.assertIn("llm_call task=ask", text)
        self.assertIn("kind=ok", text)
        self.assertIn("miss=12", text)
        self.assertNotIn(FAKE_KEY, text)
        self.assertNotIn("機密提問內容", text)


class StaleLoopTests(_TransportMixin, unittest.TestCase):
    def tearDown(self):
        self.uninstall()

    def test_closed_loops_are_purged(self):
        """池裡的連線經 transport 強引用 loop，WeakKeyDictionary 自己回收不了。"""
        payload = _sse(_chunk(content="ok"), _chunk(content="", finish="stop"))
        self.install(lambda req: httpx.Response(200, content=payload))
        kept = []

        async def one():
            kept.append(asyncio.get_running_loop())  # 模擬「還被引用」的舊 loop
            await _collect(lh.astream_chat("gpt-6-luna", "q", max_tokens=16, first_token_timeout=5))

        with mock.patch.dict(os.environ, ENV):
            asyncio.run(one())
            asyncio.run(one())
        self.assertTrue(kept[0].is_closed())
        self.assertNotIn(kept[0], list(lh._ASYNC_CLIENTS.keys()))


class CompleteChatEdgeTests(_TransportMixin, unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, ENV)
        self._env.start()
        self.sleeps: list[float] = []

    def tearDown(self):
        self._env.stop()
        self.uninstall()

    def _call(self, **kw):
        kw.setdefault("max_tokens", 512)
        kw.setdefault("timeout", 30.0)
        kw.setdefault("sleep", self.sleeps.append)
        return lh.complete_chat("gpt-6-luna", "標註這篇", **kw)

    def test_connect_errors_are_retried_as_network(self):
        for exc in (httpx.ConnectError("refused"), httpx.ConnectTimeout("slow")):
            with self.subTest(exc=type(exc).__name__):
                self.sleeps.clear()

                def boom(req, e=exc):
                    raise e

                self.install(boom)
                res = self._call()
                self.assertIsNone(res.text)
                self.assertTrue(res.error.startswith("API[network]"), res.error)
                self.assertEqual(res.attempts, 3)
                self.assertEqual(len(self.sleeps), 2)

    def test_read_timeout_with_budget_left_is_network(self):
        """60 秒完全沉默但總期限還很充裕：是連線問題，要重試，不是「期限到了」。"""

        def silent(req):
            raise httpx.ReadTimeout("no bytes")

        self.install(silent)
        res = self._call(timeout=600)
        self.assertTrue(res.error.startswith("API[network]"), res.error)
        self.assertEqual(res.attempts, 3)

    def test_no_partial_success(self):
        """批次沒有部分成功：中途斷線、或沒有結束訊號，已收到的半段都不得當成功回傳。"""
        cases = [
            lambda: httpx.Response(200, stream=_SyncStream(
                _sse(_chunk(content='{"半'), done=False), httpx.ReadError("reset"))),
            lambda: httpx.Response(200, content=_sse(_chunk(content='{"半'), done=False)),
        ]
        for make in cases:
            with self.subTest():
                self.install(lambda req, m=make: m())
                res = self._call()
                self.assertIsNone(res.text)
                self.assertTrue(res.error.startswith("API[network]"), res.error)
                self.assertEqual(len(self.requests), 1, "已吐字不在傳輸層重試（審查中3）")

    def test_disconnect_after_finish_reason_is_success(self):
        self.install(lambda req: httpx.Response(200, stream=_SyncStream(
            _sse(_chunk(content="完整"), _chunk(content="", finish="stop"), done=False),
            httpx.RemoteProtocolError("incomplete chunked read"),
        )))
        res = self._call()
        self.assertEqual(res.text, "完整")
        self.assertEqual(res.attempts, 1)

    def test_refusal_is_content_filter_and_not_retried(self):
        payload = _sse({"model": "gpt-6-luna",
                        "choices": [{"index": 0, "delta": {"refusal": "I can't"}, "finish_reason": None}]})
        self.install(lambda req: httpx.Response(200, content=payload))
        res = self._call()
        self.assertIsNone(res.text)
        self.assertTrue(res.error.startswith("API[content_filter]"), res.error)
        self.assertEqual(len(self.requests), 1)

    def test_429_insufficient_quota_aborts_without_retry_but_rate_limit_retries(self):
        """同樣是 429：額度用完只打 1 次（帳號型、整批中止），限流照舊退避重試。"""
        for prov, env in (("openai", {}),
                          ("opencode_go", {"LLM_PROVIDER": "opencode_go", "OPENCODE_GO_API_KEY": FAKE_KEY,
                                           "OPENCODE_GO_BASE_URL": "https://go.example.test/v1"})):
            with self.subTest(provider=prov), mock.patch.dict(os.environ, env):
                self.install(lambda req: httpx.Response(429, json={"error": {
                    "message": "You exceeded your current quota", "code": "insufficient_quota"}}))
                res = self._call()
                self.assertEqual(res.kind, lh.QUOTA)
                self.assertEqual(len(self.requests), 1)

                self.install(lambda req: httpx.Response(429, json={"error": {"message": "Rate limit reached"}}))
                res = self._call()
                self.assertEqual(res.kind, lh.OVERLOADED)
                self.assertEqual(len(self.requests), 3)

    def test_unicode_line_separator_inside_content(self):
        payload = _sse(_chunk(content='{"s": "甲\u2028乙"}'), _chunk(content="", finish="stop"))
        self.install(lambda req: httpx.Response(200, content=payload))
        res = self._call()
        self.assertEqual(res.text, '{"s": "甲\u2028乙"}')

    def test_account_errors_single_request(self):
        for status in (401, 404):
            with self.subTest(status=status):
                self.install(lambda req, s=status: httpx.Response(s, json={"error": {"message": "x"}}))
                res = self._call()
                self.assertEqual(len(self.requests), 1)
                self.assertIn(res.kind, lh.ACCOUNT_KINDS)

    def test_config_errors_become_results(self):
        for env, prefix in (({"OPENAI_API_KEY": FAKE_KEY + "\u200b"}, "API[auth]"),
                            ({"OPENAI_BASE_URL": "api.openai.com"}, "API[config]")):
            with self.subTest(env=env):
                self.install(lambda req: httpx.Response(200, content=_sse()))
                with mock.patch.dict(os.environ, env):
                    res = self._call()
                self.assertTrue(res.error.startswith(prefix), res.error)
                self.assertEqual(self.requests, [])

    def test_retry_after_is_capped(self):
        ok = _sse(_chunk(content="好"), _chunk(content="", finish="stop"))
        seq = iter([httpx.Response(429, headers={"Retry-After": "3600"}), httpx.Response(200, content=ok)])
        self.install(lambda req: next(seq))
        res = self._call(timeout=7200)
        self.assertEqual(res.text, "好")
        self.assertEqual(self.sleeps, [60.0])

    def test_default_backoff_when_no_or_unparseable_retry_after(self):
        """沒有 Retry-After，或它是 HTTP-date 形式時：走 2／6 秒加抖動，不得拋例外或不睡就連打。"""
        for headers in ({}, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}):
            with self.subTest(headers=headers):
                self.sleeps.clear()
                self.install(lambda req, h=headers: httpx.Response(503, headers=h))
                res = self._call()
                self.assertEqual(res.attempts, 3)
                self.assertEqual(len(self.sleeps), 2)
                self.assertTrue(1.6 <= self.sleeps[0] <= 2.4, self.sleeps)
                self.assertTrue(4.8 <= self.sleeps[1] <= 7.2, self.sleeps)


class _Clock:
    """`llm_http.time` 的替身：伺服器每送一段只推進假時鐘，測試不必真的等。"""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s


class _ClockStream(httpx.SyncByteStream):
    """依序吐出 chunks，每吐一段把假時鐘推進 `step` 秒；例外物件就拋出。`consumed` 記吐了幾段。"""

    def __init__(self, clock, step, *chunks):
        self.clock, self.step, self.chunks = clock, step, chunks
        self.consumed = 0

    def __iter__(self):
        for c in self.chunks:
            if isinstance(c, BaseException):
                raise c
            self.consumed += 1
            yield c
            self.clock.now += self.step


class CompleteChatStreamedTests(_TransportMixin, unittest.TestCase):
    """審查中3、低2、低3：已吐字不在傳輸層重試；已吐字後到期＝截斷；期限逐 chunk 檢查。"""

    def setUp(self):
        self._env = mock.patch.dict(os.environ, ENV)
        self._env.start()
        self.sleeps: list[float] = []
        self.clock = _Clock()
        self._time = mock.patch.object(lh, "time", mock.Mock(monotonic=self.clock.monotonic, sleep=self.clock.sleep))
        self._time.start()

    def tearDown(self):
        self._time.stop()
        self._env.stop()
        self.uninstall()

    def _call(self, **kw):
        kw.setdefault("max_tokens", 512)
        kw.setdefault("timeout", 30.0)
        kw.setdefault("sleep", self.sleeps.append)
        return lh.complete_chat("gpt-6-luna", "標註這篇", **kw)

    def test_failures_after_text_are_not_retried(self):
        """中3：每一種「吐了字才出事」都只打 1 次、照 kind 回傳，且 outcome.streamed 為真。"""
        text = _sse(_chunk(content='{"summary": "半'), done=False)
        cases = {
            "error_object": (lambda: httpx.Response(200, content=text + _sse({"error": {"message": "server error"}},
                                                                             done=False)), "API[overloaded]"),
            "read_error": (lambda: httpx.Response(200, stream=_SyncStream(text, httpx.ReadError("reset"))),
                           "API[network]"),
            "no_done": (lambda: httpx.Response(200, content=text), "API[network]"),
        }
        for name, (make, prefix) in cases.items():
            with self.subTest(case=name):
                self.sleeps.clear()
                self.install(lambda req, m=make: m())
                res = self._call()
                self.assertTrue(res.error.startswith(prefix), res.error)
                self.assertEqual(len(self.requests), 1, "已吐字＝已計費，不得在傳輸層重打")
                self.assertEqual(res.attempts, 1)
                self.assertEqual(self.sleeps, [])
                self.assertTrue(res.outcome.streamed)

    def test_same_failures_before_text_are_still_retried(self):
        """對照組：還沒吐字的暫時性失敗照舊重試 3 次（不能因為修中3 把重試整個拿掉）。"""
        cases = {
            "error_object": lambda: httpx.Response(200, content=_sse({"error": {"message": "server error"}},
                                                                     done=False)),
            "read_error": lambda: httpx.Response(200, stream=_SyncStream(httpx.ReadError("reset"))),
        }
        for name, make in cases.items():
            with self.subTest(case=name):
                self.install(lambda req, m=make: m())
                res = self._call()
                self.assertEqual(len(self.requests), 3, name)
                self.assertFalse(res.outcome.streamed)

    def test_deadline_after_text_is_timeout_streamed(self):
        """已吐字後才到期 → timeout_streamed（期限型截斷：可重放、計入斷路器），不是 truncated 也不是 timeout；
        細節說總期限而不是 max_tokens。"""
        stream = _ClockStream(self.clock, 4.0, _sse(_chunk(content="長輸出"), done=False),
                              *[_sse(_chunk(content="。"), done=False)] * 20)
        self.install(lambda req: httpx.Response(200, stream=stream))
        res = self._call(timeout=10.0)
        self.assertIsNone(res.text)
        self.assertEqual(res.kind, lh.TIMEOUT_STREAMED)
        self.assertTrue(res.error.startswith("API[timeout_streamed]"), res.error)
        self.assertIn("總期限", res.error)
        self.assertNotIn("max_tokens", res.error)
        self.assertTrue(res.outcome.streamed)
        self.assertEqual(len(self.requests), 1)

    def test_read_timeout_after_text(self):
        """已吐字後 httpx 讀取逾時——期限到了是 timeout_streamed；期限還早是 network（不重試）。"""
        for budget, kind in ((5.0, lh.TIMEOUT_STREAMED), (600.0, lh.NETWORK)):
            with self.subTest(budget=budget):
                stream = _ClockStream(self.clock, 10.0, _sse(_chunk(content="半"), done=False),
                                      httpx.ReadTimeout("silent"))
                self.install(lambda req, st=stream: httpx.Response(200, stream=st))
                res = self._call(timeout=budget)
                self.assertEqual(res.kind, kind, res.error)
                self.assertEqual(len(self.requests), 1)

    def test_deadline_before_text_is_timeout(self):
        """沒吐字就到期仍是 timeout（計入斷路器）：只有已吐字才改判截斷。"""
        stream = _ClockStream(self.clock, 4.0, *[b": keep-alive\n\n"] * 20)
        self.install(lambda req: httpx.Response(200, stream=stream))
        res = self._call(timeout=10.0)
        self.assertEqual(res.kind, lh.TIMEOUT, res.error)

    def test_read_timeout_past_deadline_is_timeout_not_network(self):
        """期限已到的 httpx 讀取逾時（送出時或串流中、還沒吐字）是 TIMEOUT：不重試、不歸 NETWORK。"""

        def at_send(req):
            self.clock.now += 100.0
            raise httpx.ReadTimeout("no bytes")

        cases = {
            "send": at_send,
            "stream": lambda req: httpx.Response(200, stream=_ClockStream(
                self.clock, 100.0, b": keep-alive\n\n", httpx.ReadTimeout("silent"))),
        }
        for name, handler in cases.items():
            with self.subTest(case=name):
                self.install(handler)
                res = self._call(timeout=30.0)
                self.assertEqual(res.kind, lh.TIMEOUT, res.error)
                self.assertEqual(res.attempts, 1)

    def test_deadline_checked_per_chunk_not_per_line(self):
        """低3：伺服器持續送沒有換行的位元組，一行永遠湊不滿——期限仍要在下一個 chunk 生效。"""
        stream = _ClockStream(self.clock, 1.0, b'data: {"choices": [{"delta": {"content": "', *[b"x" * 10] * 200)
        self.install(lambda req: httpx.Response(200, stream=stream))
        res = self._call(timeout=5.0)
        self.assertEqual(res.kind, lh.TIMEOUT, res.error)
        self.assertLessEqual(stream.consumed, 8, "到期後不得再讀")


# ── 依賴方向與測試防線 ───────────────────────────────────────────────────────
class LeafModuleTests(unittest.TestCase):
    def test_imports_only_stdlib_and_httpx(self):
        """葉模組：不得 import app.*／web.*／scripts.*，唯一例外是同為葉模組的 llm_models。

        `query_planner.py` 開頭的依賴約束與 `retrieval_pipeline`↔`answer` 的刻意循環都經過
        llm 層；讓這裡往回 import 任何專案模組，就可能在 import 期形成新的循環。llm_models
        本身只 import 標準函式庫（tests/test_llm_models.py 釘住），所以不會把循環帶進來。
        """
        tree = ast.parse((REPO_ROOT / "app" / "services" / "llm_http.py").read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    roots.add("app")  # 相對 import 必然是專案內模組
                elif node.module == "app.services.llm_models":
                    continue
                elif node.module:
                    roots.add(node.module.split(".")[0])
        project = {"app", "web", "scripts", "eval", "tests"}
        self.assertEqual(roots & project, set())
        third_party = roots - set(sys.stdlib_module_names) - {"__future__"}
        self.assertEqual(third_party, {"httpx"})


class ConftestGuardTests(unittest.TestCase):
    """conftest 以**賦值**（不是 setdefault）佔住金鑰與端點。

    repo 根就是部署目錄：`web/server.py`、`web/deps.py` 在 import 期把真的 `.env` 灌進
    os.environ，而 `load_env_file` 只補「還不存在」的鍵。先佔位，真金鑰就進不來。
    """

    def test_key_and_endpoint_are_neutralized(self):
        """每個 provider 的金鑰都是空的、端點都不可達（清單直接取 llm_models，新增 provider 漏改 conftest 會紅）。"""
        for prov in lm.PROVIDERS:
            key, base = lm.PROVIDER_KEY_ENV[prov], lm.ENDPOINT_ENV[prov]
            with self.subTest(prov=prov):
                self.assertEqual(os.environ.get(key), "")
                self.assertEqual(os.environ.get(base), "http://127.0.0.1:9")
        for knob in (*lm.DECLARED_MODELS_ENV.values(), lm.AZURE_API_VERSION_ENV, lm.DEFAULT_MODEL_ENV,
                     lm.AZURE_REASONING_ENV, lm.COMPAT_REASONING_ENV):
            self.assertEqual(os.environ.get(knob), "", knob)

    def test_real_env_file_cannot_override(self):
        from app.env_loader import load_env_file

        # 包在 patch.dict 裡：萬一中和機制退化，被載入的假金鑰與官方端點不會外溢到其他測試
        with mock.patch.dict(os.environ), tempfile.TemporaryDirectory() as d:
            # 檔名刻意不叫 `.env`：tests/test_env_loading.py 的 AST 守門依檔名判定寫入目標
            probe = Path(d) / "probe.env"
            probe.write_text(
                "OPENAI_API_KEY=fixed-test-secret-leaked0\n"
                "OPENAI_BASE_URL=https://api.openai.com\n",
                encoding="utf-8",
            )
            load_env_file(probe)
            self.assertEqual(os.environ.get("OPENAI_API_KEY"), "")
            self.assertEqual(os.environ.get("OPENAI_BASE_URL"), "http://127.0.0.1:9")

    def test_conftest_assigns_rather_than_setdefault(self):
        """靜態守門：CI 的 runner 環境裡本來就沒有金鑰，改回 setdefault 時上面兩條照樣綠。

        賦值與 setdefault 的差別只在「執行者的環境裡已經有真金鑰」（shell 已 export、或先
        載入過部署環境檔）——那正是要防的情況，所以直接釘住寫法。
        """
        tree = ast.parse((REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
        assigned = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Attribute)
                        and target.value.attr == "environ"
                        and isinstance(target.slice, ast.Constant)
                    ):
                        assigned.add(target.slice.value)
        self.assertLessEqual(
            {*lm.PROVIDER_KEY_ENV.values(), *lm.ENDPOINT_ENV.values(), *lm.DECLARED_MODELS_ENV.values(),
             lm.AZURE_API_VERSION_ENV, lm.DEFAULT_MODEL_ENV, lm.AZURE_REASONING_ENV, lm.COMPAT_REASONING_ENV},
            assigned,
        )


if __name__ == "__main__":
    unittest.main()
