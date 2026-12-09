# AGENTS.md

Coeus（券商研報平台）——給券商單租戶、部署在自己環境的研報框架：PDF/docx 抽字 → LLM（`gpt-6-luna`）標註 → BGE-M3 嵌入 pgvector → 語意檢索／RAG 問答／觀點雷達／每日簡報／閱讀頁。機構專屬的設定在 profile（`profiles/<名稱>/`，載入與驗證在 `app/profile.py`），祕密與部署層設定走環境變數；部署形態是容器映像＋docker compose（`docs/CONTAINER_DEPLOYMENT.md`）。框架名是 Coeus；改名前的舊名 `report-mark` 刻意留在執行期識別碼（`REPORT_MARK_*` 環境變數、`report_mark_*` 指標、`report-mark-*` 的 unit、容器與路徑、映像與 compose 專案名、`report-mark/feature-flags` 匯出格式、LLM 請求的 User-Agent），已部署的主機與外部監控都認它，不跟著改名。<!-- export-omit:begin -->廷豐是第一個 profile（`profiles/tingfong/`，也是預設 profile）與現行的兩台主機部署，規則集中在下面的「廷豐部署」。`deploy/`、`scripts/`、`ops_agent/` 每個檔案屬框架或廷豐主機層，列在 `deploy/OWNERSHIP.toml`。Repo 目錄是 `report-mark`，GitHub 是 `FPI-TW/coeus`。<!-- export-omit:end -->

本檔是給貢獻者與 AI 代理的**唯一**指引檔（repo 刻意不放 CLAUDE.md，不要新增）。這裡只列鐵律、改動連動與陷阱；模組地圖與「刻意」設計的完整出處在 `docs/ARCHITECTURE.md`，管線與 API 契約在 `docs/WORKFLOW.md`，容器部署在 `docs/CONTAINER_DEPLOYMENT.md`<!-- export-omit:begin -->，廷豐主機的部署與維運程序在 `docs/production_resilience.md`<!-- export-omit:end -->。

- 回覆使用者一律繁體中文；不加裝飾性 emoji。
- 動任何標記「刻意」的設計前，先讀該處的 docstring 或註解（`docs/ARCHITECTURE.md` §10 只索引主要幾項，不是完整清單）。

<!-- export-omit:begin -->
## 廷豐部署（`profiles/tingfong` 的兩台主機）

本段是廷豐 profile 現行部署的規則：兩台主機、它們的資料與部署產物，以及主機層附加元件（`deploy/OWNERSHIP.toml` 的 `tingfong_host`）。**在辦公室主機上工作（含所有 worktree）一律適用**，做的是框架的工作也一樣；其他券商的容器部署不受本段約束、由各自的部署方決定。

### 環境角色與資料安全

| 角色 | 主機 | DB | 名稱裡的歷史命名（保留不改，不代表角色） |
|---|---|---|---|
| 正式 | EC2（`research.tingfong.com`） | RDS | CloudFormation stack 與 RDS 的 `report-research-staging*`、`deploy/ops/services.staging.toml`、`report-mark-ops-agent-staging.service`、`OPS_AGENT_ENVIRONMENT=staging` |
| 開發與測試（文件稱「測試環境」） | 辦公室主機，即本機（`research.kashionzarchive.com`） | 容器 `report-mark-postgres`（`localhost:5436/research`），**有真實資料** | `deploy/ops/services.prod.toml`、`OPS_AGENT_ENVIRONMENT` 的預設值 `production`；程式、註解與較舊文件裡的「生產」「本機生產庫」多指這台 |

- 要部署、安裝 unit 或改主機上的資料時，目標主機不明確就先問：使用者給了 hostname，或明說「正式（EC2）」「測試（辦公室主機）」就照做；只說「staging」「生產」「production」這類歷史用字時視為不明確。不要從資源名、catalog 檔名、環境變數值或文件用字推斷。唯讀查證與文件工作不必問。站序是 devdb 演練 → 測試 → 正式，每站先備份（測試環境 `make db-backup`，正式環境 RDS 手動快照），步驟見 `docs/production_resilience.md`「部署順序」。
- **預設 DB 是真實資料**：沒設 `REPORT_MARK_DB_URL` 時連 `localhost:5436/research`（`app/services/db.py`）。在辦公室主機上，沒有 `.env` 的 worktree 也會連到它；pytest 不保證先載入 `.env`，要指定別的庫就在命令列設 `REPORT_MARK_DB_URL=…`。
- 對已有資料的庫做 migration 要 `CONFIRM=<host:port/db>`（逐字）。`make schema`、`make db-backup`、`make ingest-lowio` 走 `docker exec`，只適用 DB 在容器裡的主機；正式環境（RDS）改跑 `REPORT_MARK_MIGRATE_CONFIRM=<host:port/db> uv run alembic upgrade head`。
- 在 EC2 安裝 `deploy/systemd/` 的 unit 一律用 `deploy/install_units.sh`，不要 `sudo cp`（理由見改動對照表的 `deploy/systemd/` 列）。
- **破壞性操作先問**：下列 target 除非使用者明確要求，否則不要跑；任何 TRUNCATE／DROP 前先問。
  - `make reset-db`：`TRUNCATE … CASCADE` 會沿 FK 連帶清空 `report_takeaway`、`report_signal`（不可重建、在備份清單內），沒有確認提示。
  - `make clean-data`：刪 `data/extracted`（全語料抽取快取）與 `data/tags`（LLM 標註結果），重建要重付 LLM 費用。
  - `make ingest-lowio`：`fsync=off`，SIGKILL 後不還原；處置 `make restore-durability`。
- **共用工作樹**：`git add <path>`，不用 `-A`／`.`（他人有 WIP）。辦公室主機的主 checkout 同時是測試環境的部署目錄；worktree 不是。
- **開發不等於部署**：可在工作樹執行測試與建置（含 `make build-web`）；安裝到系統目錄、更新部署產物及重啟部署服務（例如 `report-mark-web.service`），僅在使用者已授權部署至明確目標時執行。主 checkout 同時是部署目錄，在其中建置前端會更新部署產物，須按部署操作處理（`frontend/dist` 不存在時 SPA 回 503）。部署程序見 `docs/production_resilience.md`。

### 部署現況

部署、啟停元件、調整功能旗標或確認主機狀態前，先讀 `docs/DEPLOYMENT_STATUS.md` 的最後紀錄與待確認事項，再到目標主機核對；更新現況記錄也寫在該文件。

### 主機維運（沒註明主機的條目兩個環境通用）

- 部署、安裝、停用與站序的程序在 `docs/production_resilience.md`；EC2 的基礎設施在 `deploy/aws/README.md`（全文沿用 staging 這個歷史命名）。真相來源在 `deploy/`，不是機器上的 `/etc`。
- sync 鏈（各段見 `docs/WORKFLOW.md`「生產同步鏈」）：摘要／標題／摘錄吃 `--hashes-file`，**不可改成 `--since-days`**（濾的是 `report_date`，會漏掉大半新入庫的研報）；訊號與標題積壓的 `--limit`（`SYNC_SIGNAL_LIMIT`、`SYNC_TITLE_BACKLOG_LIMIT`）是安全機制不是效能旋鈕。
- 補救：單篇失敗用 `scripts/failures_to_delta.py` 轉 delta 重放，不要 `--all-local`；整段中止時照 log 印出的指令重放，這時 `failures_to_delta.py` 與 `--all-local` 都不可用（何時才用 `--all-local` 等各情境見 `docs/WORKFLOW.md` 與 `docs/production_resilience.md`「整批中止後的重放」）。
- 健康判定打 `/healthz`（只探 DB，回應只有 `status` 一鍵是釘死的），不看 `systemctl is-active`；oneshot 是否跑過用 `scripts/verify_oneshot_ran.sh`，不看 `Result=success`。**本機 `/healthz` 綠不代表外網連得到**（邊緣故障的處置見 `docs/EXTERNAL_ACCESS.md`）。
- 探針（`scripts/check_*_health.sh`）只回報事實（刻意不用 `uv run`、不 import `app.*`），`scripts/incident_handler.sh` 做去重與 RESOLVED；同一個退出碼在不同探針意思不同，改探針或 `INCIDENT_HOLD_EXIT_CODES` 前先讀各探針檔頭的退出碼契約。
- `研報自動匯入/` 唯讀。
<!-- export-omit:end -->

## 鐵律

