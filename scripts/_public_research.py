"""外資公開研報下載：來源 adapter、HTTP、狀態檔與側檔。

只收各機構官網上**公開可下載的 PDF**（thought leadership／總研公開報告／新聞稿附檔等）。
客戶入口（Marquee、MS Research Portal 等）的賣方研報不在範圍內，也無法用本模組取得。

各來源現況（頁面改版時 adapter 可能失效，失敗會寫進 errors，不中斷其他來源）：

| id | 機構 | 公開 PDF | 備註 |
|---|---|---|---|
| goldman_sachs | 高盛 | 有 | `/feeds/insights.json` 的 report → 文章頁抓 PDF |
| dir | 大和總研 | 有 | `/report/research/…` 列表 → 同路徑 `.pdf` |
| nomura_holdings | 野村控股 | 有 | Media Room 新聞稿附 PDF |
| nomura_am | 野村投信 | 視連結 | 英文 investors 頁常列 PDF；部分連結可能 404 |
| bofa_institute | 美銀 Institute | 有 | economic-insights 文章頁的 `/content/dam/…pdf` |
| morgan_stanley | 摩根士丹利 | 少 | Ideas／Insights 多為 HTML，只收頁上的 `.pdf` |
| jpmorgan | 摩根大通 | 少 | Insights 多為 HTML |
| ubs | 瑞銀 | 有（需瀏覽器） | httpx 常 403；加 `--browser`（CloakBrowser）可開頁並點下載 |
| citi | 花旗 | 少 | Insights／GPS 多為 HTML |

`--browser` 會載入本機 CloakBrowser（`pip install 'cloakbrowser<0.7'`，binary 在
`~/.cloakbrowser/`）。瑞銀的 PDF 直連仍 403，必須在文章頁 `click`＋`expect_download`。

入庫：落地目錄可當 folder 連接器的 `path`，側檔欄位與 `app.services.connectors.sidecar` 相容。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

import httpx

# 部分官網對非瀏覽器 UA 回 403；仍在 Sec-CH / 註解表明是研究語料抓取器。
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 45.0
STATE_NAME = ".download_state.json"
# 側檔與連接器同一套欄位；只寫有把握的鍵。
SIDECAR_KEYS = ("title", "report_date", "source")
# 有 since／until 時發現階段不截斷到 limit，改用此上限避免無限掃頁。
DISCOVER_CAP_WITH_DATE = 800
_MONTH_SLUG = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}

_PDF_HREF = re.compile(r"""href=["']([^"']+\.pdf[^"']*)["']""", re.I)
_TITLE_TAG = re.compile(r"<title[^>]*>([^<]+)</title>", re.I)
_DATE_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_DATE_DIR = re.compile(r"/(\d{8})_")  # DIR 路徑：20261210_026245
_SAFE_SLUG = re.compile(r"[^a-zA-Z0-9._-]+")


@dataclass(frozen=True)
class Candidate:
    """一份待下載的公開 PDF（或先指向文章頁、下載時再解析 PDF）。"""

    source: str
    title: str
    article_url: str
    pdf_url: str | None = None
    report_date: str | None = None  # YYYY-MM-DD
    hint: str = ""
    # True：純 HTTP 會被邊緣擋，必須經 CloakBrowser 在文章頁點連結下載。
    needs_browser: bool = False


@dataclass
class FetchResult:
    landed: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


class HttpClient:
    """薄包裝：統一 UA、逾時、禮貌間隔。可選掛 CloakBrowser 做 403 後備。"""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        delay: float = 1.0,
        client: httpx.Client | None = None,
        browser: CloakBrowserSession | None = None,
    ) -> None:
        self.delay = max(0.0, delay)
        self._last = 0.0
        self._owns = client is None
        self.browser = browser
        self.client = client or httpx.Client(
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9,ja;q=0.8,zh-TW;q=0.7",
            },
            timeout=timeout,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns:
            self.client.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _pace(self) -> None:
        if self.delay <= 0:
            return
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)

    def get(self, url: str, **kwargs: object) -> httpx.Response:
        self._pace()
        self._last = time.monotonic()
        return self.client.get(url, **kwargs)  # type: ignore[arg-type]

    def get_text(self, url: str) -> str:
        try:
            r = self.get(url)
            r.raise_for_status()
            return r.text
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 403 and self.browser is not None:
                return self.browser.get_text(url)
            raise

    def get_bytes(self, url: str) -> tuple[bytes, str]:
        r = self.get(url)
        r.raise_for_status()
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        return r.content, ctype

    def probe_pdf(self, url: str) -> bool:
        """用 Range GET 確認真的是 PDF（許多站的 HEAD 不可靠或對 .pdf 回 HTML 軟 404）。"""
        self._pace()
        self._last = time.monotonic()
        try:
            r = self.client.get(url, headers={"Range": "bytes=0-7"})
            if r.status_code not in (200, 206):
                return False
            ctype = (r.headers.get("content-type") or "").lower()
            if "html" in ctype:
                return False
            return r.content[:4] == b"%PDF" or "pdf" in ctype
        except httpx.HTTPError:
            return False


