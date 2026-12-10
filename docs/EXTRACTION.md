# 抽取層現況

本檔描述 `app/services/extraction/` 與 `app/services/extract.py` **現在**的行為，是 `tests/test_docs_contract.py` 掃描的 living doc。程式碼註解裡的「§N」「診斷 #N」全部指本檔的章節與 §10 的編號，**不要重排**。

現行版面層是 v4（`EXTRACTION_VERSION = "ext-2026-09-18.v4"`）。改版後舊版本的研報由夜間回填（`report-mark-backfill.timer`，§9）重排；回填 unit 只裝在測試環境（辦公室主機），進度看管理後台管線分頁的抽取卡。

## 1. 一句話：文件模型是樞紐

把「PDF → 一個 `str`」換成「PDF → 帶版面結構的文件模型 ＋ 可量測的閱讀順序 ＋ 可回填的抽取版本」。`Document → Page → Block` 是整個抽取層的樞紐：切塊、欄位擷取、`full_text` 各自從它取自己要的東西，而 `full_text` 只是其中一個序列化 view（`app/services/extraction/model.py`）。圖表區塊（§13）是另一個 view：只進檢索片段，不進 `full_text`。

下游契約不變：`research_report.full_text` 仍是未清理的原始抽取文字，顯示一律走 `textnorm.clean_extracted()`；`report_chunk.content` 仍是 overlap merge 後的片段，不是全文子字串（`docs/ARCHITECTURE.md` §8）。

## 2. 抽取器選型與授權

| 抽取器 | 角色 | 授權 |
|---|---|---|
| `pdfplumber`（連帶 `pdfminer.six`、`pypdfium2`） | 版面層主軌（`EXTRACTOR=pdfplumber`） | MIT／BSD-3、Apache-2.0 |
| `pypdf` | 逐檔回退、docx 以外的舊路徑（`EXTRACTOR=pypdf`，程式預設） | BSD |
| `python-docx` | `.docx` 段落 | MIT |

**刻意不用 PyMuPDF**：AGPL-3.0／商用雙授權，而本站對外服務，AGPL 第 13 條的網路條款會被觸發（`pyproject.toml` 相依註解；`tests/test_license_guard.py` 守門）。也**不用 pypdf 的 layout 模式**：實測靜默吃掉最多 87% 字元。

程式預設是 `pypdf`；部署主機在 sync 鏈的環境檔設 `EXTRACTOR=pdfplumber`<!-- export-omit:begin -->（`deploy/systemd/report-mark-sync.env.example`）<!-- export-omit:end -->。批次不讀 repo 根 `.env`，**手動跑 `scripts/extract_all.py` 要自己帶 `EXTRACTOR=pdfplumber`**。`app/config.py` 的 `_extractor` 驗證器對未知值退回 `pypdf` 並警告，不讓 typo 靜默切換抽取路徑。

## 3. 文件模型 `Document` / `Page` / `Block`

`app/services/extraction/model.py`：

- `BlockType` 八類：`title`、`paragraph`、`table`、`figure_caption`、`header`、`footer`、`footnote`、`figure`。`DEFAULT_DROP = ("header", "footer")`。
- `figure`（圖表區塊，§13）放在 `Page.figures`，**不在 `Page.blocks`**：`blocks` 是 `full_text`、Block 索引、品質指標與頁首頁尾判定的共同來源，分開放才能保證 `serialize` 的輸出不受圖表區塊影響。取用走 `figure_texts(doc)`，回 `(page_no, 文字)`。
- 所有集合都是 `tuple`，浮點 bbox 不參與序列化，`serialize()` 是決定性的。
- **表格序列化為 markdown（`|` 分隔）**：`textnorm.clean_extracted` 的 `_RE_CJK_GAP` 只吃空白，會把 CJK 儲存格之間的空白全刪掉、欄界消失（§10 診斷 #5）。改用可見分隔符就穿得過去，且不必動 `clean_extracted`（動它要重切重嵌全部 chunk）。`tests/test_extraction_model.py` 釘住這個地基。
- `serialize_with_index(doc, drop)` 回 `(text, tuple[BlockSpan])`，`BlockSpan = (type, page_no, start, end)`，區塊間以兩個換行接。索引對序列化字串算，所以 pdfplumber 路徑的 `extract_text` 用 `normalize=False`。
- 空頁保留，`pages_failed` 才算得出來（§10 診斷 #2）。