- **分工**：Python 做所有決定性的事（解析、抽取、切塊、嵌入、儲存、檢索、錨定、聚合、窗期），LLM（`gpt-6-luna`）只做語意（標註、摘要、問答、訊號擷取）。研報以檔案 SHA256 `file_hash` 識別；各入口能不能續跑、重跑會不會覆寫，以該腳本的 docstring 為準（例如 `scripts/extract_all.py` 每次全量重抽並覆寫同 hash 的快取，`scripts/ingest_all.py` 跳過已入庫的 hash）。
- **不另建檢索**：新功能重用 `hybrid_search`／`retrieval_pipeline`。
- **fail-open**：派生功能（rerank、忠實度、追問、摘錄、agentic 補查）一律降級，不阻斷主流程。
- 市場代碼是框架固定的標準市場代碼（`TW US HK CN FX WTX MACRO GLOBAL CRYPTO`），對照在 `app/services/tagging.py`、由 `tests/test_tagging.py` 逐字釘住；<!-- export-omit:begin -->與 findb 對齊是廷豐 profile 的跨 repo 契約。<!-- export-omit:end -->profile 只能選使用者端的子集與改顯示名稱（`app/profile.py` 的 `[markets]`），標註 prompt 不變；`make align` 零 LLM 重對。

## 指令

```bash
uv sync                              # Python 3.11+；torch 為 CPU-only
[ -e .env ] || cp .env.example .env  # 只在新 checkout 建立，不要覆蓋既有 .env（主 checkout 的是部署設定）
                                     # 新建後務必改掉 REPORT_MARK_SESSION_SECRET 的佔位值（程式只擋空值，佔位字串會被當成真金鑰）
uv run python scripts/create_admin.py --username <Email>   # 套完 schema 後建第一位管理員（密碼互動輸入，不經 argv）
make setup                           # 相依 + pgvector 容器 + alembic upgrade head（空庫）
make schema CONFIRM=<host:port/db>   # 已有資料的庫做 migration：逐字確認目標（RDS 不適用，見「環境角色與資料安全」）
make schema-check                    # 嚴格 drift 比對（零＝0、有＝1）；既有庫導入見「改動對照表」
make schema-version                  # 只比 alembic 版本與程式 head（唯讀、不建暫存庫；0 一致／1 落後／2 超前或無法判斷／3 連不上）
make serve                           # :8097，無 --reload；改了 Python 要重啟這個行程
make serve-dev                       # --reload + SKIP_WARMUP=1，只綁 127.0.0.1
make serve-preview                   # 免登入看版面（DEV_NO_AUTH=1），另開 8098
make build-web                       # 建置 frontend/dist（SPA 契約測試需要）；在部署目錄執行＝更新部署產物

uv run pytest -q                     # 缺 frontend/dist 會紅（不是 skip）
SKIP_SPA_TESTS=1 uv run pytest -q    # 不想先 build 前端時
uv run ruff check .                  # E,F,I；120 字元；刻意不跑 ruff format
cd frontend && npm test              # vitest
cd frontend && npm run typecheck     # tsc --noEmit
cd frontend && npm run lint          # eslint

make summaries / titles / takeaways / signals / brief   # 批次，都呼叫 LLM、以 flock 互斥
make db-backup / db-audit                                # 維運
make sync-once / freshness                               # 主機的 sync 鏈（sync-once 不經 unit、不載入 /etc/default/report-mark-sync；部署主機要跑一輪用 systemctl start report-mark-sync.service） # export-omit
make llm-blocked                     # LLM 批次跳過名單（唯讀；research.llm_task_failure）
make boilerplate                     # 重建跨文件樣板字典 data/boilerplate/（入庫切塊前剔除；零 LLM）
make estimate / backfill-status       # 首次導入的事前估價與分層回填進度（零 LLM；docs/WORKFLOW.md「首次導入」）
make up-edge / down-edge / edge-logs / edge-reload       # 對外 nginx + cloudflared（測試環境；EC2 用 apt 的 nginx） # export-omit
uv run python scripts/extract_all.py                     # 全語料三支：只在初次建庫或補歷史
uv run python scripts/tag_all_cli.py --workers 8
uv run python scripts/ingest_all.py
```

## 測試與 CI