class CloakBrowserSession:
    """可選的 CloakBrowser 工作階段：繞過邊緣 403，並以 click＋download 取 PDF。

    相依不進主鎖檔：本機先 ``uv pip install 'cloakbrowser<0.7' 'playwright==1.55.0'``
    （0.6.x 可用已快取的 ``~/.cloakbrowser/chromium-146*``，免 license key）。
    """

    def __init__(self, *, headless: bool = True, delay: float = 1.0) -> None:
        try:
            from cloakbrowser import launch
        except ImportError as exc:
            raise SystemExit(
                "未安裝 cloakbrowser。請先：uv pip install 'cloakbrowser<0.7' 'playwright==1.55.0'\n"
                "（本機若已有 ~/.cloakbrowser/chromium-146* 可直接用；新版需 CLOAKBROWSER_LICENSE_KEY）"
            ) from exc
        self.delay = max(0.0, delay)
        self._last = 0.0
        self._browser = launch(headless=headless)
        self._page = self._browser.new_page()

    def close(self) -> None:
        try:
            self._browser.close()
        except Exception:
            pass

    def __enter__(self) -> CloakBrowserSession:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _pace(self) -> None:
        if self.delay <= 0:
            return
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)

    def get_text(self, url: str, *, settle_ms: int = 2000) -> str:
        self._pace()
        self._last = time.monotonic()
        self._page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        if settle_ms > 0:
            self._page.wait_for_timeout(settle_ms)
        return self._page.content()

    def download_pdf_click(self, article_url: str, pdf_url: str, *, settle_ms: int = 2000) -> bytes:
        """開文章頁，點對應 ``a[href$=.pdf]``，用 Playwright download 取位元組。"""
        self._pace()
        self._last = time.monotonic()
        page = self._page
        page.goto(article_url, wait_until="domcontentloaded", timeout=60_000)
        if settle_ms > 0:
            page.wait_for_timeout(settle_ms)
        target_path = urlparse(pdf_url).path
        target_name = Path(target_path).name
        links = page.locator('a[href*=".pdf"]')
        n = links.count()
        for i in range(n):
            href = links.nth(i).get_attribute("href") or ""
            abs_href = urljoin(article_url, href)
            path = urlparse(abs_href).path
            if path == target_path or path.endswith("/" + target_name) or path.endswith(target_name):
                # 手風琴裡的 <a> 常不可見；用 JS 建臨時連結觸發下載，避免 Locator 可視性檢查。
                with page.expect_download(timeout=90_000) as di:
                    page.evaluate(
                        """(url) => {
                            const a = document.createElement('a');
                            a.href = url;
                            a.setAttribute('download', '');
                            document.body.appendChild(a);
                            a.click();
                            a.remove();
                        }""",
                        abs_href,
                    )
                dl_path = di.value.path()
                if not dl_path:
                    raise RuntimeError(f"下載未落地：{pdf_url}")
                data = Path(dl_path).read_bytes()
                if not data.startswith(b"%PDF"):
                    raise RuntimeError(f"下載內容不是 PDF：{pdf_url}")
                return data
        raise RuntimeError(f"文章頁找不到可點的 PDF 連結：{pdf_url}")


def slugify(text: str, *, max_len: int = 80) -> str:
    s = _SAFE_SLUG.sub("-", text.strip()).strip("-_.")
    return (s or "report")[:max_len]


def filename_for(c: Candidate, pdf_url: str) -> str:
    """`YYYYMMDD_slug.pdf`；無日期時用 URL 路徑末段。檔名已含日期則不再前綴。"""
    stem = Path(urlparse(pdf_url).path).stem or "report"
    stem = slugify(stem, max_len=100)
    if c.report_date:
        day = c.report_date.replace("-", "")
        if stem.startswith(day):
            return f"{stem}.pdf"
        return f"{day}_{stem}.pdf"
    return f"{stem}.pdf"


def write_sidecar(pdf_path: Path, c: Candidate) -> Path:
    meta: dict[str, object] = {"source": c.source}
    if c.title:
        meta["title"] = c.title[:200]
    if c.report_date and _DATE_ISO.fullmatch(c.report_date):
        meta["report_date"] = c.report_date
    side = pdf_path.with_suffix(".json")
    side.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return side