## 4. 抽取門面與回退規則

`app/services/extract.py`：

```python
extract_text(path: Path, extractor: str | None = None) -> ExtractResult
```

- 呼叫端：`scripts/extract_all.py`、單篇入庫 `scripts/_ingest_core.py`（sync 與上傳 worker 共用）、回填 `scripts/backfill_extraction.py`；`scripts/ingest_all.py` 與 `scripts/tag_all_cli.py` 經快取讀。`extractor=None` 時讀 `get_settings().extractor`。
- `ExtractResult` 欄位：`file_hash`、`text`、`char_count`、`scanned`、`language`（`zh`／`en`／`mixed`／`unknown`）、`error`、`extractor`、`extraction_version`、`page_count`、`pages_failed`、`quality`、`blocks`、`figures`（圖表區塊，§13；不在 `text` 裡，pypdf 與 docx 路徑為空）。
- `MIN_TEXT_CHARS = 100`：`scanned = char_count < MIN_TEXT_CHARS`。
- **回退（逐檔）**：pdfplumber 拋例外、整份開不起來、或字數低於 `MIN_TEXT_CHARS` 才退回 pypdf，並在 `quality_flags` 記 `fallback_from` 與 `fallback_reason`（`error: …`／`below_min_chars`／`below_min_chars_both`）。刻意不做「兩邊字數比一比取多的」：原始字數比是假訊號（12 份樣本 11 份字元數逐字相等，差的是順序）。
- pypdf 路徑的逐頁例外不會無聲：失敗頁碼進 `pages_failed`，並填 `quality["pages_failed_ratio"]`。
- `.docx`：pypdf 模式用 `python-docx` 段落以單換行接；pdfplumber 模式每段一個 `paragraph` Block、單一 `Page`。`python-docx` 未安裝時回空字串或帶 `error` 的 Document。
- 版本識別在 `app/services/extraction/__init__.py`：`EXTRACTOR_NAME = "pdfplumber"`、`EXTRACTION_VERSION = "ext-2026-09-18.v4"`。**改動 `layout.py` 的排序或分類邏輯、`model.py` 的序列化、或 `quality.py` 的權重，就要 bump 這個字串**（圖表區塊不影響 `full_text`，它的改動不必 bump，既有研報用 §13 的 `--figures-only` 補）；回填腳本以「版本不等於目標」挑候選，bump 等於全庫重排。該 `__init__` 刻意不 import 子模組：`layout` 會拉進 pdfplumber／pdfminer.six，web 服務用不到。

版面層 `app/services/extraction/layout.py` 每頁依序做：