- CI 四個 job 全為必要檢查（`.github/workflows/ci.yml`）：`前端測試（tsc + vitest）`（實際另跑 ESLint 與 vite build，並把 `frontend/dist` 傳給後端 job）、`後端測試（pytest）`（ruff＋pytest，SPA 測試對真 build 驗證）、`schema 契約（PostgreSQL）`（空庫 `alembic upgrade head`、單一 head、drift 自我一致、既有庫 stamp 演練，再以 `REPORT_MARK_REQUIRE_DB=1` 跑 DB 契約測試）、`secret 掃描（gitleaks）`。<!-- export-omit:begin -->另有非必要的 `交付打包驗證（make export）`：對 PR 的合併結果跑 `scripts/export_framework.py` 的完整驗證（含交付版自己的 pytest），「源頭綠、交付版紅」的回歸在這裡現形，見 `docs/FRAMEWORK_EXPORT.md`。<!-- export-omit:end -->**required check 名稱＝job 的 `name`**，分支保護在 GitHub 設定不在 repo；改了 `name` 沒同步改設定，PR 會永遠等一個不回報的 check。CI 只在 PR 的 base 是 `main`／`admin-v*-integration`／`ui-v*-integration`／`framework-v*-integration`、或 push 到 `main` 時跑；前端 job 失敗時後端 job 直接略過。
- async 測試一律 `unittest.IsolatedAsyncioTestCase`；**不用 pytest-asyncio**（未安裝、刻意不裝，`tests/test_dev_ergonomics.py` 守門）。
- 測試不連網、不載模型（CI 設 `HF_HUB_OFFLINE=1`）：LLM、嵌入一律用假物件；檔案 I/O 寫在暫存目錄（`tempfile`），不碰 repo 根的 `.env` 與 `data/`。給函式加參數時同步改假物件簽章——過期的假物件拋 `TypeError` 會被外層 `except` 吞掉，程式靜默走另一條路。
- 例外是 DB 契約測試（`tests/*_db.py`，加上 `tests/test_schema_constraints.py`、`tests/test_content_norm_equivalence.py`；都以 `REPORT_MARK_REQUIRE_DB` 決定能否 skip）：連得上 DB 就真的連（<!-- export-omit:begin -->預設連線是測試環境的真實資料庫，<!-- export-omit:end -->一律 rollback 不 commit），連不上就 skip；CI 的 schema job 設 `REPORT_MARK_REQUIRE_DB=1` 禁止 skip。**新增一支要在 `.github/workflows/ci.yml` 的 schema job 加一個步驟**：後端 job 沒有 DB，漏加時它在 CI 只會靜默 skip；清單由 `tests/test_ci_db_contract.py` 對帳（參照該旗標的測試檔與 schema job 執行的檔案必須逐支相同）。本機沒設 `REPORT_MARK_REQUIRE_DB` 時，有些測試連 `UndefinedColumn` 這類 SQL 錯誤也轉成 skip（例：`tests/test_review_db.py`），本機 skipped 不代表 SQL 正確。並發測試需真 commit 時，只在語料表與上傳表皆空的拋棄式庫執行，非空即 skip、`REQUIRE_DB=1` 時失敗。
- 測試旗標是「有值就算開」：`REPORT_MARK_REQUIRE_DB=0`、`SKIP_SPA_TESTS=0` 一樣生效，要關就 unset。一律用 `uv run pytest` 跑；`python tests/test_x.py` 會繞過 `tests/conftest.py` 對金鑰與 `data/` 狀態檔的中和。
- 端點走 HTTP 層測（`TestClient`），不直接呼叫 handler 物件。不要把函式夾在 `@router.*` 裝飾器與 handler 的 `def` 之間：裝飾器會套到那個函式上，端點回 422，直呼函式的測試照樣綠。把輔助函式集中放在所有路由之上只是排版慣例（既有註解會引用它），放在兩個完整的路由定義之間不會出錯；`tests/test_router_helpers.py` 對 `web/routers/` 每一支 router 做結構檢查：`_` 開頭的 callable 不得成為任何路由的 endpoint。
- **測試絕不可寫 repo 根的真實環境檔**：`finally` 擋得住例外、擋不住行程被殺，要驗載入行為餵 `tempfile`。`tests/conftest.py`（快照並還原 `.env`，變動即讓整個 session 失敗）與 `tests/test_env_loading.py` 是第二道防線，不是許可證。
- 任何預設寫進 repo 根 `data/` 的新狀態檔，要在 `tests/conftest.py` 以**賦值**（不是 `setdefault`）導向不存在的路徑或 `os.devnull`，比照 `LLM_BREAKER_FILE`、`LLM_USAGE_LOG`。回應隨查詢參數變的 TTL 快取走 `web/ttl_cache.py`（conftest 每題前後 `reset_all()`）；其他模組級快取要在 conftest 加每題前後的重設（比照 `web/routers/monitor.py` 與 `web/stats_snapshot.py` 的快取），否則測試互相污染。
- `tests/conftest.py` 刻意強制金鑰為空、端點不可達（測試不打付費 API：漏了假物件的呼叫在送出前就以 auth 失敗，而且可能被 fail-open 吞掉，所以要驗 LLM 行為的測試自己裝 `httpx.MockTransport` 或 patch 呼叫層）；要驗預設值的測試自己移除該鍵。
- 帳號：`tests/conftest.py` 整個 session 把 `web.deps.accounts` 換成記憶體假帳號庫（`tests/fake_accounts.py`，預設一位 tester／testpass **管理員**），既有測試照常 POST `/login`。要驗一般使用者、停用、跨使用者隔離的測試用 `fake_accounts.install()` 換上自己的一份；只需要「已登入」用 `session_cookies()`。conftest 也預設把問答的擁有權檢查（`deps.conversation_is_foreign`／`deps.qa_is_foreign`）stub 成「不是別人的」，要驗 404 的測試自行覆寫。其他每題預設：功能旗標讀成「沒有 DB 覆寫」（所以 `ask.web_search` 關）、`deps.quota.charge` 放行不計數、追問建議與查詢規劃回空；預設的 tester 是管理員但**不是** super，測 super 限定端點要自己建帳號。改了 `app/services/accounts.py` 的語意要同步改假物件——`tests/test_accounts_db.py` 同一組情境兩邊各跑一次。
- 本機全綠不代表安全：抽取層 CJK 測試（`tests/test_extraction_layout.py` 的 CjkTests，用 weasyprint 渲染中文測試 PDF）缺字型時本機 skip，CI 以 `REPORT_MARK_REQUIRE_CJK=1` 封死。
- 授權守門 `tests/test_license_guard.py`：帶網路條款的 copyleft（AGPL／SSPL）一律紅，掃已安裝套件 metadata、`uv.lock` 名稱黑名單與 `frontend/package-lock.json`。紅了是換掉相依，不是加豁免。Dependabot 自動更新 PR 已停用，相依更新改由人工審查；更新 `torch` 時須確認 CPU-only wheel、FlagEmbedding／transformers 相容性並跑 eval，`@embedpdf/*` 必須整組升版並人眼驗證 PDF 選取與複製。
- 測試裡的假祕密用 `fixed-test-secret-` 開頭（`.gitleaks.toml` 的 allowlist 只認 `[0-9a-z]`），其他形狀在執行期組字串。gitleaks 以完整歷史掃所有遠端分支，誤報推上去後每個 PR 都會紅。例外要精確並寫明出處：已在歷史裡的假值用 `.gitleaksignore` 的完整 commit 指紋；不是祕密的參數名稱，照 `.gitleaks.toml` 的說明逐字加 stopword。不改寫歷史，也不以路徑放行（例如整個 `tests/`；`tests/test_secret_scan_config.py` 守設定）。
- 契約類測試（例如 `tests/test_docs_contract.py`、`tests/test_visibility_guard.py`、`tests/test_authz.py`；改了別處就紅的對帳或結構測試）：紅了是修程式或文件，不放寬 allowlist 或豁免清單。
- 評測（`eval/`）刻意不進 CI。改檢索或生成品質時前後各跑一次、用 `make eval-compare BASE=… CAND=…` 比，**退出碼是結論**：0 無劣化／1 劣化／2 不可比／3 有未分類指標（新指標要在 `METRIC_SPECS` 補方向）。問答的完整度三指標（`statements_mean`／`cited_reports_mean`／`answer_chars_mean`，零 LLM、定義在 `eval/run_ragas.py` docstring）只有陳述句數列入判定（相對容忍 25%），另兩項只列出。門檻 F>0.9／CP>0.8／AR>0.55 是政策，不擅自改。<!-- export-omit:begin -->問答主答的正式設定是 `gpt-6-luna`＋推理 `medium`（正式環境的環境檔設 `ASK_ANSWER_REASONING=medium`，程式預設仍是 `none`）。最新基準線 `eval/baselines/baseline-2026-11-26-jluna-gluna-medium-window-rerank.json`（現行主答 prompt 與相對時間窗；judge 系譜 `gpt-6-luna-2026-11`，開 rerank，18 題×3 次，F=0.932、CP=0.904、AR=0.687，陳述句數 79.0；跑法要帶 `--generator-reasoning medium`）；加相對時間窗之前的 `baseline-2026-11-23-jluna-gluna-medium-topical-rerank.json`（F=0.938、CP=0.916、AR=0.691）與改 prompt 之前的 `baseline-2026-11-18-jluna-gluna-medium-rerank.json`（F=0.921、CP=0.871、AR=0.687）同系譜可比；同系譜、同語料、生成端推理 `none` 的 `baseline-2026-11-10-jluna-gluna-rerank.json`（F=0.941、CP=0.798、AR=0.687）與 `baseline-2026-11-02-jluna-gluna-rerank.json` 仍可比；`eval/baselines/` 裡更舊的基準線（`baseline-2026-09-29-jdsflash-gdsflash.json`、`baseline-2026-09-02.json`）是舊 judge 系譜的歷史紀錄，拿新結果比一律回 2。<!-- export-omit:end -->正式 `eval/run_ragas.py` 帶 `--checkpoint-dir` 才能續跑。<!-- export-omit:begin -->`eval/ragas_questions.json` 是凍結題集（`eval/question_contract.py` 守，`scripts/bench_load.py` 共用），改題集就失去與基準線的可比性。<!-- export-omit:end -->
- 其他券商的題集是 profile 範圍的（`profiles/<名稱>/eval/questions.json`＋凍結清單 `profiles/<名稱>/eval/questions.manifest.json`，規則在 `eval/profile_eval.py`）：只能經 `scripts/draft_eval_questions.py` 草擬 → 研究員審 → `freeze` 產生，**不手改**（讀取時核對凍結指紋，不符就拒讀）；政策是至少 30 題、四類各至少 5 題，不擅自放寬。各評測入口帶 `--profile` 讀它<!-- export-omit:begin -->，**不帶時行為與廷豐現況逐字相同**<!-- export-omit:end --><!-- export-omit:begin -->（廷豐的題集留在 `eval/`，`profiles/tingfong/eval/eval.toml` 指回它，不搬家）<!-- export-omit:end -->。上線驗收 `make eval-gate PROFILE=… RESULT=…` 的退出碼是結論（0 通過／1 有未豁免的指標沒過／2 結果不完整或不可比）：門檻常數不改，profile 只能在 `profiles/<名稱>/eval/eval.toml` 豁免指標且每項必附理由與決定日期<!-- export-omit:begin -->（廷豐目前沒有豁免）<!-- export-omit:end -->。judge 量尺系譜記在結果的 `summary.judge_lineage`，部署宣告的模型自成 `declared:<模型>`、與其他系譜不可比；生產忠實度對宣告模型另記 `evaluation.judge_lineage`，讀分數一律經 `judge_schema` 的識別（`CURRENT_JUDGE_SQL` 綁 `judge_identity(...)`），不自寫名稱比對。流程見 `docs/WORKFLOW.md`「導入驗收」。

## 改動對照表（改了 A 就要動 B）

