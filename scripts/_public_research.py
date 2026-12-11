"""外資公開研報下載：來源 adapter、HTTP、下載與命名。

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

入庫：落地目錄指向 NAS 的研報匯入資料夾，交給既有的 NAS 同步（`scripts/sync_new_reports.sh`）照常入庫。
那條路只看 PDF 本身與檔名，所以檔名照 `app.services.filename.parse_filename` 認得的格式命名
（`<標題>-<機構代碼><YYYYMMDD>.pdf`，見 `nas_filename`），不寫側檔。下載紀錄、來源健康度、
排程設定放在本機狀態目錄（`_public_research_state`），不放進 NAS。
"""

from __future__ import annotations

import hashlib
import html as html_lib
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

import httpx

from scripts._public_research_state import StateStore, incremental_since

ROOT = Path(__file__).resolve().parents[1]
# 本機狀態目錄（下載紀錄、健康度、排程）；已在 .gitignore。
DEFAULT_STATE_DIR = ROOT / "data" / "public_research"

# 部分官網對非瀏覽器 UA 回 403；仍在 Sec-CH / 註解表明是研究語料抓取器。
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 45.0
# 單份 PDF 上限：公開報告多在 20 MB 內；超過多半是抓錯東西，也避免整份讀進記憶體撐爆。
MAX_PDF_BYTES = 150 * 1024 * 1024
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
    # True：report_date 只是從網址的「月份＋年份」推出的月初日。只拿來篩日期窗，
    # 不寫進檔名（檔名日期會被入庫當成發布日）。
    date_approx: bool = False

    @property
    def key(self) -> str:
        """下載紀錄的鍵。"""
        return self.pdf_url or self.article_url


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

    def get_text_and_url(self, url: str) -> tuple[str, str]:
        """同 get_text，另回轉址後的最終網址：相對連結要用它當基底，不能用請求的網址。"""
        try:
            r = self.get(url)
            r.raise_for_status()
            return r.text, str(r.url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 403 and self.browser is not None:
                return self.browser.get_text(url), url
            raise

    def get_bytes(self, url: str, *, max_bytes: int = MAX_PDF_BYTES) -> tuple[bytes, str]:
        """串流下載；超過 max_bytes 立刻中止，不把整份先讀進記憶體。"""
        self._pace()
        self._last = time.monotonic()
        with self.client.stream("GET", url) as r:
            r.raise_for_status()
            ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            declared = r.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ValueError(f"檔案過大（{int(declared)} bytes，上限 {max_bytes}）")
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f"檔案過大（超過上限 {max_bytes} bytes）")
        return bytes(buf), ctype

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


# Windows／SMB 檔名不允許的字元與控制字元。標題可含中日文（NAS 既有檔名就有）。
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_NAME_WORD_SPLIT = re.compile(r"[-_\s]+")


def _name_slug(text: str, *, max_len: int = 80) -> str:
    s = _UNSAFE_NAME.sub(" ", text or "")
    s = re.sub(r"\s+", "-", s.strip()).strip("-_. ")
    return s[:max_len].rstrip("-_. ")


def _parse_name(name: str):  # noqa: ANN202 — 回 app 的 FilenameMeta，延遲匯入避免 CLI 啟動就載 profile
    from app.services.filename import parse_filename

    return parse_filename(name)


def _name_ok(name: str, *, code: str, report_date: str | None) -> bool:
    """入庫那條路（parse_filename）讀這個檔名，會得到預期的機構與日期、且不被當成行政檔。"""
    meta = _parse_name(name)
    got_date = meta.report_date.isoformat() if meta.report_date else None
    return meta.source == code and got_date == report_date and not meta.is_admin


def _clean_words(slug: str) -> str:
    """拿掉會被檔名解析誤認成機構代碼、日期或行政關鍵字的字詞。"""
    kept = []
    for word in _NAME_WORD_SPLIT.split(slug):
        if not word:
            continue
        meta = _parse_name(f"{word}.pdf")
        if meta.source or meta.report_date or meta.is_admin or re.search(r"\d{4,}", word):
            continue
        kept.append(word)
    return "-".join(kept)