1. **取詞與相鄰詞合併**（v4）：`extract_words` 之後把同一行、水平間隙落在 (−1.5, 0.5) pt 的相鄰詞併回一個詞。券商 PDF 用空白字元做右對齊填充，填充空白覆蓋在數字上，pdfplumber 把「50,009.35」斷成「5」「0,009.35」；v3 全庫抽樣 30 份 277 頁，數值 token 有 16–64% 被切開（診斷 #10）。重疊超過 1.5pt 的是浮水印壓正文，不併。
2. **表格**：框線策略優先、文字對齊策略補無框線表。框線表通過驗收後再過兩道體檢（v4，診斷 #11）：同列框外 3–60pt 有數值詞達列數一半＝**殘缺**（YTD 整欄掉在框外）；含 3 個以上數值 token 的儲存格占比 ≥ 25%＝**欄位不足**（四個數值塞一格）。可疑的以合併後的詞在放寬後的區域重建（欄界＝正文列上沒有詞跨過、至少 4pt 寬的垂直空隙，表頭詞依中點歸欄），欄數變多才採用，否則整張退回文字流。刻意不用 pdfplumber 的文字策略重抽：它以字元定欄界，欄界會落在被填充空白切開的數字中間。
3. **圖區**（v4，診斷 #12）：`curves`、斜線（折線圖的資料段）、細長且高度不一的矩形（bar）以 12pt 格子聚成區域，至少 8 段小曲線或 5 支 bar 才算圖；區域內長度 ≤ 6 的 token 與數值 token（刻度、圖例、「Nov-24」）不進正文；其中的資料標籤另外組成圖表區塊（§13）。**刻意不取 `images`**：凱基美股個股頁整個側欄墊著一張點陣圖，取它會把目標價整排丟掉。
4. **欄偵測**（直方圖投影，最多 3 欄）：窄欄與詞數太少的欄併回鄰欄；數值占比 ≥ 70% 的欄、或寬度 < 20% 且數值占比 ≥ 50% 的窄欄，一律併回**左邊**的標籤欄（v4：分母排除單一英文字母，帶單位的 `6M`／`3.5x` 算數值——凱基美股個股頁的側欄數值欄實測 0.69 對門檻 0.70，差這一點就被判成獨立一欄）；最後用行級證據驗證每條溝槽：兩側都有字的行裡超過一半是連續穿過的，那是段落內部的稀疏帶不是欄界（大摩首頁右上角的短段落）。
5. **行與段落**：分行以詞的垂直中點對行的移動平均分群（v4，不比 `top`：中文標籤與拉丁數字字框高度不同，一個高字框的隱形符號會把整列拆成兩行）；段落依行距與左緣。
6. **分類**：頁首頁尾（版面帶＋跨頁重複，首頁那份標題保留）、標題（字級比 1.15）、註腳、圖說。

每頁的統計（`words_raw`、`words_merged`、`chart_words_dropped`、`tables_suspect`／`tables_retried`／`tables_rejected`、`figure_blocks`）加總進 `Document.meta["layout"]`，由 §5 寫進 `quality_flags`。這些步驟錯了不會拋例外，只會讓輸出「比較亂」，所以品質靠 §5 量、不靠例外；每個門檻的來由寫在 `layout.py` 的常數註解裡。

## 5. 品質指標

`app/services/extraction/quality.py` 是**唯一計算來源**，全部純程式、零 LLM（每檔一次 LLM 呼叫成本不成比例，且評分會變得不可重現）。

| 指標 | 定義 |
|---|---|
| `chars_per_page` | 抽出字元數 ÷ 頁數（下限常數 200） |
| `garbled_ratio` | 私用區 U+E000–F8FF 與 U+FFFD 的字元占比，偵測 CID 缺 ToUnicode |
| `pages_failed_ratio` | 頁級失敗數 ÷ 頁數 |
| `max_columns`、`multi_column_pages` | 版面欄數，界定「雙欄子集」 |
| `layout_coverage` | 文字 bbox 覆蓋的墨水格比例。`extract.py` 對每份 PDF 都開 pypdfium2 算（實測 32 頁多 0.4 秒，抽取本身 4.9 秒）；render 開不起來退回 `None`（docx 恆為 `None`）。抽樣 50 份的分布：p5 0.38–0.46、p25 0.60–0.69、中位 0.72——圖多的頁面天生偏低，絕對值要對著門檻讀 |
| `quality_score` | 權重 garbled 0.35、density 0.25、failed 0.25、coverage 0.15 的加權平均；**coverage 缺席時把它的權重拿掉重新正規化**，不白送滿分（沒算 coverage 的 v3 全庫 9,263 篇全部 ≥ 0.9、`needs_review` 零篇） |
| `words_merged_ratio`、`chart_words_dropped`、`tables_retried`、`tables_rejected` | 版面層統計（§4），不進分數、供稽核：合併率異常高＝該版型大量用填充空白；`tables_rejected` 多＝框線表體檢常失敗，去 `compare_extractors.py` 看 |
| `figure_blocks` | 圖表區塊數（§13），不進分數。`quality_flags` 有沒有這個鍵，也是 `--figures-only` 判斷「這篇補過圖表片段沒有」的依據 |