| 改了什麼 | 還要做什麼 |
|---|---|
| 在 `deploy/`、`scripts/`、`ops_agent/` 新增、刪除或改名檔案 | `deploy/OWNERSHIP.toml` 同步歸類（framework 或 tingfong_host，逐檔列、不用萬用字元；`tests/test_ownership.py` 對帳）。框架的檔案不依賴主機層、不寫機構名（`tests/test_framework_branding.py` 掃 OWNERSHIP 的 framework 與 `app/`、`web/`、`frontend/src/`、`eval/` 的程式；機構值由 profile 提供，白名單逐檔釘行數與理由、不放寬）。已被主機引用的主機層檔案不搬（引用方式見 `deploy/OWNERSHIP.toml` 檔頭） <!-- export-omit --> |
| 新增、刪除或改名其他目錄的檔案（`deploy/`、`scripts/`、`ops_agent/` 以外） | `deploy/EXPORT.toml` 同步歸類：進不進交付給其他券商的原始碼（逐檔或整個目錄；`tests/test_export_manifest.py` 對帳，沒歸類就紅）。進交付物的檔案（含測試與文件）不得出現廷豐：專屬的行、區塊或句子加 export-omit 註解標記、換成框架用語，或整檔歸到不交付；測試要釘廷豐的值就標記或歸到不交付。語法與流程見 `docs/FRAMEWORK_EXPORT.md` <!-- export-omit --> |
| 改檔名、刪檔、加端點 | `tests/test_docs_contract.py` 會紅：**改文件，不放寬 allowlist**。living docs 是本檔、`README.md`、`docs/WORKFLOW.md`、`docs/ARCHITECTURE.md`、`docs/EXTRACTION.md`、<!-- export-omit:begin -->`docs/DEPLOYMENT_STATUS.md`、<!-- export-omit:end -->`docs/EXTERNAL_API.md`、`docs/CONTAINER_DEPLOYMENT.md`<!-- export-omit:begin -->、`docs/FRAMEWORK_EXPORT.md`<!-- export-omit:end -->（新增這類文件要加進該測試的 `LIVING_DOCS`）。端點路徑逐字寫進 README 的 API 表（`docs/WORKFLOW.md` 有契約細節時也寫），含參數名與 `:path`。這支測試掃的是磁碟不是 git：引用還沒 `git add` 的檔案，本機綠、CI 紅 |
| 新增後端 SSE 事件 | 加進 `tests/fixtures/sse_events.json`（兩側測試會指出另一側缺什麼） |
| 新增 SSE 事件欄位 | 契約測試**抓不到**欄位漏宣告：自己在 `frontend/src/lib/askSchemas.ts` 用 `optional()` 宣告（zod 預設 strip，未宣告鍵靜默丟掉），並在 `askSchemas.test.ts` 補斷言 |
| 任何 API 回應新增欄位 | `frontend/src/lib/` 的手寫 zod schema 一樣會靜默丟掉未宣告的鍵：前端要用就宣告。新欄位用 `optional()`／`nullish()`，宣告成必填會在前後端版本錯開時讓整頁解析失敗 |
| schema 變更 | 一律寫新 revision：`uv run alembic revision --rev-id 00NN -m "..."`（編號接在現有最大號之後；0009 是改號前用過的編號，留空不用），SQL 放模組常數 `UPGRADE_SQL`（手寫、不用 autogenerate，`tests/test_schema_migrations.py` 守）；`db/schema.sql` 是**凍結的 baseline**（revision 0001，SHA-256 釘住），不再修改。平行分支各長一個 revision 會分岔成多個 head，整合時把 `down_revision` 改成線性。對已有資料的庫跑 migration 要 `CONFIRM=<host:port/db>`；worktree 開發把 `REPORT_MARK_DB_URL` 指向 devdb。改了約束要對**剛 `upgrade head` 的全新空庫**跑 `REPORT_MARK_WRITE_CONSTRAINTS=1 uv run pytest -q tests/test_schema_constraints.py` 重生 `db/expected_constraints.txt`（對既有庫重生只會得到舊約束）。刪表在 revision 裡寫 DROP |
| 既有庫導入 Alembic（尚未 stamp 的庫） | baseline 只接受空庫，`make schema` 對既有庫會拒絕。順序：`make schema-check`（`scripts/schema_baseline.py`，在同伺服器建暫存庫逐項比對系統目錄）必須零 drift——有 drift 先修（已知差異的修正在 `db/align_baseline_indexes.sql`）→ `make schema-stamp-baseline CONFIRM=… DUMP_DIR=…`（受保護的庫強制全庫 `pg_dump -Fc` preflight：空間、時限、PGDMP 檔頭、`pg_restore -l`）。DB 不在容器（正式環境的 RDS）時加 `DUMP_CONTAINER=`，並以 `REPORT_MARK_PROTECTED_DB_TARGETS` 把它列為受保護 |
| 新增不可重建的表 | `scripts/db_backup.sh` 的 `BACKUP_TABLES`、`tests/test_db_backup.py` 的清單、README／`docs/ARCHITECTURE.md`<!-- export-omit:begin -->／`docs/production_resilience.md`<!-- export-omit:end --> 的表數字樣一起改 |
| 新增管理端點 | 路徑放 `/api/admin/` 或 `/api/review/` 底下、router 層掛 `authz.require_admin`，每條再掛 `authz.require_scope(...)`（或 `require_super`；敏感操作加 `require_elevated`），`tests/test_authz.py` 結構性檢查每一條；不在這兩個前綴底下的管理端點（例如 `/api/progress`）在路由上掛同一組守門，並加進該測試的 `_ADMIN_PATHS`，否則結構檢查看不到它；`/api/admin/*` 的 pydantic model 改了要重跑 `uv run python scripts/gen_admin_client.py`（`tests/test_admin_client_generated.py` 比對 `frontend/src/lib/generated/adminApi.ts`）；要特定錯誤代碼用 `web.errors.AppError`；帳號規則寫在 `app/services/accounts.py` 而不是路由層（CLI 也要受約束）；會改資料的管理動作在同一筆交易寫 `admin_audit_log`，`detail` 不得含密碼或註記全文。批次操作逐筆呼叫單筆的同一個本體（`accounts._update_user_in`／`visibility.set_visibility`），規則不另寫一份：被規則擋的逐筆略過、其餘同一筆交易，每筆各一列稽核再加一列摘要。管理清單的 CSV 匯出走 `web/routers/admin_exports.py`（先 `accounts.record_export` 寫稽核再交資料、筆數上限、`web/csv_export.py` 防公式注入），刻意不提供問答原文的匯出 |
| 對外 API（`/external/*`）的端點、參數、scope、錯誤碼或回應欄位 | 同步改 `docs/EXTERNAL_API.md`：它是交給 API 用戶端的說明，後台「API 用戶端」頁的說明文件與試打表單都從它解析（參數表的欄位格式不要改）。只寫用戶端需要知道的事，不寫內部路徑與實作；站台網址寫 `{BASE_URL}`、產品名寫 `{PRODUCT_NAME}`（後台代入，文件不寫任何機構名）。`tests/test_external_api_doc.py` 對帳，新端點另在該測試的 `RESPONSE_BUILDERS` 登記；README API 表照常要寫 |
| scope 詞彙 | `app/services/accounts.py` 的 `ADMIN_DEFAULT_SCOPES`／`GRANTABLE_SCOPES` 是唯一定義；可授予的那組同時是 `research.user_scope` 的 CHECK（寫 revision、重生 `db/expected_constraints.txt`）與 `web/routers/admin.py` 的 `GrantableScope`（`tests/test_admin_api.py` 釘住），改完重跑 `scripts/gen_admin_client.py` |
| `review_state` 詞彙（kind／status／verification） | `web/routers/review.py` 的 `Literal` 與 `frontend/src/lib/reviewSchemas.ts` 的 zod enum 逐字一致（`tests/test_frontend_vocab_sync.py` 守）；`verification` 的預設值 `untested` 改了要寫 revision（表刻意無 CHECK、無 FK）；部署時的順序是 `make schema` → `make build-web` → 重啟 web |
| 上傳狀態與 `failure_kind` 詞彙（`report_upload`） | `app/services/uploads.py` 是唯一定義：`state` 的 CHECK 與 partial unique index 條件由 `tests/test_uploads_vocab.py` 對帳 migration；`failure_kind` 刻意無 CHECK，新增類別不需要 revision。前端 `frontend/src/features/admin/uploadLabels.ts`（中文標籤、分頁籤分組、`IN_FLIGHT_STATES`、`REJECTABLE_STATES`、`RETRYABLE_FAILURE_KINDS`）要手動同步（`tests/test_frontend_vocab_sync.py` 以後端為準對帳）。`failure_kind` 的未知值原樣顯示、不擋畫面；`state` 在產生的 client（`frontend/src/lib/generated/adminApi.ts`）是嚴格 enum，新增 `state` 要重跑 `scripts/gen_admin_client.py` 並重 build 前端，否則整份上傳清單解析失敗。可重試類別以後端判定為準 |
| 新增或修改面向使用者、查 `research_report`／`report_chunk`／`report_signal`／`report_takeaway` 的 SQL | 帶 `app/services/visibility.py` 的 `visible_report_sql(別名)`（只有 report_id 時用 `visible_report_id_sql`），被管理員隱藏的研報才不會漏出來；`tests/test_visibility_guard.py` 以 AST 掃描檢索、閱讀、雷達、總覽、簡報、原檔各模組。批次與管理面不過濾（真的不需要時列進該測試的 `_EXEMPT` 並寫理由）。同一批查詢另帶 `app/services/doc_types.py` 的 `doc_type_enabled_sql(別名, 功能)`（`tests/test_doc_type_guard.py` 掃同一組模組；批次挑候選也帶，用對應的功能） |
| 新增文件類型（第二種以上的 `doc_type`） | profile 的 `[doc_types]` 宣告類型與它啟用的功能（功能詞彙 `app/profile.py` 的 `DOC_FEATURES`）＋標註器產生該類型（`app/services/tagging.py`：類型常數、`TAGGER_DOC_TYPES` 與映射，標註 prompt 與 `tests/test_tagging.py` 釘住的詞彙要動就照 prompt 那列重跑評測）；各功能的 SQL 不必改。DB 只限類型名稱的形狀（不需要 revision），但 `is_research` 同步約束只認 `research`：新類型寫 `is_research=false`（`doc_types.legacy_is_research`），舊版程式看不到它。新增**功能**才要改程式：`DOC_FEATURES` 加一項、各查詢帶片段、`app/services/doc_types.py` docstring 的對照，並在每個 profile 決定開不開 |
| `content_norm` 或 `textnorm.norm_for_match()` | 兩者逐字等價（`tests/test_content_norm_equivalence.py`；已知 6 個分歧字元由該測試鎖住範圍，不可擴大） |
| 新增含 SQL 的 Python 頂層目錄 | 加進 `tests/test_sql_bind_casts.py` 的 `SCAN_ROOTS`，否則 bind 轉型的守門掃不到它 |
| 新增 DB 契約測試（參照 `REPORT_MARK_REQUIRE_DB`） | 在 `.github/workflows/ci.yml` 的 schema job 加一個步驟，`tests/test_ci_db_contract.py` 對帳兩邊清單（理由見「測試與 CI」） |
| profile schema 新增 section（`app/profile.py`） | 寫一個 parser 以 `@_section` 登記，`Profile` 末尾加帶預設的欄位（`tests/test_profile.py` 對帳兩邊）；驗證照樣 fail-closed（未知鍵、型別錯一律拋 `ProfileError`），不做「認不得就忽略」。會被免登入看到的欄位只能經 `web/routers/branding.py`，加進 `/api/branding` 前先確認它是顯示用的<!-- export-omit:begin -->。改了 `profiles/tingfong/profile.toml` 要重啟 web<!-- export-omit:end --> |
| 強調色的鍵（`app/profile.py` 的 `ACCENT_TOKENS`）或 `frontend/src/styles/tokens.css` 的強調色預設 | 鍵與 `frontend/src/lib/branding.ts` 的 `ACCENT_CSS_VARS` 逐一相同（`tests/test_profile.py`）；登入頁只吃 `web/routers/auth_pages.py` 的 `LOGIN_ACCENT_VARS`。tokens.css 的預設是框架的中性色票，**不寫回任何機構色**：機構色在 profile 的 `[branding.colors]`<!-- export-omit:begin -->，廷豐宣告的鎏金由 `tests/test_brand_accent.py` 對去品牌前的 golden 逐變數比對（廷豐畫面不變）<!-- export-omit:end -->。模組 CSS 與登入頁不寫死強調色，半透明的寫 `color-mix(in srgb, var(--tf-gold-*) N%, transparent)` |
| 系統提示的文字或注入的稱謂（`answer`、`scope_router`、`query_planner`、`agentic_qa`、`overview`） | prompt 只注入 profile 的 `[prompt]` 參數，不開放覆寫；新提示一律在呼叫時以函式渲染（import 期定值的常數會留著上一個 profile 的稱謂）。<!-- export-omit:begin -->廷豐的全文由 `tests/test_profile_prompts.py` 對 `tests/fixtures/profile_prompts_tingfong.json` 逐字比對：刻意改 prompt 時才重生 golden，並<!-- export-omit:end -->改 prompt 前後各跑一次評測（`make eval-compare`）|
| 新旋鈕 | 放 `app/config.py`（frozen dataclass＋`os.getenv`，非 pydantic-settings）。既有散在各檔的讀取**不要順手搬**；找旋鈕要同時搜 `os.getenv` 與 `os.environ`（搜尋指令見 `docs/ARCHITECTURE.md` §9）。`REPORT_MARK_*` 前綴只給 auth／DB；既有帶這個前綴的變數一律不改名（不屬 auth／DB 的例外清單在 §9，都是 live 的） |
| `ops_agent/` 或 `deploy/ops-agent/` 的範本 | 代理只用標準庫、不 import `app.*`（`tests/test_ops_agent.py` 守）；新增 action 要同時改 `ops_agent/protocol.py` 的 `KNOWN_ACTIONS`／`OPS` 與 `web/routers/admin_ops.py` 的 `Action`。範本（unit、catalog、polkit、compose override）彼此與程式的對應由 `tests/test_ops_agent_template.py` 守。部署時：代理從 root 擁有的 `/opt/report-mark-ops/` 執行（docker 群組等同 root，不從原始碼目錄跑），改了程式或 catalog 要重新複製到那裡、`--check` 後重啟代理（容器部署的步驟見 `docs/CONTAINER_DEPLOYMENT.md`「維運代理（選配）」） |
| `deploy/ops/services.*.toml`（廷豐兩台主機的 catalog）或主機上的代理 | 重新 `install` 到 `/opt/report-mark-ops/`、`--check` 後重啟該主機的代理（測試環境 `report-mark-ops-agent.service`、正式環境 `report-mark-ops-agent-staging.service`；步驟見 `docs/production_resilience.md`「維運代理」） <!-- export-omit --> |
| 遠端 rerank 的設定鍵（`RERANK_REMOTE_URL`／`RERANK_REMOTE_API_KEY`／`RERANK_MODEL`）、`_RemoteCrossEncoder` 打的 TEI 端點或請求形狀；`scripts/incident_handler.sh` 的通知文字 | `scripts/check_rerank_health.sh` 自己解析 repo 根 `.env` 的同一組鍵、打同樣的 `/health`／`/info`／`/rerank`：兩端一起改（`tests/test_check_rerank_health.py` 守探針的退出碼契約與那組 unit）。handler 是所有 incident 實例共用的：新旋鈕的預設值必須讓既有實例的輸出逐字不變（`tests/test_incident_handler.py`） | <!-- export-omit -->
| sync 殼的來源段（NAS 掛載、rsync、inbox 推送）、`data/.sync_feed_state` 的鍵，或主機信標的狀態詞彙 | 殼寫、`app/services/host_beacon.py` 讀：鍵名與詞彙兩端一起改（`tests/test_pipeline_heartbeat.py` 的 FeedStateTests 以真的殼對帳）。信標是**跨主機、跨版本**的契約（辦公室主機發布、EC2 判讀，兩台不會同時升級）：加欄位用可缺的鍵，改到舊版讀不懂才升 `SCHEMA_VERSION`，而且先升級判讀那一端。新增告警狀態要同時改 `ALERT_STATES`、`web/routers/admin_ops.py` 的 `RemoteState`／`RemoteAlert`（重跑 `scripts/gen_admin_client.py`）、`scripts/check_feed_health.sh` 的 `case` 與前端 `remoteHostLabels.ts`（`tests/test_host_beacon.py`、`tests/test_feed_health_probe.py` 對帳前三者）。處置見 `docs/production_resilience.md`「來源主機信標」 <!-- export-omit --> |
| `deploy/systemd/` 的 unit 與 `report-mark-web.service.d/` | 改 repo 裡的真相來源，不要只改機器上的副本（`tests/test_deploy_units.py` 守 unit 檔）。部署到主機時才安裝；repo 裡的 unit 是辦公室主機的字面值（`User=kashionz` 與其路徑）。**EC2**：一律 `sudo deploy/install_units.sh --user <使用者> --root <repo 根> <unit…>`（安裝時代換使用者、HOME 與 repo 路徑；只複製與 `daemon-reload`，不 enable；EC2 不裝的 unit 見 README 的 EC2 一節）。**辦公室主機**：`sudo cp` 到 `/etc/systemd/system/` 再 `daemon-reload`；`*.env.example` 對應 `/etc/default/`（`report-mark-llm` 必須 `install -m 0640 -o root -g kashionz`，`cp` 會讓金鑰全員可讀），`*.sudoers` 以 `install -m 0440` 裝進 `/etc/sudoers.d/` 且目的檔名不帶副檔名（sudo 忽略含 `.` 的檔名），`mount-nas-*` 裝到 `/usr/local/sbin/`，`report-mark-alert.sh` 就地執行。`deploy/docker-compose.yml`、`deploy/nginx.conf` 走 `make up-edge`／`edge-reload` <!-- export-omit --> |
| <!-- export-omit:begin -->新增 `deploy/systemd/` 的 timer 或改它的排程；<!-- export-omit:end -->`deploy/container/`、`deploy/compose/` | <!-- export-omit:begin -->每支 timer 都要在 `deploy/container/scheduler.py` 有歸屬（框架排程 `JOBS`、改由 worker 取代、或廷豐主機層），框架排程的時間與 timer 的 OnCalendar 相同，`docs/CONTAINER_DEPLOYMENT.md` 的對照表同步改（`tests/test_container_deploy.py` 對帳）。<!-- export-omit:end -->新增執行期外連的整合要預設關並寫進該文件的零外連清單。容器的 schema 閘門只在 `deploy/container/entrypoint.py`，不要搬進 web 或批次（systemd 主機的行為不變） |
| LLM 金鑰、`LLM_PROVIDER`，或 provider 的端點／宣告旋鈕 | 同一顆模型 `gpt-6-luna`，`LLM_PROVIDER` 只決定送達路徑<!-- export-omit:begin -->：正式環境（EC2）`openai`＋`OPENAI_API_KEY`，測試環境（辦公室主機）`opencode_go`＋`OPENCODE_GO_API_KEY`，兩台不共用金鑰<!-- export-omit:end -->。框架另有 `azure_openai`、`anthropic`、`openai_compatible`：沒有內建白名單，只送宣告旋鈕列出的名稱（`app/services/llm_models.py` 的 `DECLARED_MODELS_ENV`；白名單是安全閘門，不可做成可繞過的旋鈕），新 provider 的對應規則要在 `tests/test_llm_providers.py` 逐點釘住<!-- export-omit:begin -->，廷豐兩條路徑的請求由同一支的 golden（`tests/fixtures/llm_wire_golden.json`）釘住逐字不變。每台的 repo 根 `.env` 與 `/etc/default/report-mark-llm`（辦公室主機為 0640 root:kashionz，只有 sync 與上傳 worker 的 unit 載入）金鑰與 `LLM_PROVIDER` 都逐字相同（核對：`uv run python -m scripts._llm_env .env /etc/default/report-mark-llm`，provider 兩份不同也回 1）；改完重啟 web，不需 `daemon-reload`。見 `docs/production_resilience.md`「LLM 供應商與金鑰」<!-- export-omit:end --> |
| 新的 LLM 批次或評測入口 | `sys.path.insert` 之後第一個專案 import 必須是 `scripts._llm_env`、緊接 `load_llm_env()`；`require_llm_key(...)` 在取鎖之前（`tests/test_llm_env_loading.py` 掃描入口檔釘住，只 import `answer`／`retrieval_pipeline` 等間接層的入口也算；不呼叫 LLM 的列在該檔 `NON_LLM_ENTRIES` 並逐一核對取用的名稱）；批次傳 `{任務: 模型}`（缺金鑰時說得出是哪個旋鈕），評測傳模型名清單。會呼叫 LLM 的批次還要加進 `tests/test_claude_lock.py` 的 `LOCKED_SCRIPTS` 並取鎖 |
| 新增批次 LLM 呼叫點（`run_claude`） | 帶 `max_tokens` 與 `meta={"task", "file_hash", "report_id"}`（簡報只需 `task`），值由 `tests/test_claude_cli.py` 的 `EXPECTED` 表逐點釘住，改值要同步改表並說明理由；重試迴圈加 `if res.text is None and not is_retryable(res): break`（`API[...]` 已在傳輸層處理，解析失敗才在腳本層重試），跳過名單的 reason 用 `failure_kind(res)` |
| 新增 `stream_completion` 呼叫點（線上與評測） | 帶 `max_tokens` 與 `task`（`tests/test_llm.py` 的 `EXPECTED` 表逐點釘住）；`task` 不是任務名時在 `llm_models.CALL_TASK` 對到任務，推理強度才吃得到該任務的旋鈕（`tests/test_llm_providers.py` 掃描所有呼叫點）；同步更新所有假物件簽章；model 只用白名單（`llm_models.HTTP_MODELS`），其他名稱在送出前就以 `kind=config` 失敗 |
| 推理強度（各任務 `*_REASONING`） | 解析只在 `llm_models.resolve_reasoning`，分派層（`llm.stream_completion`、`scripts/_claude_cli.py` 的 `run_claude`）把結果以 `reasoning_effort=` 交給 `llm_http`，`llm_http` 不讀旋鈕。預設 `none`，`none` 時請求由 golden 釘住逐字不變（不准為了過測試重錄 golden）。judge（`complete_json`）固定 `none`、t=0，不加旋鈕。強度不是 `none` 時上限加 `llm_http.REASONING_TOKEN_BUDGET`；拼錯線上 config 失敗、批次 rc=2 |
| 改批次 prompt 或解析規則 | 跳過名單（`llm_task_failure`）只以 model 為鍵、不看 prompt：重跑要加 `--retry-blocked`，否則舊失敗繼續擋。`should_skip()` 與 `skip_clause_sql()` 必須等價（`tests/test_llm_failures.py`） |
| 讀忠實度分數 | 一律經 `app/services/judge_schema.py` 的 `CURRENT_JUDGE_SQL`／`JUDGE_MODEL_SQL`／`is_current_judge`，不自寫過濾；`LEGACY_JUDGE_MODEL` 永遠不跟著現行預設改 |
| 問答輸入框新增工具 | `frontend/src/features/ask/ComposerTools.tsx` 的 `useTools()` 陣列；已開啟的工具要在收合狀態外露。網搜暫停與否由 `frontend/src/lib/useWebSearch.ts` 的 `useWebSearchPaused()`（功能旗標 `ask.web_search`，讀 `/api/features`）控制，不要刪 web 項；清單為空時 `ComposerTools` 回 null |
| 新增或修改功能旗標 | 先讀 `app/services/feature_flags.py` 的 docstring：DB 讀取失敗退回 registry 預設，所以**安全閘門不可做成旗標**；批次腳本不讀旗標 |
| 資料來源連接器（`app/services/connectors/`）、metadata 側檔欄位，或 sync 殼第 4 段起的下游步驟 | 連接器只落地新檔，入庫一律經 `scripts/_ingest_core.py` 的 `ingest_one`，不另寫一份；側檔欄位改 `sidecar.FIELDS` 並同步 `docs/WORKFLOW.md`「資料來源連接器」的欄位表（驗證照樣 fail-closed，不合格進失敗清單、不入庫）。`scripts/connector_sync.py` 照抄 sync 殼第 5 到 8 段（`tests/test_connector_sync.py` 以殼的文字對帳、並釘住 `extract_signals` 永遠帶 `--limit`）：改殼的下游就要同步改它。刻意的差異只有分層回填（`FRAMEWORK_ONLY_DIFFERENCES`，白名單對帳；新增差異要列進去並寫理由，不放寬對帳）。新的連接器類型要在 `app/profile.py` 的 `CONNECTOR_KINDS` 與 `connectors.build` 各加一處；plugin 只以 profile 明確引用的檔名載入，不做目錄掃描 |
| 上傳 worker、PDF 預檢或清除流程 | 先讀 `app/services/upload_worker.py` 與 `app/services/pdf_preflight.py` 的 docstring（交易邊界、條件式狀態轉移、commit 之後才刪檔與 R2 物件、不可信 PDF 只在受限子行程檢查）；入庫重用 `scripts/_ingest_core.py` 的 `ingest_one`，不另寫一份 |
| `/metrics` 的指標或標籤（`web/metrics.py`） | 指標寫進 `docs/CONTAINER_DEPLOYMENT.md`「監控對接」的表（`tests/test_metrics.py` 對帳兩邊）；標籤只能是封閉詞彙或路由模板（認不得歸 `other`），不放原始路徑、查詢字串、使用者識別、IP 或研報 id。計數器是 web 行程內狀態，靠單 worker 守門成立 |
| 使用分析新增維度或匯出 | 先讀 `app/services/analytics.py` 的隱私契約（只出彙總、k 門檻、互補抑制與被抑制格子的處理）；不讀問答原文 |
| 管理後台新增或搬動頁面 | `frontend/src/components/shell/adminNav.ts` 的 `ADMIN_IA` 是導覽、麵包屑、⌘K 搜尋與總覽捷徑的唯一來源，路由另外在 `frontend/src/App.tsx`；頁面的 `scope` 只是顯示層（擋人的是後端）。資料要靠主機上另外安裝的元件才有的頁面標 `requires`，判斷寫在 `frontend/src/features/admin/adminCapabilities.ts`（依維運代理的服務清單；不知道時照常列出）<!-- export-omit:begin -->——正式環境沒裝監控匯入器，主機、排程工作、事件三頁因此不列<!-- export-omit:end -->。共用元件在 `frontend/src/components/console/`，深淺色的色票在 `frontend/src/styles/tokens.css` |
| 新增或修改介面字串（`frontend/src/` 底下、`web/static/login.html`） | 不寫字面值：`frontend/src/i18n/messages/zh-Hant/` 與 `en/` 加同一個鍵（`admin.` 開頭進 `admin` 字典），元件寫 `t('鍵')`，不在模組頂層呼叫 `t()`（標籤表寫成 getter 或函式）；英文照 `frontend/src/i18n/GLOSSARY.md`。登入頁的字串在 `web/static/login.i18n.json`（`{{t:鍵}}`）。`frontend/src/i18n/i18n.test.ts` 抓未經字典的中文與兩邊鍵不一致；資料比對用的中文列進它的例外清單並寫理由。規則見 `docs/ARCHITECTURE.md` §2.5 |
| 前端在別頁讀功能旗標 | `useFeature()` 只讀 store，目前只有問答頁呼叫 `useFeatures()` 去抓 `/api/features`；新頁面要在頁面層呼叫一次 `useFeatures()`，否則旗標永遠是 false（`frontend/src/lib/useFeatures.ts`） |
| 加 `--workers` 或提高併發閘 | 先照 `.env.example` 的算式重算 DB 連線數（每行程上限 `DB_POOL_SIZE`＋`DB_MAX_OVERFLOW`＝20） |
| 要做審批流程、RLS、分區或管理面 SSE | 目前刻意不提供，門檻未達不做；啟用門檻、掛點與前置見 `docs/ARCHITECTURE.md` §11 |
| 改 `zh_hant.py`、`faithfulness.is_numeric_claim`、`_similar_sql`（`app/services/reading/queries.py`）、`ASK_RERANK_CANDIDATES` | 先讀實測紀錄（`zh_hant.py` 模組 docstring、`faithfulness.py` 的 `_NUMERIC_RE` 上方、`queries.py` 的 `_similar_sql` 周邊註解、`docs/CAPACITY.md`）；參數都是量出來的 |

