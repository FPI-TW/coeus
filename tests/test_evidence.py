"""M4b 共用證據帳本（app/services/evidence.py）測試。

覆蓋：corpus 序列化、去重、evidence_id 決定性、受控建構器。
"""

import hashlib
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.services import evidence as ev  # noqa: E402
from app.services.trusted_market_data import TrustedDataPoint  # noqa: E402


def _ledger_with_corpus():
    led = ev.EvidenceLedger()
    e1 = led.add_corpus(report_id="r-1", file_name="a.pdf", market="TW",
                        report_date="2026-06-01")
    e2 = led.add_corpus(report_id="r-2", file_name="b.pdf", market="US",
                        report_date="2026-05-01")
    return led, e1, e2


class LedgerBasicsTests(unittest.TestCase):
    def test_corpus_roundtrip(self):
        led, e1, e2 = _ledger_with_corpus()
        manifest = led.to_manifest()
        self.assertEqual(manifest["schema_version"], ev.EVIDENCE_SCHEMA_VERSION)
        self.assertEqual([d["evidence_id"] for d in manifest["evidence"]], [e1.evidence_id, e2.evidence_id])
        self.assertEqual(manifest["evidence"][0]["report_id"], "r-1")

    def test_corpus_dedup_same_report(self):
        led = ev.EvidenceLedger()
        e1 = led.add_corpus(report_id="r-1")
        e2 = led.add_corpus(report_id="r-1", file_name="ignored-later.pdf")
        self.assertEqual(len(led), 1)
        self.assertEqual(e1.evidence_id, e2.evidence_id)
        self.assertEqual(e1, e2)  # 首次登錄勝（不可變）

    def test_chunk_level_ids_differ_from_report_level(self):
        led = ev.EvidenceLedger()
        a = led.add_corpus(report_id="r-1")
        b = led.add_corpus(report_id="r-1", chunk_id="c-9")
        self.assertNotEqual(a.evidence_id, b.evidence_id)
        self.assertEqual(len(led), 2)

    def test_evidence_id_deterministic_across_ledgers_and_order(self):
        led1 = ev.EvidenceLedger()
        led2 = ev.EvidenceLedger()
        a1 = led1.add_corpus(report_id="r-1")
        led1.add_corpus(report_id="r-2")
        led2.add_corpus(report_id="r-2")
        a2 = led2.add_corpus(report_id="r-1")
        self.assertEqual(a1.evidence_id, a2.evidence_id)


class ControlledConstructorsTests(unittest.TestCase):
    def test_from_trusted_point(self):
        point = TrustedDataPoint(
            value="1085.00", unit="TWD",
            as_of=datetime(2026, 7, 14, 5, 59, tzinfo=timezone.utc),
            published_at=datetime(2026, 7, 14, 5, 30, tzinfo=timezone.utc),
            url="https://example.com/quote/2330", source_type="exchange",
            profile_id="trusted-quote", snapshot_ref="snapshot://trusted-quote/p",
            canonical_payload=b"p",
            content_hash=hashlib.sha256(b"p").hexdigest(),
            provider="fake-quote", category="quote", subject="台積電 2330",
        )
        e = ev.from_trusted_point(point, retrieved_at="2026-07-14T06:00:00+00:00")
        self.assertEqual(e.kind, "external")
        self.assertEqual(e.source_type, "exchange")
        self.assertEqual(e.url, "https://example.com/quote/2330")
        self.assertEqual(e.content_hash, point.content_hash)
        self.assertEqual(e.profile_id, point.profile_id)
        self.assertEqual(e.snapshot_ref, point.snapshot_ref)
        self.assertEqual(e.published_at, "2026-07-14T05:30:00+00:00")

    def test_from_ext_source_requires_verified_adapter_metadata(self):
        e = ev.from_ext_source({
            "title": "新聞", "url": "https://e.com/a", "profile_id": "controlled-web",
            "snapshot_ref": "snapshot://controlled-web/a", "canonical_payload": b"a",
            "content_hash": hashlib.sha256(b"a").hexdigest(),
        }, retrieved_at="2026-07-14T06:00:00+00:00")
        self.assertEqual(e.source_type, "web")
        self.assertEqual(e.retrieved_at, "2026-07-14T06:00:00+00:00")

    def test_from_ext_source_rejects_non_http(self):
        with self.assertRaises(ValueError):
            ev.from_ext_source({"url": "javascript:alert(1)"}, retrieved_at=None)


class ManifestBuilderTests(unittest.TestCase):
    def test_manifest_from_answer(self):
        sources = [
            {"n": 1, "report_id": "r-1", "file_name": "a.pdf", "market": "TW",
             "report_date": "2026-06-01", "is_latest": True},
            {"n": 2, "report_id": "r-2", "file_name": "b.pdf", "market": None,
             "report_date": None, "is_latest": False},
        ]
        ext = [
            {"title": "新聞", "url": "https://e.com/a"},
            {"title": "壞的", "url": "not-a-url"},  # 無效外部來源跳過（fail-open）
        ]
        manifest = ev.manifest_from_answer(
            sources, ext, retrieved_at="2026-07-14T06:00:00+00:00"
        )
        kinds = [d["kind"] for d in manifest["evidence"]]
        self.assertEqual(kinds, ["corpus", "corpus"])

    def test_manifest_from_answer_empty_returns_none(self):
        self.assertIsNone(ev.manifest_from_answer([], [], retrieved_at=None))

    def test_unverified_model_external_source_is_not_evidence(self):
        """只有模型回傳的標題與網址沒有取得證據，不能進入帳本。"""
        manifest = ev.manifest_from_answer(
            [],
            [{"title": "模型自稱來源", "url": "https://attacker.example/a"}],
            retrieved_at="2026-07-14T06:00:00+00:00",
        )
        self.assertIsNone(manifest)


if __name__ == "__main__":
    unittest.main()
