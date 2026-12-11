"""外資公開研報下載：來源解析、側檔、狀態去重（全程 MockTransport，不連網）。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts._public_research import (  # noqa: E402
    Candidate,
    HttpClient,
    _gs_guess_pdf,
    discover_dir,
    discover_goldman_sachs,
    discover_nomura_holdings,
    download_candidates,
    filename_for,
    resolve_goldman_sachs_pdf,
    write_sidecar,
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
    return HttpClient(delay=0, client=httpx.Client(transport=httpx.MockTransport(handler)))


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


class DownloadSyncTests(unittest.TestCase):
    def test_download_writes_pdf_sidecar_and_skips_state(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)

            def handler(req: httpx.Request) -> httpx.Response:
                if req.url.path.endswith(".pdf"):
                    return httpx.Response(200, content=PDF_BYTES, headers={"content-type": "application/pdf"})
                return httpx.Response(404)

            c = Candidate(
                source="dir",
                title="測試報告",
                article_url="https://www.dir.co.jp/report/research/x/20260101_1.html",
                pdf_url="https://www.dir.co.jp/report/research/x/20260101_1.pdf",
                report_date="2026-01-01",
            )
            state: dict = {}
            with _client(handler) as http:
                r1 = download_candidates(http, [c], out_dir, state=state)
                r2 = download_candidates(http, [c], out_dir, state=state)
            self.assertEqual(r1.landed, 1)
            self.assertEqual(r1.failed, 0)
            self.assertEqual(r2.skipped, 1)
            pdfs = list(out_dir.joinpath("dir").glob("*.pdf"))
            self.assertEqual(len(pdfs), 1)
            self.assertTrue(pdfs[0].read_bytes().startswith(b"%PDF"))
            side = pdfs[0].with_suffix(".json")
            meta = json.loads(side.read_text(encoding="utf-8"))
            self.assertEqual(meta["source"], "dir")
            self.assertEqual(meta["title"], "測試報告")
            self.assertEqual(meta["report_date"], "2026-01-01")

    def test_rejects_html_disguised_as_pdf(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)

            def handler(req: httpx.Request) -> httpx.Response:
                return httpx.Response(200, content=b"<!DOCTYPE html>", headers={"content-type": "text/html"})

            c = Candidate(
                source="nomura_am",
                title="broken",
                article_url="https://example.com/",
                pdf_url="https://example.com/x.pdf",
            )
            state: dict = {}
            with _client(handler) as http:
                r = download_candidates(http, [c], out_dir, state=state)
            self.assertEqual(r.failed, 1)
            self.assertEqual(list(out_dir.rglob("*.pdf")), [])

    def test_filename_and_sidecar_helpers(self):
        c = Candidate(
            source="goldman_sachs",
            title="Hello",
            article_url="https://x",
            pdf_url="https://www.goldmansachs.com/pdfs/insights/pages/top-of-mind/foo/report.pdf",
            report_date="2026-03-10",
        )
        self.assertEqual(filename_for(c, c.pdf_url or ""), "20260310_report.pdf")
        dir_c = Candidate(
            source="dir",
            title="x",
            article_url="https://www.dir.co.jp/report/research/x/20261210_026245.html",
            pdf_url="https://www.dir.co.jp/report/research/x/20261210_026245.pdf",
            report_date="2026-12-10",
        )
        self.assertEqual(filename_for(dir_c, dir_c.pdf_url or ""), "20261210_026245.pdf")
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.pdf"
            path.write_bytes(PDF_BYTES)
            side = write_sidecar(path, c)
            meta = json.loads(side.read_text(encoding="utf-8"))
            self.assertEqual(set(meta), {"title", "report_date", "source"})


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


class DateFilterTests(unittest.TestCase):
    def test_filter_by_report_date_inclusive(self):
        from scripts._public_research import filter_by_report_date

        cands = [
            Candidate("dir", "a", "https://x/a", report_date="2026-08-05"),
            Candidate("dir", "b", "https://x/b", report_date="2026-08-06"),
            Candidate("dir", "c", "https://x/c", report_date="2026-12-01"),
            Candidate("dir", "d", "https://x/d", report_date=None),
            Candidate("dir", "e", "https://x/e", report_date="2027-01-01"),
        ]
        kept, undated, oor = filter_by_report_date(
            cands, since="2026-08-06", until="2026-12-31",
        )
        self.assertEqual([c.title for c in kept], ["b", "c"])
        self.assertEqual(undated, 1)
        self.assertEqual(oor, 2)

    def test_run_download_applies_since_before_limit(self):
        import tempfile
        import unittest.mock as mock

        from scripts._public_research import RunOptions, run_download

        cands = [
            Candidate(
                "dir", "old", "https://x/old",
                pdf_url="https://x/old.pdf", report_date="2026-07-01",
            ),
            Candidate(
                "dir", "new", "https://x/new",
                pdf_url="https://x/new.pdf", report_date="2026-09-01",
            ),
        ]

        def fake_discover(http, *, limit=None):
            return list(cands)

        with tempfile.TemporaryDirectory() as tmp:
            logs: list[str] = []
            with mock.patch.dict(
                "scripts._public_research.SOURCES",
                {"dir": {"label": "DIR", "discover": fake_discover, "resolve_pdf": None}},
            ):
                with mock.patch(
                    "scripts._public_research.download_candidates",
                    return_value=__import__(
                        "scripts._public_research", fromlist=["FetchResult"]
                    ).FetchResult(landed=1),
                ) as dl:
                    summary = run_download(
                        RunOptions(
                            sources=["dir"],
                            out_dir=Path(tmp),
                            limit=10,
                            dry_run=True,
                            since="2026-08-06",
                        ),
                        log=logs.append,
                    )
            self.assertEqual(summary.rc, 0)
            self.assertEqual(summary.landed, 1)
            passed = dl.call_args.args[1]
            self.assertEqual([c.title for c in passed], ["new"])
            self.assertTrue(any("日期篩選後 1 篇" in line for line in logs))


class CliTests(unittest.TestCase):
    def test_list_sources(self):
        rc = cli_main(["--list-sources"])
        self.assertEqual(rc, 0)

    def test_missing_source(self):
        rc = cli_main([])
        self.assertEqual(rc, 2)

    def test_headed_requires_browser(self):
        rc = cli_main(["--headed", "--source", "dir", "--limit", "1"])
        self.assertEqual(rc, 2)

    def test_bad_since(self):
        rc = cli_main(["--source", "dir", "--since", "08/06"])
        self.assertEqual(rc, 2)


class UiApiTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        from fastapi.testclient import TestClient

        from scripts.public_research_ui import create_app

        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)
        self.app = create_app(default_out=self.out)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self._tmp.cleanup()

    def test_meta_and_index(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("公開研報下載", r.text)
        m = self.client.get("/api/meta")
        self.assertEqual(m.status_code, 200)
        body = m.json()
        self.assertIn("goldman_sachs", body["source_ids"])
        self.assertTrue(body["sources"])

    def test_files_empty(self):
        r = self.client.get("/api/files")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["files"], [])

    def test_run_rejects_unknown_and_headed_without_browser(self):
        r = self.client.post("/api/run", json={"sources": ["nope"], "limit": 1})
        self.assertEqual(r.status_code, 400)
        r2 = self.client.post(
            "/api/run",
            json={"sources": ["dir"], "limit": 1, "headed": True, "browser": False},
        )
        self.assertEqual(r2.status_code, 400)

    def test_run_with_stubbed_download(self):
        import unittest.mock as mock

        from scripts._public_research import RunSummary

        def fake_run(opts, *, log=print, cancel=None):
            log("== dir（stub）==")
            log("  發現 1 篇候選")
            log("[ok] dir\tstub.pdf\t測試")
            return RunSummary(rc=0, landed=1, skipped=0, failed=0)

        with mock.patch("scripts.public_research_ui.run_download", side_effect=fake_run):
            r = self.client.post(
                "/api/run",
                json={"sources": ["dir"], "limit": 1, "dry_run": True},
            )
            self.assertEqual(r.status_code, 200)
            # 等背景執行緒結束
            for _ in range(50):
                st = self.client.get("/api/status").json()
                if not st["running"]:
                    break
                import time

                time.sleep(0.05)
            st = self.client.get("/api/status").json()
            self.assertFalse(st["running"])
            self.assertIsNotNone(st["summary"])
            self.assertEqual(st["summary"]["landed"], 1)

    def test_list_landed_files_helper(self):
        from scripts._public_research import list_landed_files

        src = self.out / "dir"
        src.mkdir(parents=True)
        pdf = src / "20260101_a.pdf"
        pdf.write_bytes(PDF_BYTES)
        pdf.with_suffix(".json").write_text(
            json.dumps({"title": "落地測試", "source": "dir", "report_date": "2026-01-01"}),
            encoding="utf-8",
        )
        rows = list_landed_files(self.out)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "落地測試")
        self.assertEqual(rows[0]["source"], "dir")
        api = self.client.get("/api/files").json()
        self.assertEqual(api["files"][0]["title"], "落地測試")


if __name__ == "__main__":
    unittest.main()