## 架構不變量（摘要；完整版見 `docs/ARCHITECTURE.md`）

本段到「維運」只列影響決策的規則（多半是違反後會靜默出錯、測試抓不到的）與「改 X 前先讀 Y」的入口；括號裡的 § 指 `docs/ARCHITECTURE.md` 的章節，其餘細節在模組 docstring。

### 檢索與問答（§3–§5）
- 選篇分**兩條互不共用**：檢索頁走 `retrieval.rank_reports`，問答走 `answer.select_reports`——調問答新近度改 `rank_reports` 沒有作用。
- `retrieval_pipeline.retrieve_context` 是問答的唯一檢索入口，**要 patch 檢索請 patch `retrieval_pipeline`**；`scripts/eval_retrieval.py` 刻意直呼 `hybrid_search`，管線改動它量不到。
- 改首輪路由（`answer.answer_question`、`app/services/scope_router.py`）前先讀 §5 的路由順序；改 `answer`／`agentic_qa`／`retrieval_pipeline` 之間的 import 前先讀 §3（循環依賴是刻意的）。
- 網搜 `web_on` ＝ 請求的 `web` AND `ASK_ENABLE_WEB` AND 功能旗標 `ask.web_search`，下游只讀 `web_on`；系統提示與工具授權要一起切（`ask_system_prompt(web)`）。
- 主答串流經 `CitationStreamFilter`、落庫與評測經 `filter_unknown_citations`（`app/services/citation_filter.py`）；新增或改寫串流、落庫路徑不可繞過。
- `faithfulness.is_numeric_claim` 是忠實度抽查的唯一閘門，漏判是靜默的——寧可多抓不可漏抓。低分門檻 `FAITHFULNESS_MIN` 的讀者見 §9。