def load_state(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _abs(base: str, href: str) -> str:
    return urljoin(base, href)


def _pdf_links(html: str, base: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for href in _PDF_HREF.findall(html):
        url = _abs(base, href)
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _title_from_html(html: str) -> str:
    m = _TITLE_TAG.search(html)
    if not m:
        return ""
    t = re.sub(r"\s+", " ", m.group(1)).strip()
    for sep in (" | ", " — ", " - "):
        if sep in t:
            t = t.split(sep)[0].strip()
    return t[:200]


def _date_from_iso_text(text: str) -> str | None:
    m = _DATE_ISO.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _date_from_month_year_slug(text: str) -> str | None:
    """從 `november-2026`／`2026-11` 這類 URL 片段推月初日（僅作側檔近似）。"""
    m = re.search(
        r"\b(" + "|".join(_MONTH_SLUG) + r")[_-]?(20\d{2})\b",
        text,
        re.I,
    )
    if m:
        month = _MONTH_SLUG[m.group(1).lower()]
        return date(int(m.group(2)), month, 1).isoformat()
    m = re.search(r"\b(20\d{2})[_-](\d{2})\b", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), 1).isoformat()
        except ValueError:
            return None
    return None


def _date_from_dir_path(path: str) -> str | None:
    m = _DATE_DIR.search(path)
    if not m:
        return None
    raw = m.group(1)
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8])).isoformat()
    except ValueError:
        return None


def _is_pdf_bytes(data: bytes, ctype: str) -> bool:
    if data[:4] == b"%PDF":
        return True
    return "pdf" in ctype and data[:4] != b"<!" and data[:1] != b"<"


# ----- source adapters -----