`Quality.as_flags()` 的鍵與 `research_report.quality_flags` 對齊。`store.needs_review(quality_score, pages_failed, review_min, flags)`：`pages_failed` 非空、分數低於 `EXTRACTION_REVIEW_MIN`（預設 0.6）、`layout_coverage` 低於 `EXTRACTION_REVIEW_MIN_COVERAGE`（預設 0.30，取在抽樣 p5 之下，標到的是「整塊漏抽」不是「圖多」）、或 `garbled_ratio` 高於 `EXTRACTION_REVIEW_MAX_GARBLED`（預設 0.02，v3 全庫只有 27 篇過線）即標記；分數或旗標 `None` 不算低分。總分是加權平均，單一嚴重缺陷會被稀釋（coverage 0.3 的檔總分仍有 0.89），所以逐項門檻不可省。**只標記不擋**。

## 6. 快取格式

`app/services/extraction/cache.py`：`data/extracted/<file_hash>.json`，一檔一筆。

- `RECORD_VERSION = 1`；紀錄鍵：`version`、`file_hash`、`file_name`、`file_path`、`text`、`char_count`、`scanned`、`language`、`error`、`is_admin`、`stock_code`、`company_name`、`source`、`report_date`、`report_type`、`extractor`、`extraction_version`、`page_count`、`pages_failed`、`quality`、`blocks`、`figures`。**`blocks` 只存索引不存 bbox**；`figures` 是 `[[page_no, 文字], …]`（§13），沒有這個鍵的舊紀錄視為空。
- 寫入原子：先寫 `.tmp` 再 `os.replace`。
- `iter_records` 依檔名排序；壞檔 yield `{"_unreadable": True, ...}` 不中斷。
- `strip_tables(text, blocks, expected_len)` 只刪 `table` 區間；長度或索引對不上時原樣回傳。`scripts/extract_takeaways.py` 用它把表格從摘錄 excerpt 拿掉，但 `text_sha256` 仍對 canonical 全文算。

## 7. `extraction_log` 與監控

`research.extraction_log`（`db/schema.sql`）：每個進過管線的 `file_hash` 一列，不管有無入 `research_report`（所以掃描檔、行政文件、非研報都查得到停在哪一道閘）。`file_names` 是陣列且累加不覆蓋（同內容不同檔名的情形實測 122 組）。

`stopped_at` 詞彙由 `store.STOPPED_AT` 與 schema 的 CHECK 逐字對齊：`ingested`、`skip_admin`、`scanned`、`not_research`、`extract_error`。`store.upsert_extraction_log` 在寫入前驗證。`scripts/ingest_all.py` 與單篇入庫（`scripts/_ingest_core.py`，sync 與上傳 worker 共用）的每一道閘都寫一列（`tests/test_extraction_log.py`）。

`research_report` 的七個抽取欄：`extractor`、`extraction_version`、`quality_score`、`quality_flags`、`page_count`、`pages_failed`、`needs_review`。

監控落點：`web/routers/monitor.py` 的 `/api/progress` 回 `extraction` 區塊（版本分布、`needs_review` 數、回填進度），查詢在 `web/stats_snapshot.py`、單一 UNION ALL；缺表時該區塊為 `null`，管理後台管線分頁的抽取卡（`frontend/src/features/admin/ops/pipeline/QualityCards.tsx`）降級而非整頁 500。

回填會改寫正典文字，`store.reanchor_takeaways` 重算摘錄錨點時錨不回的置 NULL（v3 回填實測 5,532 條摘錄掉了 15%，448／1,116 篇至少掉一條）。`backfill_extraction.py` 的總結列印「摘錄錨定 a/b（x%）」；補救走 `scripts/lost_anchors_to_delta.py --out data/takeaway_reanchor_delta.txt`，再 `scripts/extract_takeaways.py --hashes-file 該檔 --reextract`（每篇一次 LLM，可 `--limit` 分批）。