### LLM（§2.2 `llm.py` 列、§9）
- 模型名一律經 `llm_models.resolve_model`，不寫死；`LLM_PROVIDER` 的預設與拼錯時的行為見 §9。
- 改 `llm.py`、`llm_http.py` 或 `/api/ask` 的錯誤訊息前，先讀 §2.2 的 `llm.py` 列（分派、重試、逾時與截斷語意）與 `web/routers/ask.py` 的 `_LLM_ERROR_DETAILS` 註解。**沒有備援後端**：`LLM_PROVIDER` 是每台主機固定的送達路徑（同一顆模型，差異只在 `llm_http.py`），不是 failover。兩條路徑都沒有餘額 API，`/healthz/llm` 沒有用完前的預警，503 一律是探針退出碼 8（OpenAI 的預算告警在 OpenAI 後台設定<!-- export-omit:begin -->；處置見 `docs/production_resilience.md`「LLM 帳號告警與處置」<!-- export-omit:end -->）。

### 閱讀頁、雷達、簡報（讀取路徑零 LLM；§6）
- 閱讀頁：正典文字是 `clean_extracted(full_text)`，錨點有效與否只在後端判；`/text` 端點、`anchor.py`、`quote_start`／`quote_end` 是刻意留的可逆性，不要清。`PdfViewer.tsx` 的 `PagePointerProvider` 要在 `Rotate` 之內，複製走 `frontend/src/lib/clipboard.ts`（理由在各自的註解）。
- 雷達：清單 payload 不得含目標價數值；`radar/schemas.py` 的 `Literal` 由前端 zod 逐字鏡像。
- 簡報：窗期用 `created_at` 不是 `report_date`；評等變動要同時「這輪才擷取」且「報告夠新」（`report_date` 在 `SIGNAL_MAX_REPORT_AGE_DAYS` 內、NULL 排除）。來源清單與鎖的範圍見 §6。