def nas_filename(c: Candidate, pdf_url: str, *, sha256: str, suffix: str = "") -> str:
    """NAS 落地檔名：`YYYYMMDD_<代碼>_<標題>.pdf`（無確定日期時省略日期段）。

    同步殼入庫只看檔名與內文，所以檔名必須讓 `parse_filename` 解出正確的機構與日期；
    逐一嘗試標題、去掉干擾字的標題、網址檔名，最後退回雜湊。每個版本都實際丟給
    `parse_filename` 驗證，不靠猜。只用確定的日期：近似日期（`date_approx`）不進檔名。
    """
    meta = SOURCES[c.source]
    code, token = str(meta["code"]), str(meta["token"])
    exact = c.report_date if (c.report_date and not c.date_approx and _DATE_ISO.fullmatch(c.report_date)) else None
    prefix = f"{exact.replace('-', '')}_{token}" if exact else token
    url_stem = Path(urlparse(pdf_url).path).stem
    title_slug = _name_slug(c.title)
    attempts = [title_slug, _clean_words(title_slug), _clean_words(_name_slug(url_stem)), sha256[:12]]
    for slug in attempts:
        if not slug:
            continue
        name = f"{prefix}_{slug}{suffix}.pdf"
        if _name_ok(name, code=code, report_date=exact):
            return name
    # 雜湊全是十六進位，仍可能湊出日期樣的數字；最後一道保險。
    return f"{prefix}_{sha256[:12]}{suffix}.pdf" if exact else f"{token}_x{sha256[:12]}{suffix}.pdf"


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


def _clean_text(raw: str) -> str:
    """HTML 片段轉純文字：去標籤、還原 `&quot;` 這類實體、壓空白。"""
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", text).strip()


def _title_from_html(html: str) -> str:
    m = _TITLE_TAG.search(html)
    if not m:
        return ""
    t = _clean_text(m.group(1))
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


_PUB_KEYS = r"(?:article:published_time|datePublished|publish[_-]?date|date)"
_META_PUBLISHED = (
    re.compile(
        r"""<meta[^>]+(?:property|name|itemprop)=["']""" + _PUB_KEYS + r"""["'][^>]+content=["']([^"']+)["']""",
        re.I,
    ),
    re.compile(
        r"""<meta[^>]+content=["']([^"']+)["'][^>]+(?:property|name|itemprop)=["']""" + _PUB_KEYS + r"""["']""",
        re.I,
    ),
    re.compile(r'"datePublished"\s*:\s*"([^"]+)"'),
    re.compile(r"""<time[^>]+datetime=["']([^"']+)["']""", re.I),
)


def _published_date_from_html(html: str) -> str | None:
    """頁面自己宣告的發布日（meta、JSON-LD、`<time>`）。

    不用「頁面上第一個 ISO 日期」：那常是頁尾著作權、相關文章或 cookie 橫幅的日期。
    """
    for pattern in _META_PUBLISHED:
        m = pattern.search(html)
        if m:
            # 常見 2026-11-20T08:00:00Z；只取日期段（時間緊接在後，\b 不成立）。
            found = _date_from_iso_text(m.group(1).strip()[:10])
            if found:
                return found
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


_STEM_DIGITS = re.compile(r"(?<!\d)(20\d{6}|\d{6})(?:_\d{1,2})?$")


def _date_from_stem_digits(url: str) -> str | None:
    """檔名結尾的 `YYYYMMDD` 或 `YYMMDD`（野村資產管理：`…261120_02.pdf`、`…20261106.pdf`）。"""
    m = _STEM_DIGITS.search(Path(urlparse(url).path).stem)
    if not m:
        return None
    raw = m.group(1)
    if len(raw) == 8:
        y, mo, d = int(raw[:4]), int(raw[4:6]), int(raw[6:])
    else:
        y, mo, d = 2000 + int(raw[:2]), int(raw[2:4]), int(raw[4:])
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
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