## 8. golden set 與評測

- 資料集 `eval/extraction_dataset.json`：21 份跨券商樣本，全部 `reviewed`。每案帶 `fields`（評等、目標價等欄位真值）、`order`（閱讀順序關鍵句）、`two_column`、`annotation_status`（`prefilled`／`draft`／`reviewed`）。其中 15 份是人工覆核；另外 6 份三欄版型（凱基美股個股 2、大摩 2、元大早報 2，`id` 以 `kgi-2344-`、`kgi-5289-`、`ms-`、`yuanta-morning-2024`／`20251231` 開頭）是模型草標、**另一個獨立模型**看覆核頁圖核對後改為 `reviewed`，不是人工——`annotator_notes` 以「AI 覆核」標明並列出改動與未決點，要升級為人工覆核時從那些未決點看起。已知歧義也寫在各案的 `annotator_notes`（大摩兩份沒有 Risk Reward 三欄頁；元大目次項要抄含頁碼的整行才唯一）。 <!-- export-omit -->
- 覆核輔助 `scripts/review_extraction_golden.py`：把每頁渲染成圖、框出 `order` 片段並標序號，同時標出找不到與出現多處的片段。順序層必須純人工，人工的部分是「看」不是翻 PDF 找句子。
- 評測 `scripts/eval_extraction.py`（唯讀，需 DB 取訊號；`--reviewed-only` 只吃覆核過的）：
  - `order_hit_rate`：句子經 `norm_for_match` 後在抽取文字裡找得到的比例。
  - `order_pair_acc`：命中句子兩兩配對，在抽取文字裡先後與 golden 一致的比例（另有 `order_pair_acc_within` 與 Kendall tau）。
  - 欄位 coverage 與 accuracy 分開看：只看 coverage 獎勵亂猜，只看 accuracy 獎勵什麼都不填。
  - 幻覺率：evidence span 錨不回原文的比例，`Anchor.method == "prefix"` 一律算錨不回。
- 比較兩份結果用 `scripts/eval_compare.py`（指標方向已登錄在 `METRIC_SPECS`；覆核樣本數不同的兩份不給結論）。<!-- export-omit:begin -->現行基準線是 `eval/baselines/` 裡 21 案的兩份：`extraction-pypdf-2026-09-18.json`（pypdf）與 `extraction-pdfplumber-2026-09-18.json`（版面層 v3）。<!-- export-omit:end -->
- 21 案實測：pypdf 配對 0.820／tau 0.641 → v3 0.947／0.894 → v4 0.949／0.899，命中率三者皆 1.0，欄位層與幻覺率不變。**順序指標量不到 v4 修的東西**（數字切開、表格欄位、側欄數值歸屬都在同一句之內），v4 的依據是 §10 診斷 #10–#13 的抽樣數字；順序評測在這裡的角色是「沒有退化」。

## 9. 比對工具、回填與回滾

改動抽取路徑之前先用兩支唯讀工具比對（前置第 1、2 步）：

1. `scripts/profile_corpus.py`：語料 profiling，不碰抽取路徑、不碰 DB、不碰 `data/extracted/`，輸出 `data/extraction/profile.jsonl`。
2. `scripts/compare_extractors.py`：pypdf 與 pdfplumber 並排比對，輸出自包含 HTML 供人工看 20 份。它是唯一能在改動抽取路徑之前發現「新抽取器在某類檔案上更差」的工具。

抽取器由 sync 鏈的環境檔切換（`/etc/default/report-mark-sync` 的 `EXTRACTOR=pdfplumber`，§2），既有語料靠回填跟上。