def discover_goldman_sachs(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    feed = http.get("https://www.goldmansachs.com/feeds/insights.json")
    feed.raise_for_status()
    items = feed.json()
    if not isinstance(items, list):
        raise ValueError("GS feed 不是 JSON 陣列")
    out: list[Candidate] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        cms = item.get("cmsPageProps") or {}
        ctypes = cms.get("contentType") or []
        ids = [c.get("id", "") for c in ctypes if isinstance(c, dict)]
        if not any(str(i).endswith("/report") for i in ids):
            continue
        path = item.get("path") or item.get("slug") or ""
        if not path.startswith("/"):
            continue
        title = (item.get("title") or cms.get("articleTitle") or path.rsplit("/", 1)[-1]).strip()[:200]
        pub = (cms.get("publishDate") or "")[:10]
        report_date = pub if _DATE_ISO.fullmatch(pub) else None
        article = _abs("https://www.goldmansachs.com", path)
        out.append(Candidate(
            source="goldman_sachs",
            title=title,
            article_url=article,
            pdf_url=_gs_guess_pdf(path),
            report_date=report_date,
            hint="gs-feed-report",
        ))
    out.sort(key=lambda c: c.report_date or "", reverse=True)
    if limit is not None:
        out = out[:limit]
    return out


def _gs_guess_pdf(path: str) -> str | None:
    """常見公開 PDF 路徑；不保證存在，下載時會再驗證／回退解析文章頁。"""
    if not path.startswith("/insights/"):
        return None
    rest = path[len("/insights/"):]
    parts = rest.split("/")
    if len(parts) < 2:
        return None
    section, slug = parts[0], parts[1]
    mapped = "gs-research" if section == "goldman-sachs-research" else section
    # 兩種歷史路徑都試過；先猜 pages/ 變體（Top of Mind 常見）。
    return f"https://www.goldmansachs.com/pdfs/insights/pages/{mapped}/{slug}/report.pdf"


def resolve_goldman_sachs_pdf(http: HttpClient, c: Candidate) -> str | None:
    guesses: list[str] = []
    if c.pdf_url:
        guesses.append(c.pdf_url)
    path = urlparse(c.article_url).path
    if path.startswith("/insights/"):
        rest = path[len("/insights/"):]
        parts = rest.split("/")
        if len(parts) >= 2:
            section, slug = parts[0], parts[1]
            mapped = "gs-research" if section == "goldman-sachs-research" else section
            guesses.extend([
                f"https://www.goldmansachs.com/pdfs/insights/pages/{mapped}/{slug}/report.pdf",
                f"https://www.goldmansachs.com/pdfs/insights/pages/{section}/{slug}/report.pdf",
                f"https://www.goldmansachs.com/pdfs/insights/{section}/{slug}/report.pdf",
                f"https://www.goldmansachs.com/pdfs/insights/goldman-sachs-research/{slug}/report.pdf",
            ])
    seen: set[str] = set()
    for url in guesses:
        if url in seen:
            continue
        seen.add(url)
        if http.probe_pdf(url):
            return url
    # 文章頁上的 .pdf
    try:
        html = http.get_text(c.article_url)
    except httpx.HTTPError:
        return None
    pdfs = [
        u for u in _pdf_links(html, c.article_url)
        if "goldmansachs.com" in urlparse(u).netloc and "/login" not in u
    ]
    for u in pdfs:
        if http.probe_pdf(u):
            return u
    return pdfs[0] if pdfs else None


# 大和總研：研究報告列表（公開 PDF 多）。
DIR_LISTINGS = (
    "https://www.dir.co.jp/report/new.html",
    "https://www.dir.co.jp/report/research/economics/",
    "https://www.dir.co.jp/report/research/capital-mkt/",
    "https://www.dir.co.jp/report/research/law-research/",
    "https://www.dir.co.jp/report/research/esg/",
)


def discover_dir(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    article_re = re.compile(
        r"""href=["'](/report/research/[^"']+\d{8}_\d+\.html)["']""",
        re.I,
    )
    seen: set[str] = set()
    out: list[Candidate] = []
    for listing in DIR_LISTINGS:
        try:
            html = http.get_text(listing)
        except httpx.HTTPError:
            # 單一列表失敗不整源放棄
            continue
        for path in article_re.findall(html):
            if path in seen:
                continue
            seen.add(path)
            article = _abs("https://www.dir.co.jp", path)
            pdf = article[:-5] + ".pdf" if article.endswith(".html") else None
            title = path.rsplit("/", 1)[-1].replace(".html", "")
            out.append(Candidate(
                source="dir",
                title=title,
                article_url=article,
                pdf_url=pdf,
                report_date=_date_from_dir_path(path),
                hint="dir-listing",
            ))
            if limit is not None and len(out) >= limit:
                return out
    return out


def enrich_dir_title(http: HttpClient, c: Candidate) -> Candidate:
    """可選：抓文章頁標題（較慢）。"""
    try:
        html = http.get_text(c.article_url)
    except httpx.HTTPError:
        return c
    title = _title_from_html(html) or c.title
    return Candidate(
        source=c.source,
        title=title,
        article_url=c.article_url,
        pdf_url=c.pdf_url,
        report_date=c.report_date or _date_from_iso_text(html),
        hint=c.hint,
    )


def discover_nomura_holdings(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    # `/en/news/` 常 403；無語系前綴的 Media Room 可讀。
    url = "https://www.nomuraholdings.com/news/"
    html = http.get_text(url)
    out: list[Candidate] = []
    # 帶錨文字的 PDF
    for m in re.finditer(
        r"""href=["']([^"']+\.pdf[^"']*)["'][^>]*>([^<]{0,120})""",
        html,
        re.I,
    ):
        pdf = _abs(url, m.group(1))
        title = re.sub(r"\s+", " ", m.group(2)).strip() or Path(urlparse(pdf).path).stem
        out.append(Candidate(
            source="nomura_holdings",
            title=title[:200],
            article_url=url,
            pdf_url=pdf,
            report_date=_date_from_iso_text(pdf) or _date_from_dir_path(pdf),
            hint="nomura-news-pdf",
        ))
        if limit is not None and len(out) >= limit:
            break
    if out:
        return out
    # 無錨文字時退回純 href
    for pdf in _pdf_links(html, url):
        out.append(Candidate(
            source="nomura_holdings",
            title=Path(urlparse(pdf).path).stem,
            article_url=url,
            pdf_url=pdf,
            report_date=_date_from_dir_path(pdf),
            hint="nomura-news-pdf",
        ))
        if limit is not None and len(out) >= limit:
            break
    return out


def discover_nomura_am(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    url = "https://www.nomura-am.co.jp/english/investors/"
    html = http.get_text(url)
    out: list[Candidate] = []
    for m in re.finditer(
        r"""href=["']([^"']+\.pdf[^"']*)["'][^>]*>([^<]{0,160})""",
        html,
        re.I,
    ):
        pdf = _abs(url, m.group(1))
        title = re.sub(r"\s+", " ", m.group(2)).strip() or Path(urlparse(pdf).path).stem
        # 略過純媒體新聞稿檔名雜湊，保留 insights／cio 類
        low = pdf.lower()
        if "/media/pdf/" in low and "insight" not in title.lower() and "cio" not in title.lower():
            continue
        out.append(Candidate(
            source="nomura_am",
            title=title[:200].rstrip(":").strip(),
            article_url=url,
            pdf_url=pdf,
            report_date=_date_from_iso_text(title) or _date_from_dir_path(pdf),
            hint="nomura-am-investors",
        ))
        if limit is not None and len(out) >= limit:
            break
    return out


BOFA_LISTINGS = (
    "https://institute.bankofamerica.com/economic-insights.html",
    "https://institute.bankofamerica.com/daily-insights.html",
)


def discover_bofa_institute(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    link_re = re.compile(
        r"""href=["']((?:https://institute\.bankofamerica\.com)?(/economic-insights/[^"'#]+\.html))["']""",
        re.I,
    )
    seen: set[str] = set()
    articles: list[str] = []
    for listing in BOFA_LISTINGS:
        try:
            html = http.get_text(listing)
        except httpx.HTTPError:
            continue
        for m in link_re.finditer(html):
            path = m.group(2)
            if path in seen or path.endswith("/economic-insights.html"):
                continue
            seen.add(path)
            articles.append(_abs("https://institute.bankofamerica.com", path))
            if limit is not None and len(articles) >= limit * 2:
                break
    out: list[Candidate] = []
    for article in articles:
        try:
            html = http.get_text(article)
        except httpx.HTTPError:
            continue
        pdfs = [
            u for u in _pdf_links(html, article)
            if "bankofamerica.com" in urlparse(u).netloc or u.startswith("/")
        ]
        if not pdfs:
            continue
        pdf = pdfs[0]
        title = _title_from_html(html) or Path(urlparse(article).path).stem
        # 頁內常出現無關的 ISO 日期；優先從 URL／檔名的 month-year 推。
        report_date = (
            _date_from_month_year_slug(article)
            or _date_from_month_year_slug(pdf)
            or _date_from_month_year_slug(title)
        )
        out.append(Candidate(
            source="bofa_institute",
            title=title,
            article_url=article,
            pdf_url=pdf,
            report_date=report_date,
            hint="bofa-article",
        ))
        if limit is not None and len(out) >= limit:
            break
    return out


def _discover_listing_pdfs(
    http: HttpClient,
    *,
    source: str,
    seeds: tuple[str, ...],
    follow_article: bool = True,
    article_path_substr: tuple[str, ...] = (),
    limit: int | None = None,
) -> list[Candidate]:
    """通用：種子頁抓 PDF；可再跟一層同站文章頁找 PDF。"""
    out: list[Candidate] = []
    seen_pdf: set[str] = set()
    article_pages: list[str] = []

    for seed in seeds:
        try:
            html = http.get_text(seed)
        except httpx.HTTPError:
            continue
        for pdf in _pdf_links(html, seed):
            if pdf in seen_pdf:
                continue
            seen_pdf.add(pdf)
            out.append(Candidate(
                source=source,
                title=Path(urlparse(pdf).path).stem,
                article_url=seed,
                pdf_url=pdf,
                report_date=_date_from_iso_text(pdf),
                hint="listing-pdf",
            ))
            if limit is not None and len(out) >= limit:
                return out
        if follow_article and article_path_substr:
            for href in re.findall(r"""href=["']([^"']+)["']""", html, re.I):
                abs_u = _abs(seed, href)
                if urlparse(abs_u).netloc != urlparse(seed).netloc:
                    continue
                if any(s in abs_u for s in article_path_substr) and abs_u not in article_pages:
                    article_pages.append(abs_u)

    if not follow_article:
        return out

    for article in article_pages:
        if limit is not None and len(out) >= limit:
            break
        try:
            html = http.get_text(article)
        except httpx.HTTPError:
            continue
        pdfs = _pdf_links(html, article)
        if not pdfs:
            continue
        pdf = pdfs[0]
        if pdf in seen_pdf:
            continue
        seen_pdf.add(pdf)
        out.append(Candidate(
            source=source,
            title=_title_from_html(html) or Path(urlparse(pdf).path).stem,
            article_url=article,
            pdf_url=pdf,
            report_date=_date_from_iso_text(html),
            hint="article-pdf",
        ))
    return out


def discover_morgan_stanley(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    return _discover_listing_pdfs(
        http,
        source="morgan_stanley",
        seeds=(
            "https://www.morganstanley.com/ideas",
            "https://www.morganstanley.com/insights",
        ),
        article_path_substr=("/ideas/", "/insights/articles/"),
        limit=limit,
    )


def discover_jpmorgan(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    return _discover_listing_pdfs(
        http,
        source="jpmorgan",
        seeds=(
            "https://www.jpmorgan.com/insights/global-research",
            "https://www.jpmorgan.com/insights",
        ),
        article_path_substr=("/insights/",),
        limit=limit,
    )


# 瑞銀公開報告落地頁（Wealth reports 樞紐與已知年度報告）。邊緣常擋 httpx。
UBS_REPORT_PAGES = (
    "https://www.ubs.com/global/en/wealthmanagement/insights/wealth-reports.html",
    "https://www.ubs.com/global/en/wealthmanagement/insights/global-real-estate-bubble-index.html",
    "https://www.ubs.com/global/en/wealthmanagement/who-we-serve/family-office-and-uhnw/billionaire-ambitions-report.html",
    "https://www.ubs.com/global/en/wealthmanagement/who-we-serve/family-office-and-uhnw/global-family-office-report.html",
    "https://www.ubs.com/global/en/wealthmanagement/who-we-serve/entrepreneurs/global-entrepreneur-report.html",
    "https://www.ubs.com/global/en/wealthmanagement/insights/investing-in-female-health-report.html",
    "https://www.ubs.com/global/en/investment-bank/insights-and-data/articles/global-investment-returns-yearbook-2026.html",
)


def discover_ubs(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    """瑞銀：有 CloakBrowser 時開報告頁抽 PDF；否則退回通用列表（多半 403／空）。"""
    browser = http.browser
    if browser is None:
        return _discover_listing_pdfs(
            http,
            source="ubs",
            seeds=(
                "https://www.ubs.com/global/en/wealthmanagement/insights.html",
                "https://www.ubs.com/global/en/wealthmanagement/insights/wealth-reports.html",
            ),
            article_path_substr=("/insights/", "/wealthmanagement/"),
            limit=limit,
        )

    pages: list[str] = list(UBS_REPORT_PAGES)
    hub = pages[0]
    try:
        hub_html = browser.get_text(hub)
    except Exception:
        hub_html = ""
    for href in re.findall(r"""href=["']([^"']+)["']""", hub_html, re.I):
        abs_u = _abs(hub, href)
        if "ubs.com" not in urlparse(abs_u).netloc:
            continue
        low = abs_u.lower()
        if "report" in low and abs_u.endswith(".html") and abs_u not in pages:
            pages.append(abs_u)

    out: list[Candidate] = []
    seen_pdf: set[str] = set()
    for article in pages:
        try:
            html = browser.get_text(article)
        except Exception:
            continue
        title = _title_from_html(html) or Path(urlparse(article).path).stem
        report_date = (
            _date_from_month_year_slug(article)
            or _date_from_month_year_slug(title)
            or _date_from_iso_text(html[:8000])
        )
        for pdf in _pdf_links(html, article):
            if pdf in seen_pdf:
                continue
            seen_pdf.add(pdf)
            out.append(Candidate(
                source="ubs",
                title=title,
                article_url=article,
                pdf_url=pdf,
                report_date=report_date,
                hint="ubs-browser",
                needs_browser=True,
            ))
            if limit is not None and len(out) >= limit:
                return out
    return out


def discover_citi(http: HttpClient, *, limit: int | None = None) -> list[Candidate]:
    return _discover_listing_pdfs(
        http,
        source="citi",
        seeds=(
            "https://www.citigroup.com/global/insights",
            "https://www.citigroup.com/global/insights/citigps",
            "https://www.citigroup.com/global/insights/global-markets-and-economy",
        ),
        article_path_substr=("/global/insights/",),
        limit=limit,
    )


DiscoverFn = Callable[[HttpClient], list[Candidate]]
ResolveFn = Callable[[HttpClient, Candidate], str | None]

SOURCES: dict[str, dict[str, object]] = {
    "goldman_sachs": {
        "label": "Goldman Sachs Insights / Reports",
        "discover": discover_goldman_sachs,
        "resolve_pdf": resolve_goldman_sachs_pdf,
    },
    "dir": {
        "label": "大和總研（DIR）公開報告",
        "discover": discover_dir,
        "resolve_pdf": None,
    },
    "nomura_holdings": {
        "label": "Nomura Holdings Media Room",
        "discover": discover_nomura_holdings,
        "resolve_pdf": None,
    },
    "nomura_am": {
        "label": "Nomura Asset Management Insights",
        "discover": discover_nomura_am,
        "resolve_pdf": None,
    },
    "bofa_institute": {
        "label": "Bank of America Institute",
        "discover": discover_bofa_institute,
        "resolve_pdf": None,
    },
    "morgan_stanley": {
        "label": "Morgan Stanley Ideas / Insights（公開 PDF 稀少）",
        "discover": discover_morgan_stanley,
        "resolve_pdf": None,
    },
    "jpmorgan": {
        "label": "J.P. Morgan Insights（公開 PDF 稀少）",
        "discover": discover_jpmorgan,
        "resolve_pdf": None,
    },
    "ubs": {
        "label": "UBS Insights／Wealth reports（建議 --browser）",
        "discover": discover_ubs,
        "resolve_pdf": None,
    },
    "citi": {
        "label": "Citi Insights / GPS（公開 PDF 稀少）",
        "discover": discover_citi,
        "resolve_pdf": None,
    },
}


def list_sources() -> list[tuple[str, str]]:
    return [(k, str(v["label"])) for k, v in SOURCES.items()]


def parse_ymd(raw: str | None, *, label: str) -> str | None:
    """把 YYYY-MM-DD（或可被 date.fromisoformat 接受的字串）正規成 YYYY-MM-DD；空值回 None。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise ValueError(f"{label} 必須是 YYYY-MM-DD：{raw!r}") from exc


def filter_by_report_date(
    candidates: list[Candidate],
    *,
    since: str | None = None,
    until: str | None = None,
) -> tuple[list[Candidate], int, int]:
    """依 report_date 篩選（含起迄日）。

    回傳 ``(留下的, 無日期略過數, 超出範圍略過數)``。
    有設 since／until 時，沒有可解析日期的候選一律略過（避免補到無法判斷新舊的篇）。
    """
    if not since and not until:
        return candidates, 0, 0
    kept: list[Candidate] = []
    undated = 0
    out_of_range = 0
    for c in candidates:
        if not c.report_date or not _DATE_ISO.fullmatch(c.report_date):
            undated += 1
            continue
        if since and c.report_date < since:
            out_of_range += 1
            continue
        if until and c.report_date > until:
            out_of_range += 1
            continue
        kept.append(c)
    return kept, undated, out_of_range


def download_candidates(
    http: HttpClient,
    candidates: list[Candidate],
    out_dir: Path,
    *,
    state: dict[str, dict],
    dry_run: bool = False,
    enrich_titles: bool = False,
    log: Callable[[str], None] = print,
    cancel: Callable[[], bool] | None = None,
) -> FetchResult:
    result = FetchResult()
    out_dir.mkdir(parents=True, exist_ok=True)

    for c in candidates:
        if cancel and cancel():
            result.errors.append("已取消")
            break
        key = c.pdf_url or c.article_url
        if key in state and state[key].get("status") == "ok":
            result.skipped += 1
            continue

        work = c
        if enrich_titles and work.source == "dir":
            work = enrich_dir_title(http, work)

        resolve: ResolveFn | None = SOURCES.get(work.source, {}).get("resolve_pdf")  # type: ignore[assignment]
        pdf_url = work.pdf_url
        if resolve is not None:
            try:
                pdf_url = resolve(http, work)
            except httpx.HTTPError as exc:
                result.failed += 1
                result.errors.append(f"{work.source}: 解析 PDF 失敗 {work.article_url}: {exc}")
                continue
        if not pdf_url:
            result.failed += 1
            result.errors.append(f"{work.source}: 找不到 PDF：{work.title or work.article_url}")
            continue

        if dry_run:
            via = "browser-click" if work.needs_browser else "http"
            log(f"[dry-run] {work.source}\t{work.report_date or '-'}\t{via}\t{pdf_url}\t{work.title}")
            result.landed += 1
            continue

        data: bytes | None = None
        ctype = "application/pdf"
        try:
            if work.needs_browser:
                if http.browser is None:
                    raise RuntimeError("此來源需要 --browser（CloakBrowser）")
                data = http.browser.download_pdf_click(work.article_url, pdf_url)
            else:
                data, ctype = http.get_bytes(pdf_url)
        except Exception as exc:  # Playwright TimeoutError 等不在 httpx 系譜
            result.failed += 1
            result.errors.append(f"{work.source}: 下載失敗 {pdf_url}: {exc}")
            state[key] = {
                "status": "fail",
                "pdf_url": pdf_url,
                "error": str(exc),
                "at": datetime.now(timezone.utc).isoformat(),
            }
            continue

        if not _is_pdf_bytes(data, ctype):
            result.failed += 1
            msg = f"{work.source}: 不是 PDF（content-type={ctype}）{pdf_url}"
            result.errors.append(msg)
            state[key] = {
                "status": "fail",
                "pdf_url": pdf_url,
                "error": "not-pdf",
                "at": datetime.now(timezone.utc).isoformat(),
            }
            continue

        dest_dir = out_dir / work.source
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = filename_for(work, pdf_url)
        dest = dest_dir / name
        # 撞名時加短雜湊
        if dest.exists():
            digest = hashlib.sha256(data).hexdigest()[:8]
            dest = dest_dir / f"{dest.stem}_{digest}.pdf"

        part = dest.with_suffix(dest.suffix + ".part")
        part.write_bytes(data)
        part.replace(dest)
        write_sidecar(dest, Candidate(
            source=work.source,
            title=work.title,
            article_url=work.article_url,
            pdf_url=pdf_url,
            report_date=work.report_date,
            hint=work.hint,
            needs_browser=work.needs_browser,
        ))
        digest = hashlib.sha256(data).hexdigest()
        state[key] = {
            "status": "ok",
            "pdf_url": pdf_url,
            "path": str(dest.relative_to(out_dir)),
            "sha256": digest,
            "bytes": len(data),
            "at": datetime.now(timezone.utc).isoformat(),
        }
        result.landed += 1
        log(f"[ok] {work.source}\t{dest.relative_to(out_dir)}\t{work.title}")

    return result


@dataclass
class RunOptions:
    """CLI／本機 UI 共用的一輪下載參數。"""

    sources: list[str]
    out_dir: Path
    limit: int | None = None
    delay: float = 1.0
    dry_run: bool = False
    enrich_titles: bool = False
    force: bool = False
    browser: bool = False
    headed: bool = False
    # YYYY-MM-DD；含當日。有設時發現階段不先截斷到 limit，篩完再截。
    since: str | None = None
    until: str | None = None


@dataclass
class RunSummary:
    rc: int
    landed: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False


def cloakbrowser_available() -> bool:
    try:
        import cloakbrowser  # noqa: F401
        return True
    except ImportError:
        return False


def run_download(
    opts: RunOptions,
    *,
    log: Callable[[str], None] = print,
    cancel: Callable[[], bool] | None = None,
) -> RunSummary:
    """跑一輪下載；log 收進度列，cancel() 為真時在來源／篇與篇之間停下。"""
    if not opts.sources:
        log("未選來源")
        return RunSummary(rc=2, errors=["未選來源"])
    unknown = [s for s in opts.sources if s not in SOURCES]
    if unknown:
        msg = f"未知來源：{', '.join(unknown)}"
        log(msg)
        return RunSummary(rc=2, errors=[msg])
    if opts.limit is not None and opts.limit < 1:
        log("--limit 必須 ≥ 1")
        return RunSummary(rc=2, errors=["limit 必須 ≥ 1"])
    if opts.headed and not opts.browser:
        log("--headed 需搭配 --browser")
        return RunSummary(rc=2, errors=["headed 需搭配 browser"])
    try:
        since = parse_ymd(opts.since, label="since")
        until = parse_ymd(opts.until, label="until")
    except ValueError as exc:
        log(str(exc))
        return RunSummary(rc=2, errors=[str(exc)])
    if since and until and since > until:
        msg = f"since（{since}）不可晚於 until（{until}）"
        log(msg)
        return RunSummary(rc=2, errors=[msg])

    # 有日期窗：先盡量發現再篩，limit 只限制篩後下載篇數。
    date_window = bool(since or until)
    discover_limit: int | None
    if date_window:
        discover_limit = DISCOVER_CAP_WITH_DATE
    else:
        discover_limit = opts.limit

    out_dir = opts.out_dir
    state_path = out_dir / STATE_NAME
    state = {} if opts.force else load_state(state_path)
    total_landed = total_skipped = total_failed = 0
    all_errors: list[str] = []
    cancelled = False

    if date_window:
        log(f"日期範圍：{since or '…'} ～ {until or '…'}（含當日；無日期候選會略過）")

    browser: CloakBrowserSession | None = None
    if opts.browser:
        browser = CloakBrowserSession(headless=not opts.headed, delay=opts.delay)

    try:
        with HttpClient(delay=opts.delay, browser=browser) as http:
            for sid in opts.sources:
                if cancel and cancel():
                    cancelled = True
                    log("已取消（來源之間）")
                    break
                meta = SOURCES[sid]
                discover = meta["discover"]
                label = meta["label"]
                log(f"== {sid}（{label}）==")
                try:
                    candidates = discover(http, limit=discover_limit)  # type: ignore[operator]
                except Exception as exc:
                    msg = f"{sid}: 發現階段失敗：{exc}"
                    log(msg)
                    all_errors.append(msg)
                    total_failed += 1
                    continue
                log(f"  發現 {len(candidates)} 篇候選")
                if date_window:
                    candidates, undated, oor = filter_by_report_date(
                        candidates, since=since, until=until,
                    )
                    log(
                        f"  日期篩選後 {len(candidates)} 篇"
                        f"（略過無日期 {undated}、範圍外 {oor}）"
                    )
                if opts.limit is not None and len(candidates) > opts.limit:
                    candidates = candidates[: opts.limit]
                    log(f"  依 limit 截成 {len(candidates)} 篇")
                if not candidates:
                    if sid == "ubs" and browser is None:
                        log("  提示：ubs 常被邊緣擋，請開啟 CloakBrowser")
                    continue
                result = download_candidates(
                    http,
                    candidates,
                    out_dir,
                    state=state,
                    dry_run=opts.dry_run,
                    enrich_titles=opts.enrich_titles,
                    log=log,
                    cancel=cancel,
                )
                total_landed += result.landed
                total_skipped += result.skipped
                total_failed += result.failed
                all_errors.extend(result.errors)
                if any(e == "已取消" for e in result.errors):
                    cancelled = True
                if not opts.dry_run:
                    save_state(state_path, state)
                if cancelled:
                    break
    finally:
        if browser is not None:
            browser.close()

    log(f"完成：landed={total_landed} skipped={total_skipped} failed={total_failed}"
        + ("（已取消）" if cancelled else ""))
    for err in all_errors[:30]:
        log(f"  ! {err}")
    if len(all_errors) > 30:
        log(f"  ! …另有 {len(all_errors) - 30} 則錯誤")

    if cancelled:
        rc = 0 if total_landed else 1
    elif total_landed == 0 and total_skipped == 0 and total_failed > 0:
        rc = 1
    else:
        rc = 0
    return RunSummary(
        rc=rc,
        landed=total_landed,
        skipped=total_skipped,
        failed=total_failed,
        errors=all_errors,
        cancelled=cancelled,
    )


def list_landed_files(out_dir: Path, *, limit: int = 200) -> list[dict[str, object]]:
    """列出落地目錄裡的 PDF（新到舊）。"""
    if not out_dir.is_dir():
        return []
    rows: list[dict[str, object]] = []
    for path in sorted(out_dir.rglob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.name.startswith("."):
            continue
        try:
            st = path.stat()
            rel = path.relative_to(out_dir).as_posix()
        except (OSError, ValueError):
            continue
        side = path.with_suffix(".json")
        title = ""
        if side.is_file():
            try:
                meta = json.loads(side.read_text(encoding="utf-8"))
                title = str(meta.get("title") or "")
            except (OSError, json.JSONDecodeError):
                pass
        rows.append({
            "path": rel,
            "source": path.parent.name if path.parent != out_dir else "",
            "title": title,
            "bytes": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
        })
        if len(rows) >= limit:
            break
    return rows