### 抽取、入庫與物件儲存（`docs/EXTRACTION.md`、`docs/WORKFLOW.md`）
- 批次不讀 repo 根 `.env`：**手動跑 `scripts/extract_all.py` 要自己帶 `EXTRACTOR=pdfplumber`**，否則靜默走程式預設 pypdf。刻意不用 PyMuPDF（AGPL）。
- 物件儲存：web（repo 根 `.env`）與 sync（`/etc/default/report-mark-sync`）的 `R2_*`、`OBJECT_STORAGE_MODE` 要一致；bucket 必須設 CORS（沒設則 PDF 檢視器整頁靜默失敗、伺服器零錯誤）；presign 一律帶 `filename`。<!-- export-omit:begin -->各主機的模式見 `docs/DEPLOYMENT_STATUS.md`。<!-- export-omit:end -->

## 資料層陷阱（§8）

- `research_report.full_text` 是未清理的原始抽取（帶 CJK 字間空白）；顯示一律 `clean_extracted(full_text)`，不是 `clean_text`（後者折掉換行，只適合檢索片段）。
- `report_chunk.content` 不是 `full_text` 的子字串（overlap merge），錨定一律經 `app/services/reading/anchor.py`。**不要寫批次就地更新 `report_chunk.content`**（`make normalize` 那種死法記在 `docs/WORKFLOW.md`）。既有研報要重切重嵌，走 `store.replace_report_extraction`＋`store.reanchor_takeaways`（保留 report_id、同一交易；範例是 `scripts/backfill_extraction.py`，它以 `extraction_version` 挑候選）。`scripts/ingest_all.py` 會跳過已入庫的 hash，不會重建；`store.upsert_report` 先刪後插、換新 report_id，對既有研報用它會沿 FK CASCADE 清掉摘錄與訊號。
- LLM 產出的顯示文字落庫前要經 `zh_hant.to_traditional()`（目前的寫入點見 §5）；串流路徑刻意不中途轉，問答在 `done` 帶只在有變動時出現的 `answer` 欄位收斂（`askSchemas.ts`＋`askReducer.ts` 都要接）。**逐字引文（`report_takeaway.quote`、`thesis_dimensions[*].evidence`）一律不轉**——它是錨定基準與 PDFium 搜尋關鍵字。
- 文件類型是 `research_report.doc_type`（revision 0012），每種類型啟用哪些功能由 profile 的 `[doc_types]` 決定；**不要再寫 `is_research` 過濾**——讀取一律經 `app/services/doc_types.py` 的 `doc_type_enabled_sql(別名, 功能)`（只有 report_id 時用 `doc_type_enabled_id_sql`），Python 端的判斷用 `ingest_gate`／`is_enabled`（`tests/test_doc_type_guard.py` 掃描守門）。片段在呼叫時依 profile 渲染，帶它的 SQL 寫成函式、不要做成 import 期定值的模組常數。`is_research` 只為舊版程式與備份還原保留：寫入由 `doc_type` 推得（`store.upsert_report`），CHECK 綁成 `is_research = (doc_type = 'research')`，手寫 UPDATE 改類型時兩欄要一起改。
- 研報可見性（`research.report_visibility`）**以 `file_hash` 為鍵、刻意不設 FK**：`upsert_report` 換新 report_id，旗標掛在 report_id 上會靜默消失。被隱藏或尚未發布（上傳草稿）的研報對使用者路徑等於不存在，批次與管理面照常處理；語意見 `app/services/visibility.py` docstring，SQL 的規則見改動對照表。
- 顯示名稱走 `title`，缺值回退 `file_name`（`frontend/src/lib/displayTitle.ts`）；NULL 是常態。
- dataclass 新欄位放末尾並給預設。但 `rows.ChunkRow` 與 `store._meta_columns` 靠位置對齊：新欄位**插中段、絕不 append**，取欄位用 `ChunkRow._fields.index(...)`，不寫數字。
- DB 一律 `from app.services.db import SessionFactory`，不複製預設連線字串（鍵是 `REPORT_MARK_DB_URL`）。長查詢用 `db.relax_statement_timeout()`（`SET LOCAL`；池化連線上的 `SET` 會流到下一個借用者）。`DB_IDLE_TX_TIMEOUT_MS` 預設 0 是刻意的：sync 在交易內做 LLM 標註與嵌入。SQL bind 參數轉型寫 `CAST(:x AS text[])`，不可寫 `:x::text[]`（`tests/test_sql_bind_casts.py`）；標的過濾寫 containment（`@>`）才吃得到 GIN（`tests/test_sql_index_hygiene.py`）。
- 問答紀錄每列有擁有者 `qa_log.user_id`：所有面向使用者的讀寫一律帶 user 條件，不靠前端隔離——路由在串流前檢查參照擁有權（別人的＝404、查詢失敗＝503），服務層 SQL 帶 `user_id IS NOT DISTINCT FROM :uid`（`app/services/answer.py` 的 qa_log 讀寫函式 `user_id` 是必填關鍵字參數，`tests/test_qa_isolation.py` 守）。NULL＝個別帳號上線前的共用歷史，一般介面看不到。管理面刻意看全部列，但待複核佇列不回問答原文與提問者帳號，原文只能經 `POST /api/review/qa/{qa_id}/access` 逐筆讀（同交易寫稽核）；主機 CLI（例如 `scripts/analyze_qa_log.py`）直讀 DB 屬 break-glass、不留稽核。

## Web、auth 與安全（§7）

