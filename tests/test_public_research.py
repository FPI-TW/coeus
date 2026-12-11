"""外資公開研報下載：來源解析、NAS 檔名、下載去重、健康度、排程、本機 UI（全程 MockTransport，不連網）。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
import unittest.mock as mock
from datetime import date, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.filename import parse_filename  # noqa: E402
from scripts._public_research import (  # noqa: E402
    SOURCES,
    Candidate,
    HttpClient,
    _gs_guess_pdf,
    _published_date_from_html,
    discover_bofa_institute,
    discover_dir,
    discover_goldman_sachs,
    discover_nomura_holdings,
    download_candidates,
    filter_by_report_date,
    nas_filename,
    resolve_goldman_sachs_pdf,
)
from scripts._public_research_state import (  # noqa: E402
    BROKEN_AFTER,
    ScheduleSettings,
    SourceHealth,
    StateStore,
    incremental_since,
)
from scripts.download_public_research import main as cli_main  # noqa: E402

GS_FEED = [
    {
        "slug": "/insights/top-of-mind/sample-report",
        "title": "Sample Top of Mind",
        "path": "/insights/top-of-mind/sample-report",
        "cmsPageProps": {
            "publishDate": "2026-03-10T00:00:00",
            "contentType": [{"id": "gscom:content-type/report", "title": "Report"}],
            "pageType": "article",
        },
    },
    {
        "slug": "/insights/articles/not-a-report",
        "title": "Blog",
        "path": "/insights/articles/not-a-report",
        "cmsPageProps": {
            "publishDate": "2026-01-01T00:00:00",
            "contentType": [{"id": "gscom:content-type/article", "title": "Article"}],
            "pageType": "article",
        },
    },
    {
        "slug": "/insights/goldman-sachs-research/copper-is-the-new-oil",
        "title": "Copper is the New Oil",
        "path": "/insights/goldman-sachs-research/copper-is-the-new-oil",
        "cmsPageProps": {
            "publishDate": "2022-05-04T00:00:00",
            "contentType": [{"id": "gscom:content-type/report", "title": "Report"}],
        },
    },
]

DIR_LISTING = """
<html><body>
<a href="/report/research/capital-mkt/asset/20261210_026245.html">asset</a>
<a href="/report/research/economics/china/20261208_026239.html">china</a>
<a href="/report/research/capital-mkt/index.html">index</a>
</body></html>
"""

NOMURA_NEWS = """
<html><body>
<a href="/en/news/nr/nsc20261210/main/0/link/20261210_nsc.pdf">Press release Dec 10</a>
<a href="/en/news/nr/nsc20261204/main/0/link/20261204_nsc.pdf">Press release Dec 4</a>
</body></html>
"""

PDF_BYTES = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def _client(handler) -> HttpClient:
    # 正式的 HttpClient 會跟隨轉址；測試用的 Client 也要一致。
    return HttpClient(delay=0, client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))


class GoldmanSachsTests(unittest.TestCase):
    def test_discover_filters_report_content_type(self):
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/feeds/insights.json"):
                return httpx.Response(200, json=GS_FEED)
            return httpx.Response(404)

        with _client(handler) as http:
            found = discover_goldman_sachs(http)
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0].source, "goldman_sachs")
        self.assertEqual(found[0].report_date, "2026-03-10")
        self.assertIn("top-of-mind/sample-report", found[0].article_url)
        self.assertEqual(
            _gs_guess_pdf("/insights/goldman-sachs-research/copper-is-the-new-oil"),
            "https://www.goldmansachs.com/pdfs/insights/pages/gs-research/copper-is-the-new-oil/report.pdf",
        )

    def test_resolve_falls_back_to_article_html(self):
        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            # 猜測路徑全部不是真 PDF
            if path.endswith(".pdf"):
                return httpx.Response(404, content=b"missing")
            if "sample-report" in path:
                return httpx.Response(
                    200,
                    text='<a href="/pdfs/insights/top-of-mind/sample-report/report.pdf">Download</a>',
                )
            return httpx.Response(404)

        c = Candidate(
            source="goldman_sachs",
            title="Sample",
            article_url="https://www.goldmansachs.com/insights/top-of-mind/sample-report",
            pdf_url="https://www.goldmansachs.com/pdfs/insights/pages/top-of-mind/sample-report/report.pdf",
        )
        with _client(handler) as http:
            url = resolve_goldman_sachs_pdf(http, c)
        # 文章頁給的連結在 probe 失敗後仍會回傳第一個 .pdf href
        self.assertTrue(url.endswith("/pdfs/insights/top-of-mind/sample-report/report.pdf"))

    def test_discover_orders_newest_first(self):
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=GS_FEED)

        with _client(handler) as http:
            found = discover_goldman_sachs(http, limit=2)
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0].report_date, "2026-03-10")
        self.assertEqual(found[1].report_date, "2022-05-04")


class DirTests(unittest.TestCase):
    def test_discover_builds_sibling_pdf(self):
        def handler(req: httpx.Request) -> httpx.Response:
            if "/report/" in req.url.path:
                return httpx.Response(200, text=DIR_LISTING)
            return httpx.Response(404)

        with _client(handler) as http:
            found = discover_dir(http, limit=10)
        # 多個 listing 會重複同一批連結，discover 以 path 去重
        paths = {c.article_url for c in found}
        self.assertIn(
            "https://www.dir.co.jp/report/research/capital-mkt/asset/20261210_026245.html",
            paths,
        )
        asset = next(c for c in found if "026245" in c.article_url)
        self.assertEqual(
            asset.pdf_url,
            "https://www.dir.co.jp/report/research/capital-mkt/asset/20261210_026245.pdf",
        )
        self.assertEqual(asset.report_date, "2026-12-10")
        self.assertEqual(asset.source, "dir")


class NomuraTests(unittest.TestCase):
    def test_discover_news_pdfs(self):
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=NOMURA_NEWS)

        with _client(handler) as http:
            found = discover_nomura_holdings(http)
        self.assertEqual(len(found), 2)
        self.assertTrue(found[0].pdf_url.endswith(".pdf"))
        self.assertIn("Press release", found[0].title)


class UbsBrowserParseTests(unittest.TestCase):
    def test_discover_ubs_with_fake_browser_extracts_pdfs(self):
        from scripts._public_research import discover_ubs

        class FakeBrowser:
            def get_text(self, url: str, *, settle_ms: int = 0) -> str:
                if "wealth-reports" in url:
                    return (
                        '<a href="/global/en/wealthmanagement/insights/'
                        'global-real-estate-bubble-index.html">GREBI</a>'
                    )
                if "bubble-index" in url:
                    return (
                        "<title>UBS Global Real Estate Bubble Index 2026 | UBS</title>"
                        '<a href="/path/to/ubs-grebi-en-2026.pdf">Get your copy</a>'
                    )
                return "<html></html>"

        http = HttpClient(
            delay=0,
            client=httpx.Client(
                transport=httpx.MockTransport(lambda req: httpx.Response(403, text="denied"))
            ),
        )
        http.browser = FakeBrowser()  # type: ignore[assignment]
        found = discover_ubs(http, limit=5)
        self.assertTrue(found)
        self.assertTrue(all(c.needs_browser for c in found))
        self.assertTrue(any(c.pdf_url and c.pdf_url.endswith(".pdf") for c in found))


def _pdf_handler(body: bytes = PDF_BYTES):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith(".pdf"):
            return httpx.Response(200, content=body, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    return handler


def _dir_candidate(n: int, *, title: str = "測試報告", day: str = "2026-01-01") -> Candidate:
    return Candidate(
        source="dir",
        title=title,
        article_url=f"https://www.dir.co.jp/report/research/x/20260101_{n}.html",
        pdf_url=f"https://www.dir.co.jp/report/research/x/20260101_{n}.pdf",
        report_date=day,
    )


class ListingParseTests(unittest.TestCase):
    def test_dir_title_from_nested_markup(self):
        listing = (
            '<a class="c-newsList-link" href="/report/research/policy-analysis/x/20261211_026248.html">'
            '<p class="title">介護保険の2割負担拡大</p><p class="text">副題</p>'
            '<div><p class="date">2026年12月11日</p></div></a>'
        )
        with _client(lambda req: httpx.Response(200, text=listing)) as http:
            found = discover_dir(http, limit=1)
        self.assertEqual(found[0].title, "介護保険の2割負担拡大")
        self.assertEqual(found[0].report_date, "2026-12-11")

    def test_nomura_am_unescapes_title_and_reads_stem_date(self):
        from scripts._public_research import discover_nomura_am

        page = (
            '<a href="/latest-news/pdf/japan_insights_market_strategy261120_02.pdf">'
            'Japan Insights: Strength Amid a &quot;Reverse Trump Trade&quot;</a>'
            '<a href="/latest-news/pdf/japan_insights_market_strategy20261106.pdf">Changing Rate Dynamics</a>'
        )
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.host == "www.nomura-am.co.jp":
                return httpx.Response(301, headers={"location": "https://global.nomura-am.co.jp/"})
            return httpx.Response(200, text=page)

        with _client(handler) as http:
            found = discover_nomura_am(http)
        self.assertEqual(found[0].title, 'Japan Insights: Strength Amid a "Reverse Trump Trade"')
        self.assertTrue(found[0].pdf_url.startswith("https://global.nomura-am.co.jp/latest-news/pdf/"))
        self.assertEqual(found[0].report_date, "2026-11-20")
        self.assertEqual(found[1].report_date, "2026-11-06")


class NasFilenameTests(unittest.TestCase):
    """檔名必須讓既有入庫（parse_filename）解出正確的機構與日期。"""

    SHA = "ab" * 32

    def _check(self, c: Candidate, *, expect_date: str | None) -> str:
        name = nas_filename(c, c.pdf_url or c.article_url, sha256=self.SHA)
        meta = parse_filename(name)
        self.assertEqual(meta.source, SOURCES[c.source]["code"], name)
        self.assertEqual(meta.report_date.isoformat() if meta.report_date else None, expect_date, name)
        self.assertFalse(meta.is_admin, name)
        self.assertTrue(name.endswith(".pdf"))
        return name

    def test_every_source_maps_to_profile_code(self):
        for sid in SOURCES:
            c = Candidate(sid, "Global Outlook", "https://x/a", pdf_url="https://x/a.pdf", report_date="2026-12-10")
            name = self._check(c, expect_date="2026-12-10")
            self.assertTrue(name.startswith("20261210_"), name)

    def test_profile_codes_have_display_names(self):
        from app.services.filename import source_display

        for sid, meta in SOURCES.items():
            self.assertIsNotNone(source_display(str(meta["code"])), sid)

    def test_undated_has_no_date(self):
        c = Candidate("morgan_stanley", "Asia Capex", "https://x/a", pdf_url="https://x/a.pdf")
        self._check(c, expect_date=None)

    def test_approx_date_not_written(self):
        c = Candidate(
            "bofa_institute", "Consumer Checkpoint", "https://x/a",
            pdf_url="https://x/a.pdf", report_date="2026-11-01", date_approx=True,
        )
        name = self._check(c, expect_date=None)
        self.assertNotIn("20261101", name)

    def test_title_with_other_broker_token_falls_back(self):
        # 標題裡的 "MS" 會被當成摩根士丹利（名單第一個）；應改用去掉干擾字的版本。
        c = Candidate("nomura_am", "EM vs MS index view", "https://x/a", pdf_url="https://x/a.pdf",
                      report_date="2026-12-01")
        name = self._check(c, expect_date="2026-12-01")
        self.assertIn("NMR", name)

    def test_title_with_admin_keyword_falls_back(self):
        c = Candidate("dir", "Webcast replay", "https://x/a", pdf_url="https://x/20261201_1.pdf",
                      report_date="2026-12-01")
        self._check(c, expect_date="2026-12-01")

    def test_title_digits_do_not_create_dates(self):
        c = Candidate("citi", "Outlook 2027-01-15 edition", "https://x/a", pdf_url="https://x/a.pdf")
        self._check(c, expect_date=None)

    def test_windows_unsafe_characters_removed(self):
        c = Candidate("goldman_sachs", 'A/B: "why?" <now>|', "https://x/a", pdf_url="https://x/a.pdf",
                      report_date="2026-03-10")
        name = self._check(c, expect_date="2026-03-10")
        for ch in '/:"?<>|\\':
            self.assertNotIn(ch, name)


class DateParsingTests(unittest.TestCase):
    def test_published_date_prefers_meta_over_first_iso(self):
        html = (
            "<html><head><meta property=\"article:published_time\" content=\"2026-11-20T08:00:00Z\"></head>"
            "<body>© 2019-01-01 footer</body></html>"
        )
        self.assertEqual(_published_date_from_html(html), "2026-11-20")
        self.assertEqual(_published_date_from_html('{"datePublished": "2026-10-02"}'), "2026-10-02")
        self.assertIsNone(_published_date_from_html("<p>2019-01-01</p>"))

    def test_bofa_marks_month_slug_as_approx(self):
        listing = '<a href="/economic-insights/consumer-checkpoint-november-2026.html">x</a>'
        article = '<title>Consumer Checkpoint | BofA</title><a href="/content/dam/x/cc-nov.pdf">PDF</a>'

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("economic-insights.html") or req.url.path.endswith("daily-insights.html"):
                return httpx.Response(200, text=listing)
            return httpx.Response(200, text=article)

        with _client(handler) as http:
            found = discover_bofa_institute(http, limit=1)
        self.assertEqual(found[0].report_date, "2026-11-01")
        self.assertTrue(found[0].date_approx)

    def test_bofa_uses_page_date_when_present(self):
        listing = '<a href="/economic-insights/consumer-checkpoint-november-2026.html">x</a>'
        article = (
            '<meta name="datePublished" content="2026-12-09"><title>CC</title>'
            '<a href="/content/dam/x/cc-nov.pdf">PDF</a>'
        )

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("insights.html"):
                return httpx.Response(200, text=listing)
            return httpx.Response(200, text=article)

        with _client(handler) as http:
            found = discover_bofa_institute(http, limit=1)
        self.assertEqual(found[0].report_date, "2026-12-09")
        self.assertFalse(found[0].date_approx)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.out = root / "nas"
        self.out.mkdir()
        self.state_dir = root / "state"

    def tearDown(self):
        self._tmp.cleanup()

    def store(self) -> StateStore:
        return StateStore(self.state_dir)

    def test_lands_pdf_only_and_skips_second_time(self):
        c = _dir_candidate(1)
        with _client(_pdf_handler()) as http:
            r1 = download_candidates(http, [c], self.out, store=self.store())
            r2 = download_candidates(http, [c], self.out, store=self.store())
        self.assertEqual((r1.landed, r1.failed), (1, 0))
        self.assertEqual(r2.skipped, 1)
        files = [p for p in self.out.rglob("*") if p.is_file()]
        self.assertEqual(len(files), 1, files)  # 沒有側檔、沒有狀態檔、沒有 .part
        meta = parse_filename(files[0].name)
        self.assertEqual((meta.source, meta.report_date), ("daiwa", date(2026, 1, 1)))
        self.assertFalse((self.out / ".download_state.json").exists())

    def test_state_written_per_file_so_interrupted_run_does_not_duplicate(self):
        cands = [_dir_candidate(1), _dir_candidate(2, title="第二篇")]
        bodies = {1: PDF_BYTES, 2: PDF_BYTES + b"% second\n"}

        def handler(req: httpx.Request) -> httpx.Response:
            n = 1 if req.url.path.endswith("_1.pdf") else 2
            return httpx.Response(200, content=bodies[n], headers={"content-type": "application/pdf"})

        calls = {"n": 0}

        def cancel_after_first() -> bool:
            calls["n"] += 1
            return calls["n"] > 1  # 第一篇做完就「中斷」

        with _client(handler) as http:
            r1 = download_candidates(http, cands, self.out, store=self.store(), cancel=cancel_after_first)
            self.assertTrue(r1.cancelled)
            self.assertEqual(r1.landed, 1)
            r2 = download_candidates(http, cands, self.out, store=self.store())
        self.assertEqual((r2.skipped, r2.landed), (1, 1))
        pdfs = sorted(p.name for p in self.out.rglob("*.pdf"))
        self.assertEqual(len(pdfs), 2, pdfs)

    def test_same_content_under_new_url_is_not_written_twice(self):
        a, b = _dir_candidate(1), _dir_candidate(9, title="換了網址")
        with _client(_pdf_handler()) as http:
            download_candidates(http, [a], self.out, store=self.store())
            r = download_candidates(http, [b], self.out, store=self.store())
        self.assertEqual((r.duplicates, r.landed), (1, 0))
        self.assertEqual(len(list(self.out.rglob("*.pdf"))), 1)
        self.assertTrue(self.store().is_done(b.key))

    def test_rejects_html_even_if_content_type_says_pdf(self):
        c = Candidate("nomura_am", "broken", "https://example.com/", pdf_url="https://example.com/x.pdf")
        with _client(_pdf_handler(b"<html>error</html>")) as http:
            r = download_candidates(http, [c], self.out, store=self.store())
        self.assertEqual(r.failed, 1)
        self.assertEqual(list(self.out.rglob("*.pdf")), [])
        self.assertEqual(self.store().entry(c.key)["error"], "not-pdf")

    def test_size_cap_aborts_download(self):
        with _client(_pdf_handler(PDF_BYTES * 10)) as http:
            with self.assertRaises(ValueError):
                http.get_bytes("https://x/a.pdf", max_bytes=len(PDF_BYTES) * 2)

    def test_name_collision_with_different_content_gets_suffix(self):
        a = _dir_candidate(1, title="同名")
        b = _dir_candidate(2, title="同名")

        def handler(req: httpx.Request) -> httpx.Response:
            body = PDF_BYTES if req.url.path.endswith("_1.pdf") else PDF_BYTES + b"% other\n"
            return httpx.Response(200, content=body)

        with _client(handler) as http:
            download_candidates(http, [a, b], self.out, store=self.store())
        names = sorted(p.name for p in self.out.rglob("*.pdf"))
        self.assertEqual(len(names), 2, names)
        for name in names:
            self.assertEqual(parse_filename(name).source, "daiwa")

    def test_legacy_state_in_out_dir_is_picked_up(self):
        c = _dir_candidate(1)
        (self.out / ".download_state.json").write_text(
            json.dumps({c.key: {"status": "ok", "path": "dir/x.pdf", "sha256": "0" * 64}}), encoding="utf-8",
        )
        st = StateStore(self.state_dir, legacy_out_dir=self.out)
        self.assertTrue(st.is_done(c.key))


class DateFilterTests(unittest.TestCase):
    def test_filter_by_report_date_inclusive(self):
        cands = [
            Candidate("dir", "a", "https://x/a", report_date="2026-08-05"),
            Candidate("dir", "b", "https://x/b", report_date="2026-08-06"),
            Candidate("dir", "c", "https://x/c", report_date="2026-12-01"),
            Candidate("dir", "d", "https://x/d", report_date=None),
            Candidate("dir", "e", "https://x/e", report_date="2027-01-01"),
        ]
        kept, undated, oor = filter_by_report_date(cands, since="2026-08-06", until="2026-12-31")
        self.assertEqual([c.title for c in kept], ["b", "c"])
        self.assertEqual(undated, 1)
        self.assertEqual(oor, 2)
        kept2, _, _ = filter_by_report_date(cands, since="2026-08-06", keep_undated=True)
        self.assertIn("d", [c.title for c in kept2])

    def test_approx_month_overlaps_window(self):
        c = Candidate("bofa_institute", "nov", "https://x/n", report_date="2026-11-01", date_approx=True)
        kept, _, _ = filter_by_report_date([c], since="2026-11-15")
        self.assertEqual(len(kept), 1)
        kept, _, oor = filter_by_report_date([c], since="2026-12-01")
        self.assertEqual((len(kept), oor), (0, 1))

    def test_run_download_applies_since_before_limit(self):
        from scripts._public_research import FetchResult, RunOptions, run_download

        cands = [
            Candidate("dir", "old", "https://x/old", pdf_url="https://x/old.pdf", report_date="2026-07-01"),
            Candidate("dir", "new", "https://x/new", pdf_url="https://x/new.pdf", report_date="2026-09-01"),
        ]
        fake = {**SOURCES["dir"], "discover": lambda http, *, limit=None: list(cands)}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nas"
            out.mkdir()
            logs: list[str] = []
            with mock.patch.dict("scripts._public_research.SOURCES", {"dir": fake}), mock.patch(
                "scripts._public_research.download_candidates", return_value=FetchResult(landed=1),
            ) as dl:
                summary = run_download(
                    RunOptions(sources=["dir"], out_dir=out, state_dir=Path(tmp) / "s", limit=10,
                               since="2026-08-06"),
                    log=logs.append,
                )
        self.assertEqual((summary.rc, summary.landed), (0, 1))
        self.assertEqual([c.title for c in dl.call_args.args[1]], ["new"])
        self.assertTrue(any("日期篩選後 1 篇" in line for line in logs))

    def test_run_download_refuses_missing_out_dir(self):
        from scripts._public_research import RunOptions, run_download

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_download(
                RunOptions(sources=["dir"], out_dir=Path(tmp) / "not-mounted", state_dir=Path(tmp) / "s"),
                log=lambda _l: None,
            )
        self.assertEqual(summary.rc, 2)
        self.assertIn("不存在", summary.errors[0])


class HealthAndScheduleTests(unittest.TestCase):
    def test_health_status_transitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = StateStore(Path(tmp))
            self.assertEqual(st.health_of("dir").status, "never")
            st.record_source_run("dir", ok=True, found=5)
            self.assertEqual(st.health_of("dir").status, "ok")
            for _ in range(BROKEN_AFTER - 1):
                st.record_source_run("dir", ok=False, error="boom")
            self.assertEqual(st.health_of("dir").status, "warn")
            st.record_source_run("dir", ok=False, error="boom")
            again = StateStore(Path(tmp))  # 寫進檔案
            self.assertEqual(again.health_of("dir").status, "broken")
            self.assertEqual(again.health_of("dir").last_error, "boom")

    def test_incremental_since(self):
        today = date(2026, 12, 11)
        self.assertEqual(incremental_since(SourceHealth(), today=today, lookback_days=14), "2026-11-27")
        h = SourceHealth(last_success_at="2026-12-10T00:30:00+00:00")
        self.assertEqual(incremental_since(h, today=today, lookback_days=14), "2026-12-07")

    def test_due_slot_and_next_run(self):
        s = ScheduleSettings(enabled=True, time="07:30", sources=["dir"])
        now = datetime(2026, 12, 11, 9, 0)
        self.assertEqual(s.due_slot(now), datetime(2026, 12, 11, 7, 30))  # 早上開工具：補跑今天這輪
        s.last_run_at = "2026-12-11T07:31:00"
        self.assertIsNone(s.due_slot(now))
        self.assertEqual(s.next_run(now), datetime(2026, 12, 12, 7, 30))
        early = datetime(2026, 12, 12, 6, 0)
        self.assertIsNone(s.due_slot(early))  # 昨天那輪已跑
        self.assertEqual(s.next_run(early), datetime(2026, 12, 12, 7, 30))
        self.assertIsNone(ScheduleSettings(enabled=False, sources=["dir"]).due_slot(now))
        fresh = ScheduleSettings(enabled=True, time="07:30", sources=["dir"], active_since="2026-12-11T08:00:00")
        self.assertIsNone(fresh.due_slot(now))  # 剛設定好：今天已過的時刻不補跑
        self.assertEqual(fresh.next_run(now), datetime(2026, 12, 12, 7, 30))

    def test_run_incremental_only_downloads_new(self):
        from scripts._public_research import run_incremental

        cands = [_dir_candidate(1), _dir_candidate(2, title="b"), Candidate(
            "dir", "undated", "https://x/u.html", pdf_url="https://www.dir.co.jp/u.pdf")]
        fake = {**SOURCES["dir"], "discover": lambda http, *, limit=None: list(cands)}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nas"
            out.mkdir()
            sd = Path(tmp) / "state"
            st = StateStore(sd)
            st.record(cands[0].key, {"status": "ok", "path": "dir/a.pdf", "sha256": "1" * 64})
            with mock.patch.dict("scripts._public_research.SOURCES", {"dir": fake}), mock.patch(
                "scripts._public_research.HttpClient",
                lambda **kw: HttpClient(delay=0, client=httpx.Client(transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, content=PDF_BYTES + req.url.path.encode())))),
            ):
                summary = run_incremental(["dir"], out_dir=out, state_dir=sd, today=date(2026, 1, 3),
                                          log=lambda _l: None)
            self.assertEqual(summary.landed, 2)  # 第 2 篇＋無日期那篇；第 1 篇已下載過
            self.assertEqual(summary.skipped, 1)
            health = StateStore(sd).health_of("dir")
            self.assertEqual(health.status, "ok")
            self.assertEqual(health.last_found, 3)


class CliTests(unittest.TestCase):
    def test_list_sources(self):
        self.assertEqual(cli_main(["--list-sources"]), 0)

    def test_missing_source(self):
        self.assertEqual(cli_main([]), 2)

    def test_headed_requires_browser(self):
        self.assertEqual(cli_main(["--headed", "--source", "dir", "--limit", "1", "--dry-run"]), 2)

    def test_bad_since(self):
        self.assertEqual(cli_main(["--source", "dir", "--since", "08/06", "--dry-run"]), 2)

    def test_incremental_rejects_browser(self):
        self.assertEqual(cli_main(["--incremental", "--source", "dir", "--browser"]), 2)


class UiApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from scripts.public_research_ui import create_app

        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.out = root / "nas"
        self.out.mkdir()
        self.state_dir = root / "state"
        self.app = create_app(out_dir=self.out, state_dir=self.state_dir, scheduler=False)
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8101")

    def tearDown(self):
        self.client.close()
        self._tmp.cleanup()

    def wait_idle(self) -> dict:
        for _ in range(100):
            st = self.client.get("/api/status").json()
            if not st["job"]["running"]:
                return st
            time.sleep(0.03)
        self.fail("工作沒有結束")

    def test_index_and_meta(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("外資公開研究下載", r.text)
        self.assertNotIn("fonts.googleapis.com", r.text)
        body = self.client.get("/api/meta").json()
        self.assertEqual(body["out_dir"], str(self.out.resolve()))
        self.assertIsNone(body["out_dir_problem"])
        self.assertEqual({s["id"] for s in body["sources"]}, set(SOURCES))

    def test_rejects_foreign_host_and_cross_site_post(self):
        r = self.client.get("/api/meta", headers={"host": "evil.example:8101"})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/cancel", headers={"origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/cancel", headers={"origin": "http://localhost:8101"})
        self.assertEqual(r.status_code, 200)

    def test_request_cannot_change_out_dir(self):
        r = self.client.post("/api/discover", json={"sources": ["dir"], "out_dir": "/tmp/elsewhere"})
        self.assertEqual(r.status_code, 422)  # 欄位不存在就拒絕

    def test_discover_preview_then_download_selected(self):
        cands = [_dir_candidate(1, title="甲"), _dir_candidate(2, title="乙")]
        fake = {**SOURCES["dir"], "discover": lambda http, *, limit=None: list(cands)}

        def make_client(**kw):
            return HttpClient(delay=0, client=httpx.Client(transport=httpx.MockTransport(_pdf_handler())))

        with mock.patch.dict("scripts._public_research.SOURCES", {"dir": fake}), mock.patch.dict(
            "scripts.public_research_ui.SOURCES", {"dir": fake},
        ), mock.patch("scripts.public_research_ui.HttpClient", make_client):
            self.assertEqual(self.client.post("/api/discover", json={"sources": ["dir"]}).status_code, 200)
            st = self.wait_idle()
            self.assertEqual(st["job"]["kind"], "discover")
            items = self.client.get("/api/preview").json()["items"]
            self.assertEqual({it["status"] for it in items}, {"new"})
            first = next(it for it in items if it["title"] == "甲")
            r = self.client.post("/api/download", json={"ids": [first["id"]]})
            self.assertEqual(r.status_code, 200)
            st = self.wait_idle()
        self.assertEqual(st["job"]["summary"]["landed"], 1)
        self.assertEqual(st["health"]["dir"]["status"], "ok")
        items = {it["title"]: it for it in self.client.get("/api/preview").json()["items"]}
        self.assertEqual((items["甲"]["status"], items["乙"]["status"]), ("done", "new"))
        files = self.client.get("/api/files").json()["files"]
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0]["exists"])

    def test_download_with_stale_ids(self):
        r = self.client.post("/api/download", json={"ids": ["nope"]})
        self.assertEqual(r.status_code, 400)

    def test_schedule_roundtrip(self):
        r = self.client.put("/api/schedule", json={
            "enabled": True, "time": "7:05", "sources": ["dir", "bofa_institute"],
            "lookback_days": 10, "limit_per_source": 20,
        })
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["time"], "07:05")
        self.assertIsNotNone(body["next_run"])
        self.assertEqual(self.client.get("/api/schedule").json()["sources"], ["dir", "bofa_institute"])
        bad = self.client.put("/api/schedule", json={
            "enabled": True, "time": "25:00", "sources": ["dir"], "lookback_days": 1, "limit_per_source": 1,
        })
        self.assertEqual(bad.status_code, 400)
        empty = self.client.put("/api/schedule", json={
            "enabled": True, "time": "07:00", "sources": [], "lookback_days": 1, "limit_per_source": 1,
        })
        self.assertEqual(empty.status_code, 400)

    def test_main_refuses_non_loopback_host(self):
        from scripts.public_research_ui import main

        self.assertEqual(main(["--host", "0.0.0.0"]), 2)


if __name__ == "__main__":
    unittest.main()
