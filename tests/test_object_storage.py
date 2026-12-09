"""R2 storage seam: deterministic keys, fail-closed config, and temporary parser files."""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import config
from app.services import object_storage as storage_module


class ObjectStorageConfigTests(unittest.TestCase):
    def test_default_mode_is_local(self):
        with patch.dict(os.environ, {"OBJECT_STORAGE_MODE": "local"}, clear=False):
            self.assertEqual(config._load().object_storage_mode, "local")

    def test_r2_without_credentials_fails_closed(self):
        with patch.dict(
            os.environ,
            {"OBJECT_STORAGE_MODE": "r2"},
            clear=False,
        ), patch.dict(
            os.environ,
            {key: "" for key in ("R2_ENDPOINT_URL", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")},
            clear=False,
        ):
            with self.assertRaisesRegex(ValueError, "R2_ENDPOINT_URL"):
                config._load()

    def test_presign_ttl_rejects_values_over_one_hour(self):
        with patch.dict(os.environ, {"R2_PRESIGN_TTL_SECONDS": "3601"}, clear=False):
            with self.assertRaisesRegex(ValueError, "1..3600"):
                config._load()


class ObjectKeyTests(unittest.TestCase):
    def test_canonical_keys(self):
        digest = "a" * 64
        self.assertEqual(storage_module.original_object_key(digest, "source.PDF"), f"originals/aa/{digest}.pdf")
        with self.assertRaises(ValueError):
            storage_module.original_object_key(digest, "no-extension")

    def test_no_such_bucket_is_not_confirmed_object_missing(self):
        class _ClientError(Exception):
            response = {"Error": {"Code": "NoSuchBucket"}}

        class _Client:
            def head_object(self, **kwargs):
                raise _ClientError("bucket missing")

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with self.assertRaises(storage_module.ObjectStorageError) as caught:
            storage.head_object("originals/aa/a.pdf")
        self.assertNotIsInstance(caught.exception, storage_module.ObjectNotFound)

    def test_ping_is_one_cheap_list_call_and_a_missing_bucket_fails_it(self):
        """健康探測用的 ping：一次 MaxKeys=1 的 list；bucket 不見必須是失敗，不是「沒有物件」。"""
        calls = []

        class _ClientError(Exception):
            response = {"Error": {"Code": "NoSuchBucket"}}

        class _Client:
            broken = False

            def list_objects_v2(self, **kwargs):
                calls.append(kwargs)
                if self.broken:
                    raise _ClientError("bucket missing")
                return {"KeyCount": 0}

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        self.assertIsNone(storage.ping())
        self.assertEqual(calls, [{"Bucket": "bucket", "MaxKeys": 1}])
        storage._client.broken = True
        with self.assertRaises(storage_module.ObjectStorageError):
            storage.ping()

    def test_list_objects_follows_pagination_and_returns_sizes(self):
        """R2 inbox 以大小比對決定要不要拉：翻頁要跟完，大小要轉成 int。"""
        pages = [
            {"Contents": [{"Key": "inbox/a.pdf", "Size": 3}], "IsTruncated": True, "NextContinuationToken": "t"},
            {"Contents": [{"Key": "inbox/b.pdf", "Size": "5"}], "IsTruncated": False},
        ]
        calls = []

        class _Client:
            def list_objects_v2(self, **kwargs):
                calls.append(kwargs)
                return pages[len(calls) - 1]

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        self.assertEqual(storage.list_objects("inbox/"), [("inbox/a.pdf", 3), ("inbox/b.pdf", 5)])
        self.assertEqual(calls[1]["ContinuationToken"], "t")

    def test_transport_upload_carries_metadata_and_is_not_create_only(self):
        """inbox 是傳輸用的副本：可覆寫（不帶 IfNoneMatch），metadata 帶 mtime 給拉的那端。"""
        captured = {}

        class _Client:
            def upload_file(self, **kwargs):
                captured.update(kwargs)

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "報告.pdf"
            path.write_bytes(b"%PDF")
            storage.put_transport_file(path, "inbox/報告.pdf", metadata={"mtime": "1700000000"})
        self.assertEqual(captured["Key"], "inbox/報告.pdf")
        self.assertEqual(captured["ExtraArgs"]["Metadata"], {"mtime": "1700000000"})
        self.assertEqual(captured["ExtraArgs"]["ContentType"], "application/pdf")
        self.assertNotIn("IfNoneMatch", captured["ExtraArgs"])

    def _status_storage(self, client):
        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = client
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        return storage

    def test_status_object_put_is_overwritable_json(self):
        """beacons/ 的狀態物件每次覆寫：不帶 IfNoneMatch（originals/ 才是 create-only）。"""
        captured = {}

        class _Client:
            def put_object(self, **kwargs):
                captured.update(kwargs)

        self._status_storage(_Client()).put_status_object("beacons/office.json", b"{}")
        self.assertEqual(captured, {"Bucket": "bucket", "Key": "beacons/office.json", "Body": b"{}",
                                    "ContentType": "application/json"})

    def test_status_object_get_returns_body_and_server_timestamp(self):
        """年齡要用 R2 蓋的 LastModified 算（不信任發布端的時鐘），所以讀取端一併回傳。"""
        modified = datetime(2026, 10, 12, 8, 0, tzinfo=timezone.utc)
        closed = []

        class _Body:
            def __init__(self, data):
                self.data = data

            def read(self, n=-1):
                return self.data[:n] if n >= 0 else self.data

            def close(self):
                closed.append(True)

        def client(response):
            class _Client:
                def get_object(self, **_kwargs):
                    return response
            return _Client()

        ok = {"Body": _Body(b'{"v":1}'), "LastModified": modified, "ContentLength": 7}
        self.assertEqual(self._status_storage(client(ok)).get_status_object("beacons/office.json", max_bytes=64),
                         (b'{"v":1}', modified))
        self.assertEqual(closed, [True])

        refused = (
            {"Body": _Body(b"x" * 100), "LastModified": modified, "ContentLength": 100},   # 宣告的長度超過上限
            {"Body": _Body(b"x" * 100), "LastModified": modified, "ContentLength": 3},     # 宣告說謊，本體超過上限
            {"Body": _Body(b"{}"), "ContentLength": 2},                                    # 沒有 LastModified
            {"Body": _Body(b"{}"), "LastModified": modified.replace(tzinfo=None), "ContentLength": 2},
        )
        for response in refused:
            with self.subTest(response={k: v for k, v in response.items() if k != "Body"}):
                with self.assertRaises(storage_module.ObjectStorageError):
                    self._status_storage(client(response)).get_status_object("beacons/office.json", max_bytes=64)

    def test_status_object_missing_is_object_not_found(self):
        class _ClientError(Exception):
            response = {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}

        class _Client:
            def get_object(self, **_kwargs):
                raise _ClientError()

        with self.assertRaises(storage_module.ObjectNotFound):
            self._status_storage(_Client()).get_status_object("beacons/office.json", max_bytes=64)

    def test_no_such_key_is_confirmed_missing(self):
        class _ClientError(Exception):
            response = {"Error": {"Code": "NoSuchKey"}}

        class _Client:
            def head_object(self, **kwargs):
                raise _ClientError("key missing")

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with self.assertRaises(storage_module.ObjectNotFound):
            storage.head_object("originals/aa/a.pdf")

    def test_generated_upload_stores_full_sha_metadata_without_changing_key_contract(self):
        captured = {}

        class _Client:
            def put_object(self, **kwargs):
                captured.update(kwargs)

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        key = storage_module.original_object_key("c" * 64, "source.pdf")
        storage.upload_bytes(b"pdf", key)
        self.assertEqual(key, f"originals/cc/{'c' * 64}.pdf")
        self.assertEqual(
            captured["Metadata"]["sha256"], "c35b21d6ca39aa7cc3b79a705d989f1a6e88b99ab43988d74048799e3db926a3"
        )
        self.assertEqual(captured["IfNoneMatch"], "*")

    def test_original_upload_file_stores_full_sha_metadata(self):
        captured = {}

        class _Client:
            def put_object(self, **kwargs):
                captured.update(kwargs)

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with tempfile.NamedTemporaryFile(suffix=".pdf") as source:
            source.write(b"original PDF")
            source.flush()
            storage.upload_file(
                source.name, "originals/aa/example.pdf",
                expected_sha256="0457795fb83ad7301b316c4973f24b3069c8aa9fae7bdc8003bbad61afd72541",
            )
        self.assertEqual(
            captured["Metadata"]["sha256"],
            "0457795fb83ad7301b316c4973f24b3069c8aa9fae7bdc8003bbad61afd72541",
        )
        self.assertEqual(captured["IfNoneMatch"], "*")

    def test_upload_file_rejects_replaced_source_before_any_remote_write(self):
        captured = []

        class _Client:
            def put_object(self, **kwargs):
                captured.append(kwargs)

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with tempfile.NamedTemporaryFile(suffix=".pdf") as source:
            source.write(b"verified before caller upload")
            source.flush()
            expected = hashlib.sha256(Path(source.name).read_bytes()).hexdigest()
            source.seek(0)
            source.truncate(0)
            source.write(b"replacement after caller hash")
            source.flush()
            with self.assertRaises(storage_module.ObjectStorageError):
                storage.upload_file(source.name, "originals/aa/example.pdf", expected_sha256=expected)
        self.assertEqual(captured, [])

    def test_create_only_existing_object_with_same_full_sha_is_idempotent(self):
        data = b"same generated PDF"
        digest = hashlib.sha256(data).hexdigest()
        calls = []

        class _PreconditionFailed(Exception):
            response = {"Error": {"Code": "PreconditionFailed"}}

        class _Client:
            def put_object(self, **kwargs):
                calls.append(("put", kwargs))
                raise _PreconditionFailed("already exists")

            def head_object(self, **kwargs):
                calls.append(("head", kwargs))
                return {"Metadata": {"sha256": digest}}

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        storage.upload_bytes(data, "generated/doc/base-aaaaaaaaaaaa.pdf")
        self.assertEqual([call[0] for call in calls], ["put", "head"])
        self.assertEqual(calls[0][1]["IfNoneMatch"], "*")

    def test_create_only_rejects_same_key_with_different_full_sha(self):
        """A 12-character generated-key collision must never replace the first full digest."""
        original = b"first PDF bytes"
        replacement = b"second PDF bytes"
        stored_digest = hashlib.sha256(original).hexdigest()
        attempted_writes = []

        class _PreconditionFailed(Exception):
            response = {"Error": {"Code": "412"}}

        class _Client:
            def put_object(self, **kwargs):
                attempted_writes.append(kwargs)
                raise _PreconditionFailed("already exists")

            def head_object(self, **kwargs):
                return {"Metadata": {"sha256": stored_digest}}

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        # The common key represents the otherwise astronomically unlikely equal-12-prefix case.
        with self.assertRaises(storage_module.ObjectStorageError):
            storage.upload_bytes(replacement, "generated/doc/base-aaaaaaaaaaaa.pdf")
        self.assertEqual(len(attempted_writes), 1)
        self.assertEqual(attempted_writes[0]["IfNoneMatch"], "*")

    def test_create_only_rejects_existing_object_without_full_sha_metadata(self):
        class _PreconditionFailed(Exception):
            response = {"Error": {"Code": "PreconditionFailed"}}

        class _Client:
            def put_object(self, **_kwargs):
                raise _PreconditionFailed("already exists")

            def head_object(self, **_kwargs):
                return {"Metadata": {}}

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with self.assertRaises(storage_module.ObjectStorageError):
            storage.upload_bytes(b"pdf", "generated/doc/base-aaaaaaaaaaaa.pdf")

    def test_concurrent_create_only_uploads_have_one_winner_and_never_overwrite(self):
        key = "generated/doc/base-aaaaaaaaaaaa.pdf"
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        objects: dict[str, tuple[bytes, str]] = {}
        successful_puts = 0

        class _PreconditionFailed(Exception):
            response = {"Error": {"Code": "PreconditionFailed"}}

        class _Client:
            def put_object(self, **kwargs):
                nonlocal successful_puts
                barrier.wait()
                with lock:
                    if kwargs["Key"] in objects:
                        raise _PreconditionFailed("already exists")
                    body = kwargs["Body"]
                    payload = body.read() if hasattr(body, "read") else body
                    objects[kwargs["Key"]] = (payload, kwargs["Metadata"]["sha256"])
                    successful_puts += 1

            def head_object(self, **kwargs):
                with lock:
                    _payload, digest = objects[kwargs["Key"]]
                return {"Metadata": {"sha256": digest}}

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(storage.upload_bytes, data, key)
                for data in (b"winner", b"loser")
            ]
            outcomes = [future.exception() for future in futures]
        self.assertEqual(successful_puts, 1)
        self.assertEqual(sum(error is None for error in outcomes), 1)
        self.assertIsInstance(next(error for error in outcomes if error is not None), storage_module.ObjectStorageError)
        self.assertIn(objects[key][0], {b"winner", b"loser"})

    def test_create_only_put_service_error_is_not_treated_as_idempotent(self):
        class _Client:
            def put_object(self, **_kwargs):
                raise RuntimeError("network down")

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with self.assertRaises(storage_module.ObjectStorageError):
            storage.upload_bytes(b"pdf", "generated/doc/base-aaaaaaaaaaaa.pdf")

    def test_presign_uses_configured_bounded_ttl(self):
        captured = {}

        class _Client:
            def generate_presigned_url(self, *args, **kwargs):
                captured["args"] = args
                captured.update(kwargs)
                return "https://private.example.test/presigned"

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket", r2_presign_ttl_seconds=3600)
        self.assertEqual(storage.presign_get("generated/doc/base.pdf"), "https://private.example.test/presigned")
        self.assertEqual(captured["ExpiresIn"], 3600)

    def test_concurrent_first_client_call_builds_once(self):
        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage.settings = SimpleNamespace()
        calls = 0
        calls_lock = threading.Lock()
        client = object()

        def factory():
            nonlocal calls
            with calls_lock:
                calls += 1
            time.sleep(0.03)
            return client

        storage._build_client = factory
        with ThreadPoolExecutor(max_workers=8) as executor:
            clients = list(executor.map(lambda _unused: storage._get_client(), range(8)))
        self.assertEqual(calls, 1)
        self.assertTrue(all(value is client for value in clients))

    def test_concurrent_get_object_storage_constructs_one_shared_singleton(self):
        original = storage_module._STORAGE
        storage_module._STORAGE = None
        calls = 0
        calls_lock = threading.Lock()
        barrier = threading.Barrier(8)
        singleton = object()

        def factory():
            nonlocal calls
            with calls_lock:
                calls += 1
            # Keep the constructor active long enough for every barrier-released caller
            # to race the module-level check/assignment.
            time.sleep(0.03)
            return singleton

        try:
            with patch.object(storage_module, "ObjectStorage", side_effect=factory):
                def get_after_barrier(_unused):
                    barrier.wait()
                    return storage_module.get_object_storage()

                with ThreadPoolExecutor(max_workers=8) as executor:
                    values = list(executor.map(get_after_barrier, range(8)))
        finally:
            storage_module._STORAGE = original
        self.assertEqual(calls, 1)
        self.assertTrue(all(value is singleton for value in values))

    def test_download_bytes_closes_streaming_body_on_success(self):
        class _Body:
            closed = False

            def read(self):
                return b"PDF"

            def close(self):
                self.closed = True

        body = _Body()

        class _Client:
            def get_object(self, **_kwargs):
                return {"Body": body}

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        self.assertEqual(storage.download_bytes("generated/doc/base.pdf"), b"PDF")
        self.assertTrue(body.closed)

    def test_download_bytes_closes_streaming_body_on_read_failure(self):
        class _Body:
            closed = False

            def read(self):
                raise RuntimeError("stream failed")

            def close(self):
                self.closed = True

        body = _Body()

        class _Client:
            def get_object(self, **_kwargs):
                return {"Body": body}

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket")
        with self.assertRaises(storage_module.ObjectStorageError):
            storage.download_bytes("generated/doc/base.pdf")
        self.assertTrue(body.closed)


if __name__ == "__main__":
    unittest.main()


class PresignContentDispositionTests(unittest.TestCase):
    """跨來源 302 之後 `<a download>` 失效，原檔名只能靠 presign 的 ResponseContentDisposition 帶回。"""

    def _storage(self, captured: dict):
        class _Client:
            def generate_presigned_url(self, *args, **kwargs):
                captured["args"] = args
                captured.update(kwargs)
                return "https://private.example.test/presigned"

        storage = storage_module.ObjectStorage()
        storage.mode = "r2"
        storage._client = _Client()
        storage.settings = SimpleNamespace(r2_bucket="bucket", r2_presign_ttl_seconds=3600)
        return storage

    def test_presign_without_filename_sends_no_disposition(self):
        captured: dict = {}
        self._storage(captured).presign_get("originals/aa/" + "a" * 64 + ".pdf")
        self.assertNotIn("ResponseContentDisposition", captured["Params"])

    def test_presign_with_cjk_filename_uses_rfc5987_and_ascii_fallback(self):
        captured: dict = {}
        self._storage(captured).presign_get(
            "originals/aa/" + "a" * 64 + ".pdf", filename="台積電(2330).pdf", inline=True,
        )
        header = captured["Params"]["ResponseContentDisposition"]
        self.assertTrue(header.startswith("inline; "), header)
        self.assertIn("filename*=UTF-8''%E5%8F%B0%E7%A9%8D%E9%9B%BB%282330%29.pdf", header)
        # ASCII 回退不得含非 ASCII 或引號；CJK 全被換成底線但副檔名保留
        self.assertIn('filename="___(2330).pdf"', header)

    def test_content_disposition_all_non_ascii_falls_back_to_download_with_suffix(self):
        header = storage_module.content_disposition("研報.docx")
        self.assertTrue(header.startswith("attachment; "))
        self.assertIn('filename="download.docx"', header)

    def test_content_disposition_strips_directory_components(self):
        # 檔名來自 DB，防禦性地只取 basename
        header = storage_module.content_disposition("../x/evil.pdf")
        self.assertIn('filename="evil.pdf"', header)
        self.assertIn("filename*=UTF-8''evil.pdf", header)


class OriginalAvailableTests(unittest.TestCase):
    """r2 模式只認 key：本機檔存在也不算「有檔」，因為 /file 根本不會去讀它。"""

    def test_r2_ignores_existing_local_file(self):
        storage = SimpleNamespace(mode="r2")
        self.assertFalse(storage_module.original_available(storage, None, __file__))
        self.assertTrue(storage_module.original_available(storage, "originals/aa/x.pdf", None))

    def test_hybrid_and_local_accept_key_or_existing_file(self):
        for mode in ("hybrid", "local"):
            storage = SimpleNamespace(mode=mode)
            self.assertTrue(storage_module.original_available(storage, None, __file__), mode)
            self.assertTrue(storage_module.original_available(storage, "originals/aa/x.pdf", "/nonexistent"), mode)
            self.assertFalse(storage_module.original_available(storage, None, "/nonexistent"), mode)