- 路由模組寫 `from web import deps` 再用 `deps.X`，**不要 `from web.deps import X`**：值在 import 時就複製走，測試的 patch 會靜默落空（`web/deps.py` 檔頭）。路由在 `web/routers/`、不帶 `APIRouter(prefix=...)`；服務層測試直接 patch `app.services.*`。
- Auth deny-by-default、fail-closed：middleware 驗完 cookie 簽章後**每個請求查 DB**（`deps.accounts.resolve_session`，刻意不快取：停用、強制登出、重設密碼、降級都要下一個請求就生效），查 DB 失敗回 503 不導回登入頁。授權只在後端 `web/authz.py`：`/api/review/*`、`/api/admin/*` 整組限管理員且每條宣告 scope；不在這兩個前綴下的 `/api/progress` 在路由上掛 `require_admin`＋`ops.read`，列在 `tests/test_authz.py` 的 `_ADMIN_PATHS`。前端的 `RequireAdmin` 與管理後台入口都只是顯示層。super admin、權限提升、免登入白名單與帳號刪除的流程見 §7 與 `app/services/accounts.py` docstring。
- OIDC 單一登入（`OIDC_*`，沒設 `OIDC_ISSUER`＝停用）：IdP 只負責認證，管理員與 scope 照常在系統內授予，帳號規則（JIT、`(issuer, subject)` 綁定、只允許 SSO 時的緊急管理員）在 `accounts.sso_login`／`local_login_permitted`，流程與 cookie 在 `web/routers/oidc_login.py`；改之前先讀這兩處與 `app/services/oidc.py` 的 docstring。JWT 驗簽交給 joserfc，不自己寫。
- `REPORT_MARK_SESSION_SECRET` 兩個環境都必須設：未設會用隨機值（每次重啟全員登出），待複核的 `asker_code` 也由它衍生、換掉就全部改變；改它或 `REPORT_MARK_SESSION_EPOCH` 都會全員登出（預期行為）。
- 對外 API（`/external/v1/*`）不走 session，認證只由 `web/external_auth.py` 的 `require_api_client(scope)` 負責，其餘路徑一律不認 Bearer；新增對外路由必須掛它（`tests/test_external_auth.py`）。研報查詢同時帶 entitlement 與 `visible_report_sql`，`file-url` 不信任先前的搜尋結果（§7）。
- 外部存取需 `REPORT_MARK_EDGE_SECRET` 或 `REPORT_MARK_TRUSTED_PROXY_CIDRS` 任一（刻意 OR）<!-- export-omit:begin -->；祕密在 repo 根 `.env` 與 `deploy/.env` 逐字相同（後者鍵名不帶前綴），見 `docs/EXTERNAL_ACCESS.md`<!-- export-omit:end -->。
- `DEV_NO_AUTH` 與 `SKIP_WARMUP` 都不要寫進環境檔：前者三條件同時成立才放行（§7），後者在 lifespan 才讀，寫進 `.env` **會生效**。
- CSRF（`web/csrf.py`）刻意沒有允許清單旋鈕；JSON 錯誤一律經 `web/errors.py` 的 `{detail, code, request_id}`，`detail` 意義不變。
- `research.admin_audit_log` 只能新增（觸發器擋 UPDATE／DELETE／TRUNCATE），每列串成雜湊鏈<!-- export-omit:begin -->；錨定與還原程序見 `docs/production_resilience.md`<!-- export-omit:end -->。
- 管理員 TOTP 強制：`ADMIN_MFA_REQUIRED`（`app/config.py`，**預設關**、**不是 DB 旗標**）開啟時，沒開 TOTP 的管理員打 `/api/admin/*`、`/api/review/*`、`/api/progress` 一律 403 `mfa_enrollment_required`，判斷只在 `web/authz.py` 的 `require_admin`；`/api/me*`、登出不經過它（`tests/test_admin_mfa.py` 釘住）。開啟時管理員不能自行關閉 TOTP（`accounts.disable_totp`）。
- 帳號刪除的正確性靠 `accounts._purge_user` 的單一交易與 DB 之外的 tombstone（`qa_log.user_id` 刻意沒有 FK）：**從備份還原 `qa_log`／`app_user` 之後一定要跑 `scripts/replay_deletions.py`**，否則已刪除使用者的問答會復活。
- 祕密不進 argv（例如 webhook URL 經 stdin 餵給 curl）。

## 維運（批次與資料健康）

- LLM 批次以 `scripts/_claude_lock.py` 的 flock 互斥（防重複計費、摘錄覆寫互撞與 DB 連線數；名單是 `tests/test_claude_lock.py` 的 `LOCKED_SCRIPTS`），撞鎖 rc=75 是「不跑」不是「跑壞」。**從 worktree 跑批次不與主 checkout 互斥**；`CLAUDE_LOCK_DISABLE=1` 是一次性逃生口，不放進任何環境檔。
- 批次斷路器 `data/.llm_breaker` 觸發後，手動跑的批次在冷卻期內 rc=2 拒跑<!-- export-omit:begin -->（sync 輪內的規則見 `docs/production_resilience.md` 的「斷路器」）<!-- export-omit:end -->；`data/llm_usage.jsonl` 是費用歸因依據。
- 改 <!-- export-omit:begin -->`make freshness`、<!-- export-omit:end -->`make db-audit` 的判定前先讀 <!-- export-omit:begin -->`scripts/check_batch_freshness.py`、<!-- export-omit:end -->`scripts/db_audit.py` 的 docstring（<!-- export-omit:begin -->`signal` 門檻 0 與語料閘是刻意預設；<!-- export-omit:end -->db-audit 只讀不修，warn 也算失敗）。

## 慣例

- Commit：Conventional Commits＋繁中 scope（`feat(問答): ...`、`fix(抽取): ...`、`docs(維運): ...`），標題約 70 字內，本文寫 what 與 why。commit 前跑 ruff 與相關測試，不繞過 hook。
- Python：**不跑 `ruff format`**（會重排大半檔案、洗掉 git blame；設定與理由在 `pyproject.toml`）；`E402` 刻意關：import 前的 `sys.path.insert`／載環境檔是必要順序，不要「修正」。
- 前端：API 回應的 zod schema 集中定義在 `src/lib/`（API 邊界；測試裡用 zod 不受此限）；`_` 前綴＝刻意不用；`src/components/animate-ui/` 與 `frontend/eslint.config.js` 忽略清單裡的檔案是第三方匯入，不套 lint。

## 專案結構與文件地圖

- `app/services/`：抽取（`extract.py`、`extraction/`）、標註、切塊、嵌入、混合檢索（`retrieval.py`、`retrieval_pipeline.py`）、RAG 問答（`answer.py`），以及 `reading/`、`radar/`、`brief.py`。`app/config.py` 是新旋鈕唯一去處。
- `web/`：`server.py` 組合層、`routers/`、`deps.py`。`frontend/`：`src/features/*` 每頁一個、`src/lib/*` 是 API 邊界（zod、SSE、reducer）。
- `scripts/`：批次與維運；`deploy/`：部署的真相來源（`container/`、`compose/`、`demo/` 是框架的容器部署，`ops-agent/` 是維運代理的範本<!-- export-omit:begin -->，其餘是廷豐主機層：systemd、nginx、edge 的 docker-compose、維運代理 catalog、AWS；逐檔歸屬在 `deploy/OWNERSHIP.toml`<!-- export-omit:end -->）；`profiles/<名稱>/`：各機構的 profile；`db/`：`schema.sql`（凍結的 baseline）、`migrations/`（Alembic，設定在 repo 根 `alembic.ini`）與約束 golden；`eval/`：離線評測與基準線（不進 CI）。`研報自動匯入/`（唯讀鏡像）與 `data/`（執行期產物）不進版控。
- 文件：`README.md`（開發總覽、完整 API 表、環境變數、部署）、`docs/ARCHITECTURE.md`（模組地圖與不變量完整版）、`docs/WORKFLOW.md`（端到端管線、階段 I/O、標籤詞彙、API 契約、物件儲存的不變量）、`docs/EXTRACTION.md`（抽取層）；交給 API 用戶端的 `docs/EXTERNAL_API.md`；維運類 <!-- export-omit:begin -->`docs/production_resilience.md`、`docs/LINEBOT_ALWAYS_ON.md`、<!-- export-omit:end -->`docs/CAPACITY.md`<!-- export-omit:begin -->、`docs/EXTERNAL_ACCESS.md`、`docs/nas_scheduled_sync_deployment.md`<!-- export-omit:end -->；容器部署（映像＋docker compose，給其他券商自架）`docs/CONTAINER_DEPLOYMENT.md`<!-- export-omit:begin -->；交付原始碼給其他券商（打包與驗證）`docs/FRAMEWORK_EXPORT.md`<!-- export-omit:end --><!-- export-omit:begin -->；EC2 的基礎設施 `deploy/aws/README.md`<!-- export-omit:end -->。
- 文件只描述現況；歷史規劃、架構檢視快照、版面診斷與設計稿已於 2026-09-18 移出 repo，需要時看 git 歷史（原檔名 docs/EXTRACTION_REDESIGN.md、docs/ARCHITECTURE_REVIEW_2026-07.md 與其 _VERIFY、docs/REPORT_LAYOUT_FIXES.md、docs/design/；刻意不加反引號，免得觸發文件契約測試的路徑檢查）。
