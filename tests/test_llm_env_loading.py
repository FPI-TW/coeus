"""scripts/_llm_env.py：LLM 專用環境檔的載入順序與金鑰預檢。

全程只碰 `tempfile` 產生的檔案，不碰 `/etc/default/report-mark-llm`，也不碰 repo 根 `.env`；
環境變數的改動都包在 `mock.patch.dict(os.environ)` 裡。金鑰一律是 gitleaks allowlist 內的假值。
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import _llm_env as le  # noqa: E402

FAKE_KEY = "fixed-test-secret-openai0"
PROJECT_ROOTS = {"app", "web", "scripts", "eval"}

# 「會呼叫 LLM」的判準：import 了呼叫層（線上串流、HTTP 客戶端、批次 CLI 包裝、批次鎖、評測 judge）。
# generate_brief.py 的 call_cli 交給 run_claude，也靠 `_claude_lock` 被掃到。
# scripts._ingest_core 是 sync 與上傳 worker 共用的單篇入庫核心：它自己不是入口（不取鎖、不載 llm 檔），
# 但 import 它的入口一樣會打行內標註、在 import 期解析 TAG_MODEL，所以算直接呼叫層。
DIRECT_LLM_MODULES = {
    "app.services.llm", "app.services.llm_http", "scripts._claude_cli", "scripts._claude_lock", "eval.judge",
    "scripts._ingest_core",
}
# 間接呼叫 LLM 的服務層（審查低 4）：問答受控重播這類入口不直接 import 呼叫層，只 import
# answer／retrieval_pipeline 等，模型常數卻一樣在 import 期解析——漏掃就會用「沒讀到 llm 檔」的設定。
INDIRECT_SUBMODULES = {
    "answer", "retrieval_pipeline", "faithfulness", "scope_router", "query_planner", "agentic_qa", "followups",
}
INDIRECT_LLM_MODULES = {f"app.services.{m}" for m in INDIRECT_SUBMODULES}
LLM_MODULES = DIRECT_LLM_MODULES | INDIRECT_LLM_MODULES
DIRECT_SUBMODULE_NAMES = {"llm", "llm_http", "_claude_cli", "_claude_lock", "judge", "_ingest_core"}
LLM_SUBMODULE_NAMES = DIRECT_SUBMODULE_NAMES | INDIRECT_SUBMODULES
LLM_SYMBOLS = {"run_claude", "stream_completion"}
KNOWN_ENTRIES = {
    "scripts/sync_new_reports.py", "scripts/tag_all_cli.py", "scripts/generate_summaries.py",
    "scripts/generate_titles.py", "scripts/extract_takeaways.py", "scripts/extract_signals.py",
    "scripts/generate_brief.py", "eval/run_ragas.py", "scripts/process_uploads.py", "scripts/ingest_connectors.py",
}
# 被間接層判準掃到、但**不呼叫 LLM** 的入口：只從間接層取常數或純函式。逐檔列出允許取用的名稱
# （含經模組別名取用的屬性）；一旦取用了其他名稱（例如 answer_question），豁免失效、測試紅，
# 那時要照規矩載入 llm 檔並預檢，而不是擴充這份清單了事。
NON_LLM_ENTRIES: dict[str, set[str]] = {
    "scripts/analyze_qa_log.py": {"NO_CONTEXT_MESSAGE", "OFF_TOPIC_MESSAGES"},
    # CPU 與遠端 rerank 的比對：取與線上相同的候選，只打 cross-encoder，不呼叫 LLM
    "scripts/compare_rerank_backends.py": {"rerank_head_first", "is_historical_question"},
    "scripts/eval_retrieval.py": {
        "_as_date", "build_context", "RECENCY_HALF_LIFE_DAYS", "RELEVANCE_BAND", "BAND_EPS", "ASK_DENSE_SCAN",
        "RETRIEVAL_K",
    },
    # 選篇的來源分布量測：檢索、重排、選篇，不呼叫 LLM
    "scripts/eval_source_diversity.py": {
        "build_context", "is_historical_question", "ASK_MAX_REPORTS_PER_SOURCE", "rerank_head_first",
        "retrieve_context",
    },
    "eval/dataset.py": {"NO_CONTEXT_MESSAGE", "OFF_TOPIC_MESSAGES", "TIME_SENSITIVE_MESSAGES"},
}


def _has_main_guard(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            left = node.test.left
            if isinstance(left, ast.Name) and left.id == "__name__":
                return True
    return False


def _imports_llm(tree: ast.Module, modules=None, submodules=None) -> bool:
    modules = LLM_MODULES if modules is None else modules
    submodules = LLM_SUBMODULE_NAMES if submodules is None else submodules
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name in modules for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = {a.name for a in node.names}
            if node.module in modules or names & LLM_SYMBOLS:
                return True
            if node.module in {"app.services", "scripts", "eval"} and names & submodules:
                return True
    return False


def _indirect_names(tree: ast.Module) -> set[str]:
    """從間接層取用的名稱：`from app.services.answer import X` 的 X，與模組別名上的屬性。"""
    names: set[str] = set()
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in INDIRECT_LLM_MODULES:
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module == "app.services":
            aliases |= {a.asname or a.name for a in node.names if a.name in INDIRECT_SUBMODULES}
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name in INDIRECT_LLM_MODULES:
                    names.add(f"<import {a.name}>")  # 整條路徑 import：無從逐一核對，一律不豁免
    accounted: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
            names.add(node.attr)
            accounted.add(id(node.value))
        elif (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
            and len(node.args) >= 2 and isinstance(node.args[0], ast.Name) and node.args[0].id in aliases
            and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)
        ):
            names.add(node.args[1].value)
            accounted.add(id(node.args[0]))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in aliases and id(node) not in accounted:
            names.add(f"<bare {node.id}>")  # 別名整個被傳出去：無從逐一核對
    return names


def _scanned_files() -> dict[str, ast.Module]:
    out = {}
    for path in sorted((REPO_ROOT / "scripts").glob("*.py")) + sorted((REPO_ROOT / "eval").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if _has_main_guard(tree) and _imports_llm(tree):
            out[str(path.relative_to(REPO_ROOT))] = tree
    return out


def _entry_files() -> dict[str, ast.Module]:
    return {rel: tree for rel, tree in _scanned_files().items() if rel not in NON_LLM_ENTRIES}


def _is_sys_path_insert(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr == "insert"
        and ast.unparse(stmt.value.func.value) == "sys.path"
    )


def _project_import(stmt: ast.stmt) -> str | None:
    if isinstance(stmt, ast.ImportFrom) and stmt.module and stmt.level == 0:
        return stmt.module if stmt.module.split(".")[0] in PROJECT_ROOTS else None
    if isinstance(stmt, ast.Import):
        for a in stmt.names:
            if a.name.split(".")[0] in PROJECT_ROOTS:
                return a.name
    return None


def _load_order_problem(tree: ast.Module) -> str | None:
    """sys.path.insert 之後的第一個專案 import 必須是 scripts._llm_env，下一句必須是 load_llm_env()。"""
    body = tree.body
    inserts = [i for i, s in enumerate(body) if _is_sys_path_insert(s)]
    if not inserts:
        return "找不到模組層的 sys.path.insert"
    before = [m for s in body[: inserts[0]] if (m := _project_import(s))]
    if before:
        return f"sys.path.insert 之前有專案 import：{before}"
    rest = body[inserts[0] + 1:]
    idx = next((i for i, s in enumerate(rest) if _project_import(s)), None)
    if idx is None or _project_import(rest[idx]) != "scripts._llm_env":
        return f"第一個專案 import 不是 scripts._llm_env：{idx is not None and _project_import(rest[idx])}"
    nxt = rest[idx + 1] if idx + 1 < len(rest) else None
    if not (
        isinstance(nxt, ast.Expr) and isinstance(nxt.value, ast.Call) and ast.unparse(nxt.value.func) == "load_llm_env"
    ):
        return f"緊接的下一句必須是 load_llm_env()，實得：{nxt is not None and ast.unparse(nxt)}"
    return None


def _calls(node: ast.AST, name: str) -> list[int]:
    return [
        n.lineno for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name
    ]


class LoadOrderAstTests(unittest.TestCase):
    """掃描所有入口檔，不寫死清單（審查 L6）：新入口只要 import 了 LLM 呼叫層就會被掃到。"""

    def test_scanner_finds_known_entries(self):
        """掃描器本身的健全性：找不到已知入口代表判準壞了，下面的斷言會空轉。"""
        self.assertLessEqual(KNOWN_ENTRIES, set(_entry_files()))

    def test_scanner_catches_indirect_entries(self):
        """只 import 間接層（例如之後的問答受控重播腳本）也算入口。"""
        main = "\nif __name__ == '__main__':\n    pass\n"
        for src in (
            "from app.services.retrieval_pipeline import retrieve_context",
            "from app.services import answer",
            "from app.services.answer import answer_question",
            "from app.services.faithfulness import check_answer",
            "import app.services.scope_router",
        ):
            with self.subTest(src=src):
                self.assertTrue(_imports_llm(ast.parse(src + main)))
        self.assertFalse(_imports_llm(ast.parse("from app.services.db import SessionFactory" + main)))

    def test_scanner_treats_ingest_core_importers_as_entries(self):
        """之後的上傳 worker 只 import 入庫核心（不直接碰 _claude_cli）也必須被當成 LLM 入口。"""
        main = "\nif __name__ == '__main__':\n    pass\n"
        for src in ("from scripts._ingest_core import ingest_one", "from scripts import _ingest_core"):
            with self.subTest(src=src):
                self.assertTrue(_imports_llm(ast.parse(src + main)))

    def test_ingest_core_is_not_an_entry(self):
        """入庫核心沒有 main guard、不呼叫 load_llm_env：載入與預檢是 import 它的入口的責任。"""
        tree = ast.parse((REPO_ROOT / "scripts" / "_ingest_core.py").read_text(encoding="utf-8"))
        self.assertFalse(_has_main_guard(tree))
        self.assertEqual(_calls(tree, "load_llm_env"), [])

    def test_non_llm_exemptions_are_exact_and_still_non_llm(self):
        """豁免的入口：必須仍被掃到（否則清單過期）、不 import 直接呼叫層、只取用列出的名稱。"""
        scanned = _scanned_files()
        for rel, allowed in NON_LLM_ENTRIES.items():
            with self.subTest(entry=rel):
                self.assertIn(rel, scanned, "不再被掃到就從 NON_LLM_ENTRIES 移除")
                tree = scanned[rel]
                self.assertFalse(
                    _imports_llm(tree, DIRECT_LLM_MODULES, DIRECT_SUBMODULE_NAMES),
                    "import 了直接呼叫層就不是「不呼叫 LLM」",
                )
                self.assertLessEqual(_indirect_names(tree), allowed, "取用了清單外的名稱：改為照規矩載入與預檢")

    def test_indirect_name_collector(self):
        tree = ast.parse(
            "from app.services import answer as _a\nfrom app.services.answer import X\n"
            "print(_a.Y, getattr(_a, 'Z', 1))\nf(_a)\n"
        )
        self.assertEqual(_indirect_names(tree), {"X", "Y", "Z", "<bare _a>"})

    def test_llm_env_is_first_project_import_and_loaded_immediately(self):
        for rel, tree in _entry_files().items():
            with self.subTest(entry=rel):
                self.assertIsNone(_load_order_problem(tree))

    def test_checker_rejects_wrong_orders(self):
        """檢查器本身要抓得到錯：專案 import 搶先、或 import 了卻沒緊接著呼叫。"""
        head = "import sys\nsys.path.insert(0, 'x')\n"
        good = head + "from scripts._llm_env import load_llm_env\nload_llm_env()\nfrom app.services import db\n"
        self.assertIsNone(_load_order_problem(ast.parse(good)))
        for bad in (
            head + "from app.services import db\nfrom scripts._llm_env import load_llm_env\nload_llm_env()\n",
            head + "from scripts._llm_env import load_llm_env\nfrom app.services import db\nload_llm_env()\n",
            "from app.services import db\n" + head,
            "import os\n",
        ):
            self.assertIsNotNone(_load_order_problem(ast.parse(bad)), bad)

    def test_require_llm_key_is_called_before_lock_in_same_scope(self):
        for rel, tree in _entry_files().items():
            with self.subTest(entry=rel):
                self.assertTrue(_calls(tree, "require_llm_key"), "入口必須呼叫 require_llm_key")
                scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.If))]
                for scope in scopes:
                    locks = [
                        n.lineno for stmt in scope.body for n in ast.walk(stmt)
                        if isinstance(n, ast.Call) and ast.unparse(n.func) == "claude_cli_lock_or_exit"
                    ]
                    requires = [ln for stmt in scope.body for ln in _calls(stmt, "require_llm_key")]
                    if locks and requires:
                        self.assertLess(min(requires), min(locks), "require_llm_key 要在取鎖之前")


class _EnvFileCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # 檔名刻意不叫 `.env`：tests/test_env_loading.py 的 AST 守門依檔名判定寫入目標
        self.path = Path(self._tmp.name) / "llm.env"
        patcher = mock.patch.dict(os.environ, {"LLM_ENV_FILE": str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("OPENAI_API_KEY", None)
        le._STATE.clear()
        self.addCleanup(le._STATE.clear)
        # 不讓 worktree 警告干擾輸出斷言（另有專門的測試）
        wt = mock.patch.object(le, "_warn_if_not_deploy_root")
        wt.start()
        self.addCleanup(wt.stop)

    def write(self, text: str) -> None:
        self.path.write_text(text, encoding="utf-8")

    def require(self, models) -> tuple[int | None, str]:
        err = io.StringIO()
        code = None
        with contextlib.redirect_stderr(err):
            try:
                le.require_llm_key(models)
            except SystemExit as exc:
                code = exc.code
        return code, err.getvalue()


class LoadTests(_EnvFileCase):
    def test_only_fills_missing_keys(self):
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\nSUMMARY_MODEL=gpt-6-luna\nTITLE_MODEL=gpt-6-luna\n")
        os.environ["TITLE_MODEL"] = "claude-sonnet-5"
        os.environ.pop("SUMMARY_MODEL", None)
        le.load_llm_env()
        self.assertEqual(os.environ["OPENAI_API_KEY"], FAKE_KEY)
        self.assertEqual(os.environ["SUMMARY_MODEL"], "gpt-6-luna")
        self.assertEqual(os.environ["TITLE_MODEL"], "claude-sonnet-5", "shell 顯式設的值優先")

    def test_missing_file_is_not_an_error_at_load(self):
        le.load_llm_env()
        self.assertEqual(le._STATE["error"], "missing")

    def test_permission_error_is_recorded_not_raised(self):
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            le.load_llm_env()
        self.assertEqual(le._STATE["error"], "permission")
        self.assertNotIn("OPENAI_API_KEY", os.environ)

    def test_duplicate_keys_are_not_loaded(self):
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\nOPENAI_API_KEY=fixed-test-secret-openai1\n")
        le.load_llm_env()
        self.assertEqual(le._STATE["duplicates"], ["OPENAI_API_KEY"])
        self.assertNotIn("OPENAI_API_KEY", os.environ)


class RequireTests(_EnvFileCase):
    def test_claude_models_are_rc2_even_with_key(self):
        """PR-M：claude-* 沒有 backend（CLI 已移除）——與打錯字同樣 rc=2，不再「不要求金鑰、只警告」。"""
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        le.load_llm_env()
        for models in (["claude-sonnet-5", "claude-haiku-4-5"], ["gpt-6-luna", "claude-sonnet-5"]):
            with self.subTest(models=models):
                code, out = self.require(models)
                self.assertEqual(code, 2)
                self.assertIn("不在白名單", out)
                self.assertIn("claude-sonnet-5", out)
                self.assertNotIn("fp=", out, "拒跑要在印金鑰指紋、放行之前")

    def test_key_present_prints_fingerprint_never_the_key(self):
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        le.load_llm_env()
        code, out = self.require(["gpt-6-luna"])
        self.assertIsNone(code)
        self.assertIn(f"fp={hashlib.sha256(FAKE_KEY.encode()).hexdigest()[:8]}", out)
        self.assertNotIn(FAKE_KEY, out)

    def test_duplicate_keys_rc2(self):
        """重複鍵可能是模型旋鈕本身：哪一行生效取決於讀的人，任何情況都拒跑。"""
        self.write("SUMMARY_MODEL=gpt-other\nSUMMARY_MODEL=gpt-6-luna\n")
        le.load_llm_env()
        code, out = self.require(["gpt-6-luna"])
        self.assertEqual(code, 2)
        self.assertIn("SUMMARY_MODEL", out)

    def test_unknown_model_rc2(self):
        le.load_llm_env()
        for name in ("sonnet", "deepseek-flash", "gpt-6-lun", "claude-haiku-4-5"):
            code, out = self.require([name])
            self.assertEqual(code, 2, name)
            self.assertIn("不在白名單", out)

    def test_permission_error_rc2_hints_the_file_group_without_leaking_key(self):
        """提示帶出檔案實際的擁有群組（stat 讀得到），不寫死任何帳號名。"""
        import grp

        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            le.load_llm_env()
        code, out = self.require(["gpt-6-luna"])
        self.assertEqual(code, 2)
        self.assertIn(f"檔案的群組是 {grp.getgrgid(os.stat(self.path).st_gid).gr_name}", out)
        self.assertNotIn(FAKE_KEY, out)

    def test_empty_env_value_blocks_file_and_hints_unset(self):
        """shell 裡 export 了空值：只補不存在的鍵，所以檔裡的金鑰進不來。"""
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        os.environ["OPENAI_API_KEY"] = ""
        le.load_llm_env()
        code, out = self.require(["gpt-6-luna"])
        self.assertEqual(code, 2)
        self.assertIn("unset OPENAI_API_KEY", out)
        self.assertNotIn(FAKE_KEY, out)

    def test_missing_file_hints_install(self):
        le.load_llm_env()
        code, out = self.require(["gpt-6-luna"])
        self.assertEqual(code, 2)
        self.assertIn("report-mark-llm.env.example", out)

    def test_file_without_key_hints_sudoedit(self):
        self.write("OPENAI_API_KEY=\n")
        le.load_llm_env()
        code, out = self.require(["gpt-6-luna"])
        self.assertEqual(code, 2)
        self.assertIn("sudoedit", out)


class InvalidProviderTests(_EnvFileCase):
    """審查 L1：`LLM_PROVIDER` 非空且不合法時批次預檢 rc=2 並印原始值（web 才退回 openai＋ERROR）。

    合法值是 `openai`、`opencode_go`；退役的 `deepseek`、`claude_cli`、`claude_only` 與拼錯的值若照 web 的規則退回
    openai，就變成照常計費——而批次拒跑不花錢，沒有容錯的理由。"""

    def test_invalid_provider_is_rc2_with_raw_value_even_with_key(self):
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        le.load_llm_env()
        for raw in ("claude-cli", "OpenAI-v2", " claude cli "):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"LLM_PROVIDER": raw}):
                code, out = self.require({"summary": "gpt-6-luna"})
                self.assertEqual(code, 2)
                self.assertIn(f"LLM_PROVIDER={raw!r}", out)
                self.assertNotIn("fp=", out, "拒跑要在印金鑰指紋、放行之前")

    def test_invalid_provider_from_the_env_file_is_rc2(self):
        """值寫在 /etc/default/report-mark-llm 裡同樣拒跑（load_llm_env 把它補進 os.environ）。"""
        os.environ.pop("LLM_PROVIDER", None)
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\nLLM_PROVIDER=claude-cli\n")
        le.load_llm_env()
        try:
            code, out = self.require(["gpt-6-luna"])
        finally:
            os.environ.pop("LLM_PROVIDER", None)
        self.assertEqual(code, 2)
        self.assertIn("LLM_PROVIDER='claude-cli'", out)

    def test_valid_spellings_pass(self):
        """合法值（含大小寫、前後空白，與 llm_models.provider 的正規化一致）與空值照常放行。"""
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        le.load_llm_env()
        for raw in ("openai", "OpenAI", " openai ", "opencode_go", " OpenCode_Go ", ""):
            with self.subTest(raw=raw), mock.patch.dict(
                os.environ, {"LLM_PROVIDER": raw, "OPENCODE_GO_API_KEY": FAKE_KEY},
            ):
                code, out = self.require({"summary": "gpt-6-luna"})
                self.assertIsNone(code, out)

    def test_retired_providers_are_rc2_and_say_so(self):
        """退役值：rc=2、印原始值、說明「已退役」，也告訴人怎麼真的停下批次。金鑰填了也一樣（不得照常計費）。"""
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        le.load_llm_env()
        for raw in ("deepseek", " DeepSeek ", "claude_cli", "claude_only", " Claude_Only "):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"LLM_PROVIDER": raw}):
                code, out = self.require({"summary": "gpt-6-luna"})
                self.assertEqual(code, 2)
                self.assertIn(f"LLM_PROVIDER={raw!r}", out)
                self.assertIn("已退役", out)
                self.assertIn("report-mark-sync.timer", out)
                self.assertNotIn("fp=", out)

    def test_web_still_falls_back_for_the_same_value(self):
        """對照：線上解析（llm_models.provider）對同一個值仍是退回 openai，不拋。"""
        from app.services import llm_models

        self.assertEqual(llm_models.provider({"LLM_PROVIDER": "claude-cli"}), llm_models.PROVIDER_OPENAI)
        self.assertEqual(llm_models.provider({"LLM_PROVIDER": "deepseek"}), llm_models.PROVIDER_OPENAI)

    def test_model_source_prints_the_raw_provider_value(self):
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": " OpenAI ", "SUMMARY_MODEL": ""}):
            self.assertEqual(le._model_source("summary", "gpt-6-luna"),
                             "LLM_PROVIDER=OpenAI 的 summary 預設 gpt-6-luna")


class DefaultProviderMissingFileTests(_EnvFileCase):
    """PR-28 的目的：`/etc/default/report-mark-llm` 缺檔時批次不得退回已失效的 CLI（PR-M 起 CLI 已不存在，
    這條照樣成立：缺檔＝缺金鑰的明確失敗）。

    LLM_PROVIDER 未設＝openai → 模型解析成 gpt-6-luna → 批次不讀 repo 根 `.env`、拿不到金鑰 →
    預檢 rc=2 並提示安裝（sync 殼把 rc=2 當帳號／環境型中止告警）。"""

    def test_unset_provider_and_missing_file_is_rc2(self):
        from app.services.llm_models import resolve_model

        with mock.patch.dict(os.environ, {"SUMMARY_MODEL": "", "TITLE_MODEL": ""}):
            os.environ.pop("LLM_PROVIDER", None)
            le.load_llm_env()  # 檔案不存在
            models = {"summary": resolve_model("summary"), "title": resolve_model("title")}
            self.assertEqual(models, {"summary": "gpt-6-luna", "title": "gpt-6-luna"})
            code, out = self.require(models)
        self.assertEqual(code, 2)
        self.assertIn("OPENAI_API_KEY", out)
        self.assertIn("report-mark-llm.env.example", out)
        self.assertIn("LLM_PROVIDER（未設，預設 openai）", out)
        self.assertNotIn("WARNING", out)


class HttpModelPrecheckTests(_EnvFileCase):
    """批次與評測都依白名單分派：白名單名稱只要有金鑰就放行；缺金鑰時 rc=2，
    並說出是哪個旋鈕（或 `LLM_PROVIDER` 的預設、`--model`）解析出來的。"""

    def setUp(self):
        super().setUp()
        for k in ("LLM_PROVIDER", "TITLE_MODEL", "TAG_MODEL", "SIGNAL_MODEL"):
            os.environ[k] = ""

    def test_batch_http_model_with_key_passes(self):
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        le.load_llm_env()
        code, out = self.require({"title": "gpt-6-luna", "tag": "gpt-6-luna"})
        self.assertIsNone(code, out)
        self.assertIn("fp=", out)
        self.assertNotIn(FAKE_KEY, out)

    def test_missing_key_names_the_knob(self):
        os.environ["TITLE_MODEL"] = "gpt-6-luna"
        le.load_llm_env()
        code, out = self.require({"title": "gpt-6-luna"})
        self.assertEqual(code, 2)
        self.assertIn("TITLE_MODEL=gpt-6-luna", out)
        self.assertIn("OPENAI_API_KEY", out)

    def test_missing_key_names_provider_default(self):
        os.environ["LLM_PROVIDER"] = "openai"
        le.load_llm_env()
        code, out = self.require({"tag": "gpt-6-luna"})
        self.assertEqual(code, 2)
        self.assertIn("LLM_PROVIDER=openai", out)

    def test_missing_key_names_cli_flag(self):
        le.load_llm_env()
        code, out = self.require({"signal": "gpt-other"})
        self.assertEqual(code, 2)
        self.assertIn("--model gpt-other", out)

    def test_no_entry_passes_http_dispatch_any_more(self):
        """PR-12 前的 `http_dispatch` 參數已移除：批次與評測同一套規則，傳了會 TypeError。"""
        for rel, tree in _entry_files().items():
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "require_llm_key":
                    with self.subTest(entry=rel):
                        self.assertNotIn("http_dispatch", {k.arg for k in node.keywords})


class BreakerMarkerPrecheckTests(_EnvFileCase):
    """斷路器標記（`data/.llm_breaker`）30 分鐘內：用到白名單模型的段 rc=2。"""

    def setUp(self):
        super().setUp()
        self.marker = Path(self._tmp.name) / "data" / ".llm_breaker"
        env = mock.patch.dict(os.environ, {"LLM_BREAKER_FILE": str(self.marker)})
        env.start()
        self.addCleanup(env.stop)
        self.write(f"OPENAI_API_KEY={FAKE_KEY}\n")
        le.load_llm_env()

    def _mark(self, age_s: float, round_id: str | None = None, text: str | None = None) -> None:
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            text = "ts=2026-09-24T00:00:00+00:00\n"
            if round_id:
                text += f"round={round_id}\n"
            text += "reason=最近 10 次有 5 次逾時\n"
        self.marker.write_text(text, encoding="utf-8")
        t = time.time() - age_s
        os.utime(self.marker, (t, t))

    def require_in_round(self, round_id, models):
        env = {"SYNC_ROUND_ID": round_id} if round_id else {}
        with mock.patch.dict(os.environ, env):
            if not round_id:
                os.environ.pop("SYNC_ROUND_ID", None)
            return self.require(models)

    def test_previous_round_marker_does_not_block_next_round(self):
        """審查中4：上一輪末段跳脫的標記（10 分鐘前）不得擋下一輪的匯入。"""
        self._mark(600, round_id="20260924_090000")
        code, out = self.require_in_round("20260924_120000", {"tag": "gpt-6-luna"})
        self.assertIsNone(code, out)

    def test_same_round_marker_blocks_regardless_of_age(self):
        """同一輪的標記一直擋到這一輪結束：一輪可超過 2.5 小時，30 分鐘規則擋不住後段。"""
        for age in (60, le.BREAKER_TTL_S + 5, 3 * 3600):
            with self.subTest(age=age):
                self._mark(age, round_id="20260924_090000")
                code, out = self.require_in_round("20260924_090000", {"summary": "gpt-6-luna"})
                self.assertEqual(code, 2, out)
                self.assertIn("本輪 sync", out)

    def test_manual_run_keeps_thirty_minute_rule(self):
        """手動執行（沒有輪次 id）：不管標記有沒有輪次，都照 30 分鐘規則。"""
        for round_id in ("20260924_090000", None):
            with self.subTest(marker_round=round_id):
                self._mark(60, round_id=round_id)
                code, out = self.require_in_round(None, {"summary": "gpt-6-luna"})
                self.assertEqual(code, 2, out)
                self.assertIn("30 分鐘內", out)
                self._mark(le.BREAKER_TTL_S + 5, round_id=round_id)
                code, out = self.require_in_round(None, {"summary": "gpt-6-luna"})
                self.assertIsNone(code, out)

    def test_roundless_marker_in_a_round_keeps_thirty_minute_rule(self):
        """排程輪次讀到手動執行寫的標記（沒有輪次 id）：照 30 分鐘規則。"""
        self._mark(60)
        code, _ = self.require_in_round("20260924_120000", {"summary": "gpt-6-luna"})
        self.assertEqual(code, 2)
        self._mark(le.BREAKER_TTL_S + 5)
        code, out = self.require_in_round("20260924_120000", {"summary": "gpt-6-luna"})
        self.assertIsNone(code, out)

    def test_empty_marker_blocks_within_ttl(self):
        """空標記檔（寫到一半、被清空）：沒有輪次 id，照 30 分鐘規則擋，訊息說明是空的（N07）。"""
        for round_id in (None, "20260924_120000"):
            with self.subTest(current_round=round_id):
                self._mark(60, text="")
                code, out = self.require_in_round(round_id, {"summary": "gpt-6-luna"})
                self.assertEqual(code, 2, out)
                self.assertIn("標記是空的", out)
                self._mark(le.BREAKER_TTL_S + 5, text="")
                code, out = self.require_in_round(round_id, {"summary": "gpt-6-luna"})
                self.assertIsNone(code, out)

    def test_round_id_is_single_line(self):
        with mock.patch.dict(os.environ, {"SYNC_ROUND_ID": "  20260924_090000\nx=1 "}):
            self.assertEqual(le.sync_round_id(), "20260924_090000")
        with mock.patch.dict(os.environ, {"SYNC_ROUND_ID": "  "}):
            self.assertIsNone(le.sync_round_id())

    def test_fresh_marker_blocks_http_segment(self):
        self._mark(60)
        code, out = self.require({"summary": "gpt-6-luna"})
        self.assertEqual(code, 2)
        self.assertIn("斷路器", out)
        self.assertIn("5 次逾時", out, "要帶出標記內容")
        self.assertNotIn(FAKE_KEY, out)

    def test_fresh_marker_blocks_every_model_segment(self):
        """每個有模型的段都走同一個供應商，白名單外的名稱在更前面就 rc=2，所以不會有繞過標記的段。
        沒有模型的段（--dry-run 之類）照常。"""
        self._mark(60)
        code, out = self.require({"summary": "claude-sonnet-5"})
        self.assertEqual(code, 2)
        self.assertIn("不在白名單", out)
        code, out = self.require({"brief": None})
        self.assertIsNone(code, out)

    def test_marker_expires_after_ttl(self):
        self._mark(le.BREAKER_TTL_S + 5)
        code, out = self.require({"summary": "gpt-6-luna"})
        self.assertIsNone(code, out)
        self._mark(le.BREAKER_TTL_S - 5)
        code, _ = self.require({"summary": "gpt-6-luna"})
        self.assertEqual(code, 2)

    def test_ttl_is_thirty_minutes(self):
        self.assertEqual(le.BREAKER_TTL_S, 30 * 60)

    def test_no_marker_passes(self):
        code, out = self.require({"summary": "gpt-6-luna"})
        self.assertIsNone(code, out)

    def test_default_path_is_repo_data(self):
        with mock.patch.dict(os.environ, {"LLM_BREAKER_FILE": ""}):
            self.assertEqual(le.breaker_path(), le.ROOT / "data" / ".llm_breaker")

    def test_conftest_points_marker_away_from_repo(self):
        """repo 根就是部署目錄：測試讓斷路器跳脫時不得寫進去（排程會 30 分鐘拒跑）。"""
        self.assertIn("LLM_BREAKER_FILE", (REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))


class FileKeyFingerprintTests(unittest.TestCase):
    """金鑰指紋的比對指令（docs/production_resilience.md）與預檢、web 同一套解析。"""

    def _fp(self, text: str) -> str | None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "llm.env"
            path.write_bytes(text.encode("utf-8"))
            return le.file_key_fingerprint(path)

    def test_quotes_whitespace_and_crlf_do_not_change_fingerprint(self):
        want = le.fingerprint(FAKE_KEY)
        for text in (
            f"OPENAI_API_KEY={FAKE_KEY}\n",
            f'OPENAI_API_KEY="{FAKE_KEY}"\n',
            f"OPENAI_API_KEY='{FAKE_KEY}'\n",
            f"OPENAI_API_KEY={FAKE_KEY}   \n",
            f"OPENAI_API_KEY={FAKE_KEY}\r\n",
            f"export OPENAI_API_KEY={FAKE_KEY}\n",
            f"# 註解\nOTHER=1\nOPENAI_API_KEY={FAKE_KEY}",
        ):
            with self.subTest(text=text):
                self.assertEqual(self._fp(text), want)

    def test_missing_or_empty_key_is_none(self):
        self.assertIsNone(self._fp("OTHER=1\n"))
        self.assertIsNone(self._fp("OPENAI_API_KEY=\n"))
        self.assertIsNone(self._fp('OPENAI_API_KEY=""\n'))

    def test_cli_prints_only_prefix_and_rc_reflects_match(self):
        with tempfile.TemporaryDirectory() as d:
            a, b, c = Path(d) / "web-copy", Path(d) / "llm-copy", Path(d) / "other-copy"
            a.write_text(f"OPENAI_API_KEY={FAKE_KEY}\n", encoding="utf-8")
            b.write_text(f'OPENAI_API_KEY="{FAKE_KEY}"\r\n', encoding="utf-8")
            c.write_text("OPENAI_API_KEY=fixed-test-secret-openai1\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(le.main([str(a), str(b)]), 0)
            self.assertIn(le.fingerprint(FAKE_KEY), out.getvalue())
            self.assertNotIn(FAKE_KEY, out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(le.main([str(a), str(c)]), 1)
                self.assertEqual(le.main([str(a), str(Path(d) / "missing")]), 1)


    def test_cli_duplicate_key_lines_warn_and_fail(self):
        """檔內重複的 OPENAI_API_KEY：systemd 取最後一行、load_env_file 取第一行，只比第一行會
        誤報一致。即使兩行相同也回 rc=1（多餘的行是輪替時忘了刪的舊行，遲早會分歧）。"""
        other = "fixed-test-secret-openai1"
        with tempfile.TemporaryDirectory() as d:
            web, llm = Path(d) / "web-copy", Path(d) / "llm-copy"
            web.write_text(f"OPENAI_API_KEY={FAKE_KEY}\n", encoding="utf-8")
            for text in (f"OPENAI_API_KEY={FAKE_KEY}\nOPENAI_API_KEY={other}\n",
                         f"OPENAI_API_KEY={FAKE_KEY}\nexport OPENAI_API_KEY='{FAKE_KEY}'\n"):
                with self.subTest(text=text):
                    llm.write_text(text, encoding="utf-8")
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertEqual(le.main([str(web), str(llm)]), 1)
                    printed = out.getvalue()
                    self.assertIn("有 2 行", printed)
                    self.assertIn("有重複的鍵", printed)
                    self.assertNotIn("\n一致", printed)
                    self.assertNotIn(FAKE_KEY, printed)
                    self.assertNotIn(other, printed)
            # 單份檔沒有重複：照舊只看指紋
            llm.write_text(f"OTHER=1\nOPENAI_API_KEY={FAKE_KEY}\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(le.main([str(web), str(llm)]), 0)


class WorktreeWarningTests(unittest.TestCase):
    def _warn(self, env: dict, worktree: bool) -> str:
        err = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(le, "_is_worktree", return_value=worktree):
            with contextlib.redirect_stderr(err):
                le._warn_if_not_deploy_root()
        return err.getvalue()

    def test_warns_when_root_differs_from_deploy_root(self):
        out = self._warn({"REPORT_MARK_ROOT": "/somewhere/else"}, worktree=False)
        self.assertIn("不與主 checkout 互斥", out)

    def test_warns_in_linked_worktree(self):
        self.assertIn("不是部署目錄", self._warn({"REPORT_MARK_ROOT": ""}, worktree=True))

    def test_quiet_in_deploy_checkout(self):
        self.assertEqual(self._warn({"REPORT_MARK_ROOT": str(le.ROOT)}, worktree=False), "")


class ConftestTests(unittest.TestCase):
    def test_tests_never_read_the_real_llm_env_file(self):
        self.assertNotEqual(le.env_file_path(), Path(le.DEFAULT_LLM_ENV_FILE))
        self.assertFalse(le.env_file_path().exists())


if __name__ == "__main__":
    unittest.main()
