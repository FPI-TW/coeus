"""E1d：回填腳本的純函式與 unit 契約，以及 store 的原地更新／重錨定 SQL。不碰 DB。"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.services import store

ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = ROOT / "deploy" / "systemd"
SERVICE = SYSTEMD / "report-mark-backfill.service"
TIMER = SYSTEMD / "report-mark-backfill.timer"


def _load():
    spec = importlib.util.spec_from_file_location("backfill_extraction", ROOT / "scripts" / "backfill_extraction.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["backfill_extraction"] = mod
    spec.loader.exec_module(mod)
    return mod


bf = _load()


def _directives(path: Path, key: str) -> list[str]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        if k.strip() == key:
            out.append(v.strip())
    return out


class ScriptTests(unittest.TestCase):
    def test_candidates_newest_first_nulls_last_and_version_mismatch_only(self):
        sql = " ".join(bf.CANDIDATES_SQL.split())
        self.assertIn("extraction_version IS DISTINCT FROM :target", sql, "只挑版本不同者；IS DISTINCT FROM 才含 NULL")
        self.assertIn("ORDER BY r.report_date DESC NULLS LAST, r.id", sql)
        self.assertIn("LIMIT :limit", sql)

    def test_budget_expires(self):
        b = bf.Budget(None)
        self.assertFalse(b.exhausted())
        b = bf.Budget(0.0001)
        time.sleep(0.02)
        self.assertTrue(b.exhausted())

    def test_resolve_path_falls_back_to_mirror_dir(self):
        with mock.patch.object(bf, "SRC", ROOT / "tests"):
            self.assertEqual(bf.resolve_path("/nonexistent/x.pdf", "conftest.py"), ROOT / "tests" / "conftest.py")
            self.assertIsNone(bf.resolve_path("/nonexistent/x.pdf", "nope-9f3c.pdf"))

    def test_backfill_updates_in_place_never_via_upsert_report(self):
        src = inspect.getsource(bf)
        self.assertNotIn("upsert_report(", src, "回填不得走 DELETE+INSERT 的 upsert_report——會 CASCADE 清掉摘錄與訊號")
        self.assertIn("replace_report_extraction(", src)
        self.assertIn("reanchor_takeaways(", src)
        self.assertIn("mark_report_extraction(", src, "抽不出字時要保留舊文、只標版本")

    def test_no_llm_and_no_claude_lock(self):
        src = inspect.getsource(bf)
        # `llm.` 比對不到 `llm_http`：HTTP 客戶端的符號要另外列，否則這條守門對新路徑空轉。
        # 批次呼叫層 `_claude_cli`（run_claude 的 HTTP 分派、斷路器、is_retryable）同理另列。
        for token in ("run_claude", "claude_cli_lock", "stream_completion", "llm.",
                      "llm_http", "complete_chat", "astream_chat", "_claude_cli"):
            self.assertNotIn(token, src)

    def test_each_report_commits_or_rolls_back_on_its_own(self):
        src = inspect.getsource(bf._backfill_path)
        self.assertGreaterEqual(src.count("await session.commit()"), 2)
        self.assertIn("await session.rollback()", inspect.getsource(bf.run))

    def test_r2_temp_directory_is_cleaned_when_backfill_raises(self):
        class _Storage:
            enabled = True

            def download_bytes(self, key):
                return b"pdf bytes"

        class _TrackedTemporaryDirectory:
            instances = []

            def __init__(self, **kwargs):
                self._real = tempfile.TemporaryDirectory(**kwargs)
                self.name = self._real.name
                self.cleaned = False
                self.instances.append(self)

            def cleanup(self):
                self.cleaned = True
                self._real.cleanup()

        async def _boom(*args, **kwargs):
            raise RuntimeError("extract failed")

        digest = __import__("hashlib").sha256(b"pdf bytes").hexdigest()
        row = ("rid", digest, "source.pdf", "/does-not-exist", "originals/aa/a.pdf", None)
        with mock.patch.object(bf, "resolve_path", return_value=None), \
             mock.patch.object(bf, "get_object_storage", return_value=_Storage()), \
             mock.patch.object(bf, "TemporaryDirectory", _TrackedTemporaryDirectory), \
             mock.patch.object(bf, "_backfill_path", _boom):
            with self.assertRaisesRegex(RuntimeError, "extract failed"):
                asyncio.run(bf.backfill_one(object(), row, "pypdf", "target", 0.6, 8))
        self.assertTrue(_TrackedTemporaryDirectory.instances[0].cleaned)
        self.assertFalse(Path(_TrackedTemporaryDirectory.instances[0].name).exists())

    def test_hybrid_prefers_valid_r2_over_mismatched_local_file(self):
        expected = __import__("hashlib").sha256(b"remote").hexdigest()
        captured = {}

        class _Storage:
            enabled = True
            mode = "hybrid"

            def download_bytes(self, key):
                return b"remote"

        async def _capture(_session, _rid, _hash, _name, path, *args, **_kwargs):
            captured["bytes"] = path.read_bytes()
            return "replaced"

        with tempfile.NamedTemporaryFile(suffix=".pdf") as local:
            local.write(b"stale-local")
            local.flush()
            row = ("rid", expected, "source.pdf", local.name, "originals/x/source.pdf", None)
            with mock.patch.object(bf, "get_object_storage", return_value=_Storage()), \
                 mock.patch.object(bf, "_backfill_path", _capture):
                self.assertEqual(asyncio.run(bf.backfill_one(object(), row, "pypdf", "target", 0.6, 8)), "replaced")
        self.assertEqual(captured["bytes"], b"remote")

    def test_r2_never_falls_back_to_mismatched_local_file(self):
        expected = __import__("hashlib").sha256(b"remote").hexdigest()

        class _Storage:
            enabled = True
            mode = "r2"

            def download_bytes(self, key):
                from app.services.object_storage import ObjectNotFound

                raise ObjectNotFound(key)

        with tempfile.NamedTemporaryFile(suffix=".pdf") as local:
            local.write(b"stale-local")
            local.flush()
            row = ("rid", expected, "source.pdf", local.name, "originals/x/source.pdf", None)
            with mock.patch.object(bf, "get_object_storage", return_value=_Storage()), \
                 mock.patch.object(bf, "_backfill_path") as helper:
                self.assertEqual(asyncio.run(bf.backfill_one(object(), row, "pypdf", "target", 0.6, 8)), "missing_file")
        helper.assert_not_called()

    def test_hybrid_refuses_upload_when_local_hash_is_stale(self):
        expected = __import__("hashlib").sha256(b"expected").hexdigest()

        class _Storage:
            enabled = True
            mode = "hybrid"
            uploads = []

            def upload_file(self, path, key, *, expected_sha256):
                self.uploads.append((path, key))

        storage = _Storage()
        with tempfile.NamedTemporaryFile(suffix=".pdf") as local:
            local.write(b"stale")
            local.flush()
            with mock.patch.object(bf, "get_object_storage", return_value=storage):
                with self.assertRaisesRegex(ValueError, "refusing R2 upload"):
                    asyncio.run(
                        bf._backfill_path(
                            object(), "rid", expected, "source.pdf", Path(local.name), "pypdf", "t", 0.6, 8
                        )
                    )
        self.assertEqual(storage.uploads, [])

    def test_local_source_replacement_is_rejected_before_extract_or_upload(self):
        original = b"original source"
        digest = __import__("hashlib").sha256(original).hexdigest()

        class _Storage:
            enabled = False
            mode = "local"

        with tempfile.NamedTemporaryFile(suffix=".pdf") as source:
            source.write(original)
            source.flush()

            def replace_then_resolve(*_args):
                Path(source.name).write_bytes(b"replaced source")
                return Path(source.name)

            row = ("rid", digest, "source.pdf", source.name, None, None)
            with mock.patch.object(bf, "get_object_storage", return_value=_Storage()), \
                 mock.patch.object(bf, "resolve_path", side_effect=replace_then_resolve), \
                 mock.patch.object(bf, "_backfill_path") as backfill:
                with self.assertRaisesRegex(RuntimeError, "snapshot SHA-256 mismatch"):
                    asyncio.run(bf.backfill_one(object(), row, "pypdf", "target", 0.6, 8))
        backfill.assert_not_called()

    def test_source_key_lost_race_is_detected_without_overwrite(self):
        data = b"verified source"
        digest = __import__("hashlib").sha256(data).hexdigest()
        uploads = []

        class _Storage:
            enabled = True

            def upload_file(self, path, key, *, expected_sha256):
                uploads.append((Path(path).read_bytes(), key, expected_sha256))

        class _Result:
            rowcount = 0

        class _Session:
            calls = []

            async def execute(self, stmt, params):
                self.calls.append((str(stmt), params))
                return _Result()

        with tempfile.NamedTemporaryFile(suffix=".pdf") as source:
            source.write(data)
            source.flush()
            session = _Session()
            with mock.patch.object(bf, "get_object_storage", return_value=_Storage()):
                with self.assertRaisesRegex(RuntimeError, "update lost race"):
                    asyncio.run(
                        bf._backfill_path(
                            session, "rid", digest, "source.pdf", Path(source.name), "pypdf", "target", 0.6, 8,
                            expected_source_object_key=None,
                        )
                    )
        self.assertEqual(uploads[0][2], digest)
        self.assertIn("IS NOT DISTINCT FROM", session.calls[0][0])
        self.assertIsNone(session.calls[0][1]["expected_old"])

    def test_dry_run_unpacks_six_columns_without_mutation(self):
        row = ("rid", "a" * 64, "source.pdf", "/unused", "originals/aa/source.pdf", None)

        class _Result:
            def __init__(self, value):
                self.value = value

            def scalar(self):
                return 1

            def all(self):
                return [row]

        class _Session:
            calls = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, stmt, params):
                self.calls.append(str(stmt))
                return _Result(None)

        session = _Session()
        args = SimpleNamespace(extractor="pdfplumber", max_minutes=None, dry_run=True, limit=1, batch_size=8)
        with mock.patch.object(bf, "SessionFactory", lambda: session), \
             mock.patch.object(bf, "get_object_storage", side_effect=AssertionError("must not touch R2")):
            self.assertEqual(asyncio.run(bf.run(args)), 0)
        self.assertEqual(len(session.calls), 2)


class _FakeChunkTable:
    """`report_chunk` 的最小替身：只認 --figures-only 用到的四種陳述式，其餘一律拒絕。"""

    def __init__(self, rows: list[dict], flags: dict, full_text: str):
        self.rows = rows
        self.flags = flags
        self.full_text = full_text
        self.statements: list[str] = []
        self.commits = 0

    async def execute(self, stmt, params=None):
        sql = " ".join(str(stmt).split())
        self.statements.append(sql)
        if sql.startswith("SELECT md5(full_text)"):
            return SimpleNamespace(scalar=lambda: __import__("hashlib").md5(self.full_text.encode()).hexdigest())
        if sql.startswith("DELETE FROM research.report_chunk"):
            self.rows[:] = [r for r in self.rows if r["content"][: params["n"]] != params["mark"]]
            return SimpleNamespace()
        if sql.startswith("SELECT COALESCE(max(chunk_index)"):
            nxt = max((r["chunk_index"] for r in self.rows), default=-1) + 1
            return SimpleNamespace(scalar=lambda: nxt)
        if sql.startswith("INSERT INTO research.report_chunk"):
            self.rows.extend({"id": r["id"], "chunk_index": r["chunk_index"], "content": r["content"]} for r in params)
            return SimpleNamespace()
        if sql.startswith("UPDATE research.research_report SET quality_flags"):
            self.flags.update(__import__("json").loads(params["flags"]))
            return SimpleNamespace()
        raise AssertionError(f"--figures-only 不該執行這個陳述式：{sql}")

    async def commit(self):
        self.commits += 1


class FiguresOnlyTests(unittest.TestCase):
    """`--figures-only`：既有片段的 id 與 chunk_index 不變、full_text 不寫、摘錄不碰。"""

    FIG = "【圖表】圖8：季營業收入\n1Q22：3,786\n2Q22：3,309"

    def _run(self, session, res):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(bf, "extract_text", return_value=res), \
             mock.patch.dict(sys.modules, {"app.services.embed": SimpleNamespace(
                 embed_texts=lambda chunks, batch_size=8: [[0.5, 0.25] for _ in chunks])}), \
             mock.patch.object(bf.cache, "read_record", return_value=None):
            path = Path(tmp) / "a.pdf"
            path.write_bytes(b"x")
            return asyncio.run(bf._backfill_figures(session, "rid", "hash", path, "pdfplumber", 8))

    @staticmethod
    def _res(figures=(), text="全文", extractor="pdfplumber", error=None, scanned=False):
        return SimpleNamespace(text=text, figures=figures, extractor=extractor, error=error, scanned=scanned)

    def test_figure_chunks_are_appended_and_existing_rows_untouched(self):
        existing = [{"id": f"id-{i}", "chunk_index": i, "content": f"正文片段 {i}"} for i in range(3)]
        session = _FakeChunkTable([dict(r) for r in existing], {"quality_score": 0.9}, "全文")
        kind = self._run(session, self._res(figures=((4, self.FIG), (5, self.FIG.replace("圖8", "圖9")))))
        self.assertEqual(kind, "figures_added")
        self.assertEqual(session.rows[:3], existing, "既有片段的 id、chunk_index、內容都不得變動")
        self.assertEqual([r["chunk_index"] for r in session.rows[3:]], [3, 4])
        self.assertTrue(all(r["content"].startswith("【圖表】") for r in session.rows[3:]))
        self.assertEqual(session.flags, {"quality_score": 0.9, "figure_blocks": 2})
        self.assertEqual(session.commits, 1)

    def test_rerun_replaces_only_previous_figure_chunks(self):
        rows = [
            {"id": "id-0", "chunk_index": 0, "content": "正文片段 0"},
            {"id": "id-1", "chunk_index": 1, "content": "正文片段 1"},
            {"id": "old-fig", "chunk_index": 2, "content": "【圖表】舊的圖表片段"},
        ]
        session = _FakeChunkTable(rows, {}, "全文")
        self._run(session, self._res(figures=((4, self.FIG),)))
        self.assertEqual([(r["id"], r["chunk_index"]) for r in session.rows[:2]], [("id-0", 0), ("id-1", 1)])
        self.assertEqual(len(session.rows), 3)
        self.assertEqual((session.rows[2]["chunk_index"], session.rows[2]["content"]), (2, self.FIG))
        self.assertNotEqual(session.rows[2]["id"], "old-fig")

    def test_no_figures_still_marks_the_report_done(self):
        for res in (self._res(), self._res(extractor="pypdf", figures=((1, self.FIG),)), self._res(error="boom")):
            session = _FakeChunkTable([{"id": "id-0", "chunk_index": 0, "content": "正文"}], {}, "全文")
            self.assertEqual(self._run(session, res), "figures_none")
            self.assertEqual(len(session.rows), 1)
            self.assertEqual(session.flags, {"figure_blocks": 0})

    def test_never_writes_full_text_or_touches_takeaways(self):
        src = inspect.getsource(bf._backfill_figures)
        for banned in ("replace_report_extraction", "reanchor_takeaways", "mark_report_extraction", "upload_file"):
            self.assertNotIn(banned, src)
        for sql in (bf.FIGURES_DELETE_SQL, bf.FIGURES_INSERT_SQL, bf.FIGURES_MARK_SQL):
            self.assertNotIn("full_text", sql)
            self.assertNotIn("report_takeaway", sql)
        self.assertIn("left(content, :n) = :mark", bf.FIGURES_DELETE_SQL)

    def test_differing_text_is_counted_not_rewritten(self):
        bf._FIGURE_TALLY.update({"chunks": 0, "text_differs": 0})
        session = _FakeChunkTable([], {}, "庫內的全文")
        self._run(session, self._res(figures=((1, self.FIG),), text="重抽的全文"))
        self.assertEqual(bf._FIGURE_TALLY["text_differs"], 1)
        self.assertEqual(session.full_text, "庫內的全文")

    def test_candidates_are_current_version_pdfplumber_without_the_flag(self):
        sql = " ".join(bf.FIGURES_CANDIDATES_SQL.split())
        self.assertIn("r.extraction_version = :target", sql)
        self.assertIn("r.extractor = 'pdfplumber'", sql)
        self.assertIn("-> 'figure_blocks') IS NULL", sql)
        self.assertIn("ORDER BY r.report_date DESC NULLS LAST", sql)

    def test_full_backfill_chunks_text_then_figures(self):
        src = inspect.getsource(bf._backfill_path)
        self.assertIn("chunk_document(to_chunk, res.figures)", src)


class StoreTests(unittest.TestCase):
    def test_replace_report_extraction_updates_by_id_and_replaces_chunks(self):
        src = inspect.getsource(store.replace_report_extraction)
        self.assertIn("DELETE FROM research.report_chunk WHERE report_id = :rid", src)
        self.assertIn("UPDATE research.research_report SET", src)
        self.assertNotIn("DELETE FROM research.research_report", src, "原地更新不得刪研報列")
        for col in ("full_text", "extractor", "extraction_version", "quality_score", "quality_flags",
                    "page_count", "pages_failed", "needs_review"):
            self.assertIn(f"{col} = ", src)

    def test_reanchor_rewrites_sha_for_every_row_even_when_unanchored(self):
        src = inspect.getsource(store.reanchor_takeaways)
        self.assertIn("text_sha256 = :sha", src)
        self.assertIn("quote_start = :qs", src)
        self.assertIn('"qs": a.start if a else None', src)

    def test_mark_keeps_text_and_flags_review(self):
        src = inspect.getsource(store.mark_report_extraction)
        self.assertNotIn("full_text", src)
        self.assertIn("needs_review = true", src)


# export-omit:begin
class UnitContractTests(unittest.TestCase):
    def test_units_exist(self):
        self.assertTrue(SERVICE.is_file() and TIMER.is_file())

    def test_service_runs_the_script_with_explicit_extractor_and_budget(self):
        exec_ = _directives(SERVICE, "ExecStart")[0]
        self.assertIn("scripts/backfill_extraction.py", exec_)
        self.assertIn("--extractor pdfplumber", exec_, "回填目標不該跟環境檔的 EXTRACTOR 漂")
        self.assertIn("--max-minutes 240", exec_)
        self.assertIn("REPORT_MARK_ROOT", exec_)

    def test_service_timeout_exceeds_budget(self):
        timeout = int(_directives(SERVICE, "TimeoutStartSec")[0])
        self.assertGreater(timeout, 240 * 60 + 600, "逾時要大於預算＋最後一篇的收尾，否則 systemd 會在收尾時砍掉它")

    def test_service_is_oneshot_with_hardcoded_home_and_alert_chain(self):
        self.assertEqual(_directives(SERVICE, "Type"), ["oneshot"])
        self.assertEqual(_directives(SERVICE, "OnFailure"), ["report-mark-alert@%n.service"])
        homes = [v for v in _directives(SERVICE, "Environment") if v.startswith("HOME=")]
        self.assertEqual(homes, ["HOME=/home/kashionz"])
        self.assertTrue(any("EnvironmentFile" in ln for ln in SERVICE.read_text(encoding="utf-8").splitlines()))

    def test_timer_runs_at_one_am_and_never_catches_up(self):
        self.assertEqual(_directives(TIMER, "OnCalendar"), ["*-*-* 01:00:00"])
        self.assertEqual(_directives(TIMER, "Persistent"), ["false"], "E1 共識第 7 條：錯過的一晚不補跑")

    def test_sync_env_example_switches_extractor(self):
        env = SYSTEMD / "report-mark-sync.env.example"
        self.assertEqual(_directives(env, "EXTRACTOR"), ["pdfplumber"])
# export-omit:end


if __name__ == "__main__":
    unittest.main()