回填 `scripts/backfill_extraction.py`（`report-mark-backfill.timer` 01:00）：挑 `extraction_version` 不等於現行版本的研報，依 `report_date` 由新到舊、`--max-minutes` 限時（timer 給 240）、每篇一交易、原地更新不換 `report_id`、`store.reanchor_takeaways` 重算摘錄錨點與 `text_sha256`（摘錄不重跑 LLM）；新抽取器抽不出字則保留舊文只標版本與 `needs_review`。零 LLM，不取 `claude` 鎖，但會載 BGE-M3（上傳 worker 在回填跑的時候只掃描、不入庫）。「還有沒有要回填的」由 `extraction_version` 決定：全部跑完就是 no-op，由人手動 disable timer；bump `EXTRACTION_VERSION` 之後再 enable。

回滾：`EXTRACTOR=pypdf` 即回到 pypdf 路徑；已回填的列靠 `extraction_version` 可辨識，語料層可重跑。

## 10. 原始診斷紀錄

各項設計要解決的問題。編號被程式碼註解引用，不要重排：

| # | 症狀 | 根因 | 對應的設計 |
|---|---|---|---|
| 1 | 雙欄左右交錯、表格塌成數字串、頁首頁尾混進正文 | `pypdf.extract_text()` 無版面模型 | 版面層（§4）；12 份樣本去空白後順序相似度只有 0.275–0.884 |
| 2 | 「抽到 3 頁」與「抽到 30 頁」下游長得一樣 | 逐頁 `except: continue` 靜默吞頁 | `pages_failed` 與 `pages_failed_ratio`（§3、§5） |
| 3 | subset 字型缺 ToUnicode 回空或私用區亂碼 | 無編碼健檢 | `garbled_ratio`（§5）；實測亂碼率大於 2% 僅 26 筆 |
| 4 | 掃描檔是終點站，無回補路徑 | 無 OCR、無重抽佇列 | `extraction_log.stopped_at = scanned`（§7）；OCR 分支未做 |
| 4b | 三道入庫閘的落點只在 `if` 分支裡，沒有表記得 | 各自 `continue` | `extraction_log`（§7）；重構前 16,555 筆抽取對 15,089 列，1,466 筆中途蒸發 |
| 5 | 抽到的表格到 chunk 階段還原不回來 | `clean_extracted` 抹掉 CJK 間空白，同時抹掉欄界 | 表格改 markdown（§3） |
| 6 | 表格被切碎跨 chunk | `chunk_text` 純字元切法 | v4：markdown 表格依列切、每塊帶表頭、不套 overlap（§12） |
| 7 | 欄位擷取漏抽 | 截斷全文餵一次 LLM | 延後（E4「定位 → 局部擷取 → 錨回驗證」未做）；截斷只解釋 1.13% 的漏抽 |
| 8 | 換 parser 後無法針對性回填 | 抽取層沒有版本欄 | `extraction_version`（§7） |
| 8b | 快取無法承載同檔重抽 | append-only `all.jsonl` | per-hash 快取（§6） |
| 9 | 改動只能靠感覺 | 無標註集 | golden set（§8） |
| 10 | 數字被空白切開（「5 0,009.35」），忠實度數值比對與目標價證據錨不回 | 右對齊填充的空白字元覆蓋在數字上，pdfplumber 斷詞 | v4 相鄰詞合併（§4 步驟 1）；抽樣 30 份數值 token 被切率 16–64% → 0.3% |
| 11 | 框線表殘缺（YTD 整欄掉到框外）、欄位不足（四個數值塞一格）；側欄「標籤／數值」被判成兩欄，目標價與標籤分家 | 框線只圈到部分表格；數值欄擦邊通過欄偵測門檻 | v4 表格體檢與詞重建、數值側欄併回、溝槽驗證（§4 步驟 2、4）；抽樣 25 份 max_columns=3 的檔 25 → 7，餘下是三欄並排的無框線清單（元大外資／投信買賣超、凱基行事曆），不是誤判 |
| 12 | 圖表刻度與圖例（「50 40 30 20 10 0」「J a n」）進正文與 chunk，還把圖表頁判成三欄 | 版面層不知道哪裡是圖 | v4 圖區（§4 步驟 3） |
| 13 | 每篇尾端的據點地址、評等定義、免責聲明整段進 chunk；嚴格樣式命中 12,110 個 chunk | 頁首頁尾偵測只看版面帶與跨頁重複 | v4 跨文件樣板字典（§12） |
| 14 | 向量圖的資料標籤（季營收、EPS、營收比重）在 PDF 文字層裡，卻讀不到：檢索片段只剩圖說與軸標題 | 圖區（診斷 #12）把區內的數值 token 一律丟掉，刻度與資料標籤沒有分開 | 圖表區塊（§13）；抽樣 80 份有 17 份產生圖表區塊，共 78 個 |