def _is_pdf_bytes(data: bytes) -> bool:
    """只認檔頭 `%PDF`：content-type 寫 pdf 但內容是錯誤頁的情形很常見。"""
    return data[:5] == b"%PDF-"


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
        r"""href=["'](/report/research/[^"']+\d{8}_\d+\.html)["'][^>]*>(.*?)</a>""",
        re.I | re.S,
    )
    title_re = re.compile(r"""<p[^>]*class=["'][^"']*\btitle\b[^"']*["'][^>]*>(.*?)</p>""", re.I | re.S)
    seen: set[str] = set()
    out: list[Candidate] = []
    for listing in DIR_LISTINGS:
        try:
            html = http.get_text(listing)
        except httpx.HTTPError:
            # 單一列表失敗不整源放棄
            continue
        for path, anchor in article_re.findall(html):
            if path in seen:
                continue
            seen.add(path)
            article = _abs("https://www.dir.co.jp", path)
            pdf = article[:-5] + ".pdf" if article.endswith(".html") else None
            # 列表的 <a> 包著標題、副標、日期；有 <p class="title"> 就只取它。
            tm = title_re.search(anchor)
            title = (
                _clean_text(tm.group(1) if tm else anchor)[:200]
                or path.rsplit("/", 1)[-1].replace(".html", "")
            )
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
        report_date=c.report_date or _published_date_from_html(html),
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
    # 這個網址會 301 到 global.nomura-am.co.jp；相對連結要以最終網址解析，否則組出 404。
    html, base = http.get_text_and_url(url)
    out: list[Candidate] = []
    for m in re.finditer(
        r"""href=["']([^"']+\.pdf[^"']*)["'][^>]*>([^<]{0,160})""",
        html,
        re.I,
    ):
        pdf = _abs(base, m.group(1))
        title = _clean_text(m.group(2)) or Path(urlparse(pdf).path).stem
        # 略過純媒體新聞稿檔名雜湊，保留 insights／cio 類
        low = pdf.lower()
        if "/media/pdf/" in low and "insight" not in title.lower() and "cio" not in title.lower():
            continue
        out.append(Candidate(
            source="nomura_am",
            title=title[:200].rstrip(":").strip(),
            article_url=url,
            pdf_url=pdf,
            report_date=_date_from_iso_text(title) or _date_from_dir_path(pdf) or _date_from_stem_digits(pdf),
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
        # 先用頁面宣告的發布日；沒有才從 URL／檔名的 month-year 推月初日，並標成近似。
        report_date = _published_date_from_html(html)
        approx = False
        if report_date is None:
            report_date = (
                _date_from_month_year_slug(article)
                or _date_from_month_year_slug(pdf)
                or _date_from_month_year_slug(title)
            )
            approx = report_date is not None
        out.append(Candidate(
            source="bofa_institute",
            title=title,
            article_url=article,
            pdf_url=pdf,
            report_date=report_date,
            hint="bofa-article",
            date_approx=approx,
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
            report_date=_published_date_from_html(html),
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
        "name": "高盛",
        "code": "goldman_sachs",
        "token": "GS",
        "label": "Goldman Sachs Insights / Reports",
        "discover": discover_goldman_sachs,
        "resolve_pdf": resolve_goldman_sachs_pdf,
    },
    "dir": {
        "name": "大和總研",
        "code": "daiwa",
        "token": "DAIWA",
        "label": "大和總研（DIR）公開報告",
        "discover": discover_dir,
        "resolve_pdf": None,
    },
    "nomura_holdings": {
        "name": "野村控股",
        "code": "nomura",
        "token": "NMR",
        "label": "Nomura Holdings Media Room",
        "discover": discover_nomura_holdings,
        "resolve_pdf": None,
    },
    "nomura_am": {
        "name": "野村資產管理",
        "code": "nomura",
        "token": "NMR",
        "label": "Nomura Asset Management Insights",
        "discover": discover_nomura_am,
        "resolve_pdf": None,
    },
    "bofa_institute": {
        "name": "美銀 Institute",
        "code": "bofa",
        "token": "BOFA",
        "label": "Bank of America Institute",
        "discover": discover_bofa_institute,
        "resolve_pdf": None,
    },
    "morgan_stanley": {
        "name": "摩根士丹利",
        "code": "morgan_stanley",
        "token": "MS",
        "label": "Morgan Stanley Ideas / Insights（公開 PDF 稀少）",
        "discover": discover_morgan_stanley,
        "resolve_pdf": None,
    },
    "jpmorgan": {
        "name": "摩根大通",
        "code": "jpmorgan",
        "token": "JPM",
        "label": "J.P. Morgan Insights（公開 PDF 稀少）",
        "discover": discover_jpmorgan,
        "resolve_pdf": None,
    },
    "ubs": {
        "name": "瑞銀",
        "code": "ubs",
        "token": "UBS",
        "label": "UBS Insights／Wealth reports（建議 --browser）",
        "discover": discover_ubs,
        "resolve_pdf": None,
    },
    "citi": {
        "name": "花旗",
        "code": "citi",
        "token": "CITI",
        "label": "Citi Insights / GPS（公開 PDF 稀少）",
        "discover": discover_citi,
        "resolve_pdf": None,
    },
}


def list_sources() -> list[tuple[str, str]]:
    return [(k, str(v["label"])) for k, v in SOURCES.items()]


# NAS 研報匯入資料夾（`\\192.168.1.100\投資研究處\02.研究資源\研報自動匯入`，見
# deploy/systemd/mount-nas-research）的可寫掛載點。同步用的 /mnt/nas-research 是唯讀掛載，
# 寫不進去，所以另掛一個可寫的；落在 `外資公開研究/<來源>/` 底下，同步殼的 rsync 遞迴會一起帶走。
DEFAULT_NAS_MOUNT = Path("/mnt/nas-research-rw")
DEFAULT_OUT_DIR = DEFAULT_NAS_MOUNT / "外資公開研究"


def default_out_dir() -> Path:
    """落地目錄：環境變數 PUBLIC_RESEARCH_OUT 優先，否則是 NAS 匯入資料夾底下的 `外資公開研究/`。"""
    raw = os.environ.get("PUBLIC_RESEARCH_OUT", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_OUT_DIR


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


def _month_bounds(day: str) -> tuple[str, str]:
    d = date.fromisoformat(day)
    first = d.replace(day=1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first.isoformat(), (nxt - timedelta(days=1)).isoformat()


def filter_by_report_date(
    candidates: list[Candidate],
    *,
    since: str | None = None,
    until: str | None = None,
    keep_undated: bool = False,
) -> tuple[list[Candidate], int, int]:
    """依 report_date 篩選（含起迄日）。

    回傳 ``(留下的, 無日期數, 超出範圍略過數)``。無日期的候選預設略過（無法判斷新舊）；
    增量收錄用 ``keep_undated=True`` 留下，靠下載紀錄去重。近似日期以整個月份比對。
    """
    if not since and not until:
        return candidates, 0, 0
    kept: list[Candidate] = []
    undated = 0
    out_of_range = 0
    for c in candidates:
        if not c.report_date or not _DATE_ISO.fullmatch(c.report_date):
            undated += 1
            if keep_undated:
                kept.append(c)
            continue
        lo, hi = _month_bounds(c.report_date) if c.date_approx else (c.report_date, c.report_date)
        if since and hi < since:
            out_of_range += 1
            continue
        if until and lo > until:
            out_of_range += 1
            continue
        kept.append(c)
    return kept, undated, out_of_range


@dataclass
class FetchResult:
    landed: int = 0
    skipped: int = 0
    duplicates: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def download_candidates(
    http: HttpClient,
    candidates: list[Candidate],
    out_dir: Path,
    *,
    store: StateStore,
    force: bool = False,
    log: Callable[[str], None] = print,
    cancel: Callable[[], bool] | None = None,
) -> FetchResult:
    """逐篇下載到 ``out_dir/<來源>/``，每篇落地後立刻寫下載紀錄。

    去重兩層：同一網址已成功就略過；內容（sha256）與已落地的檔相同也不再寫一份。
    """
    result = FetchResult()

    for c in candidates:
        if cancel and cancel():
            result.cancelled = True
            break
        key = c.key
        if not force and store.is_done(key):
            result.skipped += 1
            continue

        resolve: ResolveFn | None = SOURCES.get(c.source, {}).get("resolve_pdf")  # type: ignore[assignment]
        pdf_url = c.pdf_url
        if resolve is not None:
            try:
                pdf_url = resolve(http, c)
            except httpx.HTTPError as exc:
                result.failed += 1
                result.errors.append(f"{c.source}: 解析 PDF 失敗 {c.article_url}: {exc}")
                store.record(key, {"status": "fail", "source": c.source, "error": f"resolve: {exc}"})
                continue
        if not pdf_url:
            result.failed += 1
            result.errors.append(f"{c.source}: 找不到 PDF：{c.title or c.article_url}")
            store.record(key, {"status": "fail", "source": c.source, "error": "no-pdf"})
            continue

        try:
            if c.needs_browser:
                if http.browser is None:
                    raise RuntimeError("此來源需要 --browser（CloakBrowser）")
                data = http.browser.download_pdf_click(c.article_url, pdf_url)
            else:
                data, _ctype = http.get_bytes(pdf_url)
        except Exception as exc:  # Playwright TimeoutError 等不在 httpx 系譜
            result.failed += 1
            result.errors.append(f"{c.source}: 下載失敗 {pdf_url}: {exc}")
            store.record(key, {"status": "fail", "source": c.source, "pdf_url": pdf_url, "error": str(exc)})
            continue

        if not _is_pdf_bytes(data):
            result.failed += 1
            result.errors.append(f"{c.source}: 內容不是 PDF {pdf_url}")
            store.record(key, {"status": "fail", "source": c.source, "pdf_url": pdf_url, "error": "not-pdf"})
            continue

        digest = _sha256(data)
        meta = {
            "source": c.source,
            "title": c.title,
            "report_date": c.report_date,
            "date_approx": c.date_approx,
            "pdf_url": pdf_url,
            "sha256": digest,
            "bytes": len(data),
        }
        existing = store.path_for_sha(digest)
        if existing and not force and (out_dir / existing).is_file():
            result.duplicates += 1
            store.record(key, {**meta, "status": "ok", "path": existing, "duplicate": True})
            log(f"[dup] {c.source}\t{existing}\t{c.title}")
            continue

        dest_dir = out_dir / c.source
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / nas_filename(c, pdf_url, sha256=digest)
        if dest.exists() and _file_sha256(dest) != digest:
            dest = dest_dir / nas_filename(c, pdf_url, sha256=digest, suffix=f"_{digest[:8]}")
        rel = dest.relative_to(out_dir).as_posix()
        if not (dest.exists() and _file_sha256(dest) == digest):
            # 點開頭的暫存名：同步殼的 rsync 用 --exclude='.*'，寫到一半的檔不會被搬走入庫。
            part = dest_dir / f".{dest.name}.part"
            part.write_bytes(data)
            part.replace(dest)
        store.record(key, {**meta, "status": "ok", "path": rel})
        result.landed += 1
        log(f"[ok] {c.source}\t{rel}\t{c.title}")

    return result


@dataclass
class SourceDiscovery:
    source: str
    candidates: list[Candidate]
    found: int = 0
    error: str | None = None


def discover_sources(
    http: HttpClient,
    sources: list[str],
    *,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    keep_undated: bool = False,
    enrich_titles: bool = False,
    log: Callable[[str], None] = print,
    cancel: Callable[[], bool] | None = None,
) -> tuple[list[SourceDiscovery], bool]:
    """逐來源找候選並套日期窗與篇數上限。回傳 ``(各來源結果, 是否被取消)``。

    有日期窗時發現階段不先截斷（用 DISCOVER_CAP_WITH_DATE），篩完再依 limit 截。
    """
    date_window = bool(since or until)
    discover_limit = DISCOVER_CAP_WITH_DATE if date_window else limit
    out: list[SourceDiscovery] = []
    for sid in sources:
        if cancel and cancel():
            return out, True
        meta = SOURCES[sid]
        log(f"== {sid}（{meta['label']}）==")
        try:
            candidates = meta["discover"](http, limit=discover_limit)  # type: ignore[operator]
        except Exception as exc:
            msg = f"發現階段失敗：{exc}"
            log(f"  {msg}")
            out.append(SourceDiscovery(sid, [], 0, msg))
            continue
        found = len(candidates)
        log(f"  發現 {found} 篇候選")
        if date_window:
            candidates, undated, oor = filter_by_report_date(
                candidates, since=since, until=until, keep_undated=keep_undated,
            )
            log(f"  日期篩選後 {len(candidates)} 篇（無日期 {undated}、範圍外 {oor}）")
        if limit is not None and len(candidates) > limit:
            candidates = candidates[:limit]
            log(f"  依上限截成 {len(candidates)} 篇")
        if enrich_titles and sid == "dir":
            enriched = []
            for c in candidates:
                if cancel and cancel():
                    return out, True
                enriched.append(enrich_dir_title(http, c))
            candidates = enriched
        out.append(SourceDiscovery(sid, candidates, found, None if found else "找不到任何文章"))
    return out, False


def record_discovery_health(store: StateStore, results: list[SourceDiscovery]) -> None:
    for r in results:
        store.record_source_run(r.source, ok=r.error is None, error=r.error, found=r.found)


def record_download_health(store: StateStore, source: str, result: FetchResult) -> None:
    done = result.landed + result.skipped + result.duplicates
    attempted = done + result.failed
    if attempted == 0:
        return
    ok = result.failed == 0 or done > 0
    store.record_source_run(
        source,
        ok=ok,
        error=result.errors[0] if result.errors else None,
        landed=result.landed,
        failed=result.failed,
    )


def candidate_id(c: Candidate) -> str:
    """預覽清單裡一篇候選的穩定 id（網址雜湊）。"""
    return hashlib.sha1(c.key.encode("utf-8")).hexdigest()[:16]


def preview_item(c: Candidate, store: StateStore) -> dict[str, object]:
    """預覽清單的一列：候選本身加上它在下載紀錄裡的狀態。"""
    entry = store.entry(c.key)
    if entry and entry.get("status") == "ok":
        status, path = "done", entry.get("path")
    elif entry and entry.get("status") == "fail":
        status, path = "failed", None
    else:
        status, path = "new", None
    return {
        "id": candidate_id(c),
        "source": c.source,
        "title": c.title,
        "report_date": c.report_date,
        "date_approx": c.date_approx,
        "url": c.pdf_url or c.article_url,
        "status": status,
        "path": path,
        "error": entry.get("error") if status == "failed" and entry else None,
    }


@dataclass
class RunOptions:
    """CLI 一輪下載的參數。"""

    sources: list[str]
    out_dir: Path
    state_dir: Path = field(default_factory=lambda: DEFAULT_STATE_DIR)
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
    duplicates: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False


def cloakbrowser_available() -> bool:
    try:
        import cloakbrowser  # noqa: F401
        return True
    except ImportError:
        return False


def check_out_dir(out_dir: Path) -> str | None:
    """落地目錄存在且可寫就回 None，否則回錯誤說明（NAS 沒掛上時最常見）。

    NAS 已掛上、只差 `外資公開研究/` 子資料夾時自動建立；掛載點本身不在就不建，
    免得在本機磁碟上建出同名目錄、檔案靜靜落在本機。
    """
    if not out_dir.is_dir() and out_dir.parent.is_dir() and os.path.ismount(out_dir.parent):
        try:
            out_dir.mkdir()
        except OSError:
            pass
    if not out_dir.is_dir():
        return f"落地目錄不存在：{out_dir}"
    probe = out_dir / f".write-probe-{os.getpid()}"
    try:
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        return f"落地目錄不可寫：{out_dir}（{exc}）"
    return None


def _summarize(
    totals: FetchResult,
    *,
    log: Callable[[str], None],
    discovery_errors: list[str],
) -> RunSummary:
    errors = discovery_errors + totals.errors
    log(
        f"完成：新落地 {totals.landed}、已有 {totals.skipped}、內容重複 {totals.duplicates}、失敗 {totals.failed}"
        + ("（已取消）" if totals.cancelled else "")
    )
    for err in errors[:30]:
        log(f"  ! {err}")
    if len(errors) > 30:
        log(f"  ! …另有 {len(errors) - 30} 則錯誤")
    done = totals.landed + totals.skipped + totals.duplicates
    if totals.cancelled:
        rc = 0 if totals.landed else 1
    elif done == 0 and (totals.failed > 0 or discovery_errors):
        rc = 1
    else:
        rc = 0
    return RunSummary(
        rc=rc,
        landed=totals.landed,
        skipped=totals.skipped,
        duplicates=totals.duplicates,
        failed=totals.failed,
        errors=errors,
        cancelled=totals.cancelled,
    )


def download_by_source(
    http: HttpClient,
    candidates: list[Candidate],
    out_dir: Path,
    *,
    store: StateStore,
    force: bool = False,
    log: Callable[[str], None] = print,
    cancel: Callable[[], bool] | None = None,
) -> FetchResult:
    """依來源分組下載，每個來源各記一次健康度；回傳合計。"""
    totals = FetchResult()
    groups: dict[str, list[Candidate]] = {}
    for c in candidates:
        groups.setdefault(c.source, []).append(c)
    for sid, group in groups.items():
        if cancel and cancel():
            totals.cancelled = True
            break
        log(f"== 下載 {sid}：{len(group)} 篇 ==")
        r = download_candidates(http, group, out_dir, store=store, force=force, log=log, cancel=cancel)
        record_download_health(store, sid, r)
        totals.landed += r.landed
        totals.skipped += r.skipped
        totals.duplicates += r.duplicates
        totals.failed += r.failed
        totals.errors.extend(r.errors)
        if r.cancelled:
            totals.cancelled = True
            break
    return totals


def run_download(
    opts: RunOptions,
    *,
    log: Callable[[str], None] = print,
    cancel: Callable[[], bool] | None = None,
) -> RunSummary:
    """CLI：找候選後全部下載（dry_run 只列出）。"""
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
    if not opts.dry_run:
        problem = check_out_dir(opts.out_dir)
        if problem:
            log(problem)
            return RunSummary(rc=2, errors=[problem])

    store = StateStore(opts.state_dir, legacy_out_dir=opts.out_dir)
    if since or until:
        log(f"日期範圍：{since or '…'} ～ {until or '…'}（含當日；無日期候選會略過）")

    browser: CloakBrowserSession | None = None
    if opts.browser:
        browser = CloakBrowserSession(headless=not opts.headed, delay=opts.delay)
    try:
        with HttpClient(delay=opts.delay, browser=browser) as http:
            results, cancelled = discover_sources(
                http, opts.sources, since=since, until=until, limit=opts.limit,
                enrich_titles=opts.enrich_titles, log=log, cancel=cancel,
            )
            record_discovery_health(store, results)
            discovery_errors = [f"{r.source}: {r.error}" for r in results if r.error]
            candidates = [c for r in results for c in r.candidates]
            if opts.dry_run:
                for c in candidates:
                    via = "browser-click" if c.needs_browser else "http"
                    mark = "≈" if c.date_approx else ""
                    log(f"[dry-run] {c.source}\t{mark}{c.report_date or '-'}\t{via}\t{c.key}\t{c.title}")
                return _summarize(FetchResult(cancelled=cancelled), log=log, discovery_errors=discovery_errors)
            totals = FetchResult(cancelled=cancelled)
            if not cancelled:
                totals = download_by_source(
                    http, candidates, opts.out_dir, store=store, force=opts.force, log=log, cancel=cancel,
                )
    finally:
        if browser is not None:
            browser.close()
    return _summarize(totals, log=log, discovery_errors=discovery_errors)


def run_incremental(
    sources: list[str],
    *,
    out_dir: Path,
    state_dir: Path,
    lookback_days: int = 14,
    limit_per_source: int = 30,
    delay: float = 1.0,
    today: date | None = None,
    log: Callable[[str], None] = print,
    cancel: Callable[[], bool] | None = None,
) -> RunSummary:
    """增量收錄：每個來源從上次成功日往前留幾天重疊開始找，只下載還沒落地的。

    排程與 `--incremental` 共用。無日期的候選照收（靠下載紀錄去重），不開瀏覽器。
    """
    unknown = [s for s in sources if s not in SOURCES]
    if not sources or unknown:
        msg = f"未知來源：{', '.join(unknown)}" if unknown else "未選來源"
        log(msg)
        return RunSummary(rc=2, errors=[msg])
    problem = check_out_dir(out_dir)
    if problem:
        log(problem)
        return RunSummary(rc=2, errors=[problem])
    store = StateStore(state_dir, legacy_out_dir=out_dir)
    today = today or date.today()
    totals = FetchResult()
    discovery_errors: list[str] = []
    with HttpClient(delay=delay) as http:
        for sid in sources:
            if cancel and cancel():
                totals.cancelled = True
                break
            since = incremental_since(store.health_of(sid), today=today, lookback_days=lookback_days)
            log(f"增量：{sid} 從 {since} 起")
            results, cancelled = discover_sources(
                http, [sid], since=since, keep_undated=True, log=log, cancel=cancel,
            )
            record_discovery_health(store, results)
            discovery_errors.extend(f"{r.source}: {r.error}" for r in results if r.error)
            if cancelled:
                totals.cancelled = True
                break
            found = [c for r in results for c in r.candidates]
            fresh = [c for c in found if not store.is_done(c.key)]
            totals.skipped += len(found) - len(fresh)
            if len(fresh) > limit_per_source:
                log(f"  新文章 {len(fresh)} 篇，依上限只下載 {limit_per_source} 篇")
                fresh = fresh[:limit_per_source]
            if not fresh:
                log("  沒有新文章")
                continue
            r = download_by_source(http, fresh, out_dir, store=store, log=log, cancel=cancel)
            totals.landed += r.landed
            totals.skipped += r.skipped
            totals.duplicates += r.duplicates
            totals.failed += r.failed
            totals.errors.extend(r.errors)
            if r.cancelled:
                totals.cancelled = True
                break
    return _summarize(totals, log=log, discovery_errors=discovery_errors)


def list_landed_files(store: StateStore, out_dir: Path, *, limit: int = 200) -> list[dict[str, object]]:
    """最近落地的檔（新到舊），讀下載紀錄而不是掃 NAS 目錄。"""
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    entries = sorted(
        (e for e in store.downloads.values() if isinstance(e, dict) and e.get("status") == "ok" and e.get("path")),
        key=lambda e: str(e.get("at") or ""),
        reverse=True,
    )
    for e in entries:
        path = str(e["path"])
        if path in seen:
            continue
        seen.add(path)
        rows.append({
            "path": path,
            "source": e.get("source") or path.split("/", 1)[0],
            "title": e.get("title") or "",
            "report_date": e.get("report_date"),
            "date_approx": bool(e.get("date_approx")),
            "bytes": e.get("bytes"),
            "at": e.get("at"),
            "exists": (out_dir / path).is_file(),
        })
        if len(rows) >= limit:
            break
    return rows