## 11. 明確不做的事

| 不做 | 理由 |
|---|---|
| PyMuPDF | AGPL（§2） |
| pypdf layout 模式 | 靜默吃字 |
| MinerU／Docling／Marker 當主軌 | VLM 路線服務的是不到 1% 的檔案，且本機 CPU-only 跑不動 |
| 每家券商一支 parser | 只會累積不會刪除 |
| LLM 做 profiling 或評分 | 不可重現、成本不成比例 |
| 修 `clean_extracted` 的 CJK 空白邏輯 | 表格改走 markdown 就不需要；且它與 `content_norm` 沒有耦合（後者對應 `norm_for_match`） |
| 把 `is_admin` 與入庫閘不過的檔（框架預設下即 `is_research=false`，`doc_types.ingest_gate`）入庫 | 汙染檢索；改記 `extraction_log` |
| 抽取評測進 CI | 需要 DB 與真實 PDF，且與定時同步互搶批次資源 |
| 用 `images` 當圖區、用 pdfplumber 文字策略重抽可疑表格 | 前者把側欄底圖當圖、目標價整排消失；後者以字元定欄界，欄界落在被切開的數字中間（v4 實測，§4） |
| 樣板段落從 `full_text` 拿掉 | 閱讀頁與摘錄錨點都建立在完整正典文字上；樣板只是不進 chunk（§12） |

## 12. 切塊與樣板

**表格依列切**（`app/services/chunk.py`）：段落若整段都是 `|` 開頭的行就當 markdown 表格——依列裝到 `CHUNK_SIZE`，每塊重複表頭（首列＋分隔列），單列不切；表格塊不接前一塊的尾巴、也不把尾巴給下一塊。散文之間的 overlap 合併維持原樣（`reading/anchor.py` 的 head-drop 補償依賴它）。判定用內容不用 `blocks` 索引：入庫切的是 `clean_extracted` 之後的正典文字，索引是對原始序列化字串算的，位移對不上。v3 全庫 20,155 個以 `|` 開頭的 chunk 有 18,462 個沒有表頭。

**跨文件樣板字典**（`app/services/boilerplate.py`、`scripts/build_boilerplate.py`）：掃 `data/extracted/` 的 per-hash 快取，段落經 `norm_for_match` 取 hash，同一 `source` 下出現在 ≥ max(8, 0.5%·文件數) 篇、且橫跨 ≥ 3 個不同 `stock_code`（或出現在夠多沒有 `stock_code` 的總經／策略報告）的段落就是樣板，寫成 `data/boilerplate/<source>.json`（gitignored，一 source 一檔，原子寫入）。跨標的那條擋住單一公司的公司簡介。入庫端（`ingest_all.py`、`sync_new_reports.py`、`backfill_extraction.py`）切塊前 `strip_boilerplate(canonical, source)`；`full_text` 不動。**全部 fail-open**：字典不存在或壞掉不剔除；剔除後剩不到兩成就退回原文（否則全是樣板的檔會被當掃描檔跳過）。字典不進 sync 鏈，`make boilerplate` 手動重建：新券商上線、既有券商換版型時跑一次即可。

## 13. 圖表區塊

帶資料標籤的向量圖（長條、堆疊長條、圓餅），數字印在圖上、就在 PDF 文字層裡。版面層把每張圖「圖說到資料來源行之間」的詞另外組成一個 `figure` 區塊（`layout.py` 的 `_figure_blocks`），**只進檢索片段，不進 `full_text`**：`full_text` 一變，摘錄錨點就要重算（§7）。點陣圖與沒有資料標籤的折線圖不在範圍內——前者文字層沒有字，後者的數值只存在於線條的幾何形狀。

**一張圖的範圍**：圖區（§4 步驟 3）依「上方最近的圖說」歸組，同一個圖說底下的幾個圖區是同一張圖（分組長條會被聚成數個圖區）。範圍上起圖說、下到資料來源行；類別軸標籤、圖例、最高那支 bar 的資料標籤常落在圖區 bbox 之外，靠這個範圍收進來。沒有圖說或資料來源行時用固定外擴。表格內的詞與直排字不取。

**刻度與資料標籤分開**：左右緣對齊成一欄、或位於最下面一列，至少 3 個、數值等差且位置等距的是座標軸刻度，不輸出。排成一列或一欄、嚴格遞增的年份是類別軸，不當資料。

**類別對齊**：在圖的下半部找類別軸那一列（帶數字的短標籤如 `1Q24`、`2026F`，或年份列），資料標籤的 x 中點離最近類別不超過類別間距的 0.4 倍才算對上；對上的比例達 80% 才輸出「類別：數值」，同一類別的數值由上到下排（堆疊長條的序列歸屬靠顏色，文字層沒有，不輸出）。對不上——圓餅圖、橫條圖、沒有類別軸的圖——就只列出圖例與圖上的數值，並標明「未對應類別」，不硬配。

區塊文字以 `【圖表】`（`model.FIGURE_MARK`）開頭，首行是圖說與副標，之後是圖例、數值、資料來源行；不含空行，項目之間用「、」分隔。資料標籤少於 2 個（沒有圖說時少於 4 個）不產生區塊。算圖表區塊時拋例外只記 log，該頁的正文不受影響。

**切塊**（`app/services/chunk.py`）：`chunk_figures` 一張圖一塊、不套 overlap，超過 `CHUNK_SIZE` 依行切、每塊重複首行；`chunk_document(正文, figures)` 把圖表片段接在正文片段**之後**，所以正文片段的內容與 `chunk_index` 和沒有圖表時相同。入庫端（`_ingest_core.py`、`ingest_all.py`、`backfill_extraction.py`）都走 `chunk_document`；正文切不出片段的檔不會只靠圖表片段入庫。`report_chunk` 沒有型別欄，圖表片段靠開頭的 `【圖表】` 辨識；它不在正典文字裡，錨不回全文。

**既有研報補圖表片段**：

```bash
uv run python scripts/backfill_extraction.py --figures-only --dry-run
uv run python scripts/backfill_extraction.py --figures-only --max-minutes 240
```

挑「已是現行版本、`extractor = pdfplumber`、`quality_flags` 沒有 `figure_blocks` 鍵」的研報，由新到舊、每篇一交易、`--max-minutes` 到點收手。每篇只重跑版面層、只嵌入圖表片段：刪掉該篇以 `【圖表】` 開頭的舊片段，新片段從現有最大 `chunk_index` 之後追加，再把 `figure_blocks` 寫進 `quality_flags`（沒有圖表的寫 0）並更新快取的 `figures`。**不寫 `full_text`、不動既有片段的 `id` 與 `chunk_index`、不重錨摘錄、不上傳原檔**。可重跑：有 `figure_blocks` 鍵的不再挑，全部補完就是 no-op。重抽的全文若與庫內不同只在總結列計數，不改寫。它是同一支腳本，上傳 worker 一樣會偵測到並讓路（§9）；timer 的 unit 不帶這個旗標，補圖表片段由人手動跑。版本不是現行的研報走一般回填，重排時圖表片段一起產生。

抽樣 80 份（687 頁）：版面層 0.10 秒／頁，17 份產生圖表區塊、共 78 個區塊 79 個片段（平均 227 字）、40 個區塊對上類別。17 份跨券商樣本加上圖表區塊前後，`full_text` 與 Block 索引逐字相同。
