"""一鍵重建 rerank Pod（`scripts/recreate_rerank_pod.py`）：建立重試、遮蔽、TEI 驗證、`.env` 替換、EC2 與刪除的保護。

不連網、不跑 ssh、不碰真的部署目錄：HTTP 與子程序都是注入的假物件，`.env` 與金鑰檔在暫存目錄。
"""
from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import recreate_rerank_pod as rr  # noqa: E402

TEI_KEY = "fixed-test-secret-" + "tei"
RUNPOD_KEY = "fixed-test-secret-" + "runpod"
POD_ID = "newpod1234"
OLD_ID = "oldpod5678"
URL = f"https://{POD_ID}-80.proxy.runpod.net"
NO_CAPACITY = {"title": "Bad Request", "status": 400,
               "detail": "There are no longer any instances available with the requested specifications."}


def _pod(pod_id: str = POD_ID, name: str = rr.POD_NAME) -> dict:
    return {"id": pod_id, "name": name, "status": "PROVISIONING", "dataCenterId": "EU-XX-1",
            "env": {"API_KEY": TEI_KEY}, "template": {"env": {"API_KEY": TEI_KEY}}}


class FakeHttp:
    """依 (method, url) 回預先排好的回應；同一路由的回應用完後重複最後一個。"""

    def __init__(self):
        self.calls: list[tuple[str, str, dict, bytes | None]] = []
        self.routes: dict[tuple[str, str], list] = {}

    def on(self, method: str, url: str, *responses) -> FakeHttp:
        self.routes[(method, url)] = list(responses)
        return self

    def healthy_tei(self, url: str = URL, info: dict | None = None) -> FakeHttp:
        self.on("GET", f"{url}/health", (200, b""))
        self.on("GET", f"{url}/info", (200, info or {"model_id": rr.MODEL_ID, "max_client_batch_size": 64}))
        self.on("POST", f"{url}/rerank", (401, b""))
        return self

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers), body))
        queue = self.routes.get((method, url))
        if not queue:
            raise AssertionError(f"沒有預期的請求：{method} {url}")
        resp = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(resp, Exception):
            raise resp
        status, payload = resp
        return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def count(self, method: str, url: str) -> int:
        return sum(1 for m, u, _h, _b in self.calls if (m, u) == (method, url))


class FakeClock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeRun:
    def __init__(self, *results: tuple[int, str]):
        self.calls: list[tuple[list[str], str | None]] = []
        self.results = list(results)

    def __call__(self, argv, stdin):
        self.calls.append((argv, stdin))
        return self.results.pop(0) if self.results else (0, "")


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.tmp / "tei.key").write_text(TEI_KEY + "\n", encoding="utf-8")
        (self.tmp / "runpod.key").write_text(RUNPOD_KEY + "\n", encoding="utf-8")
        self.env = self.tmp / ".env"
        self.env.write_text(
            "REPORT_MARK_DB_URL=postgresql://x\n"
            "# RERANK_REMOTE_URL=https://commented.example\n"
            "RERANK_REMOTE_URL=https://old-80.proxy.runpod.net\n"
            f"RERANK_REMOTE_API_KEY={TEI_KEY}\n"
            "ASK_RERANK_CANDIDATES=50\n", encoding="utf-8")
        os.chmod(self.env, 0o600)
        self.http, self.time, self.runner = FakeHttp(), FakeClock(), FakeRun()
        self.out, self.err = io.StringIO(), io.StringIO()

    def main(self, *argv: str) -> int:
        return rr.main(
            ["--tei-key-file", str(self.tmp / "tei.key"), "--runpod-key-file", str(self.tmp / "runpod.key"),
             "--test-env-file", str(self.env), *argv],
            http=self.http, run=self.runner, sleep=self.time.sleep, clock=self.time.clock, out=self.out, err=self.err)

    def output(self) -> str:
        return self.out.getvalue() + self.err.getvalue()

    def assert_no_secrets(self):
        self.assertNotIn(TEI_KEY, self.output())
        self.assertNotIn(RUNPOD_KEY, self.output())


class CreateTests(_Case):
    def test_request_body_and_auth(self):
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod())).healthy_tei()
        self.assertEqual(self.main(), 0, self.output())
        method, url, headers, body = self.http.calls[0]
        self.assertEqual((method, url), ("POST", "https://api.runpod.io/v2/pods"))
        self.assertEqual(headers["Authorization"], f"Bearer {RUNPOD_KEY}")
        self.assertEqual(json.loads(body), {
            "name": "coeus-rerank-tei",
            "image": "ghcr.io/huggingface/text-embeddings-inference:89-1.10.0",
            "cmd": ["--model-id", "BAAI/bge-reranker-v2-m3", "--dtype", "float32", "--max-client-batch-size", "64"],
            "env": {"API_KEY": TEI_KEY},
            "cloud": "SECURE",
            "gpu": {"id": "NVIDIA GeForce RTX 4090", "count": 1},
            "disk": 30,
            "ports": ["80/http"],
        })
        self.assertIn(f"RERANK_REMOTE_URL={URL}", self.out.getvalue())
        self.assert_no_secrets()
        # 沒有 --apply：.env 不動、不跑任何子程序
        self.assertIn("https://old-80.proxy.runpod.net", self.env.read_text(encoding="utf-8"))
        self.assertEqual(self.runner.calls, [])

    def test_retries_when_no_capacity_then_succeeds(self):
        self.http.on("POST", f"{rr.API_BASE}/pods", (400, NO_CAPACITY), (400, NO_CAPACITY), (201, _pod())).healthy_tei()
        self.assertEqual(self.main("--create-retry-wait", "3"), 0, self.output())
        self.assertEqual(self.http.count("POST", f"{rr.API_BASE}/pods"), 3)
        self.assertEqual(self.time.sleeps[:2], [3.0, 3.0])

    def test_gives_up_without_switching_cloud(self):
        self.http.on("POST", f"{rr.API_BASE}/pods", (400, NO_CAPACITY))
        self.assertEqual(self.main("--create-attempts", "3"), 1)
        self.assertEqual(self.http.count("POST", f"{rr.API_BASE}/pods"), 3)
        for _m, _u, _h, body in self.http.calls:
            self.assertEqual(json.loads(body)["cloud"], "SECURE")
        self.assertIn("--cloud COMMUNITY", self.err.getvalue())
        self.assertIn("沒有建立任何 Pod", self.err.getvalue())

    def test_other_errors_do_not_retry_and_never_echo_secrets(self):
        self.http.on("POST", f"{rr.API_BASE}/pods",
                     (400, {"title": "Bad Request", "detail": f"env API_KEY={TEI_KEY} rejected"}))
        self.assertEqual(self.main(), 1)
        self.assertEqual(self.http.count("POST", f"{rr.API_BASE}/pods"), 1)
        self.assertEqual(self.time.sleeps, [])
        self.assertIn("rejected", self.err.getvalue())
        self.assert_no_secrets()

    def test_community_cloud_only_by_flag(self):
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod())).healthy_tei()
        self.assertEqual(self.main("--cloud", "COMMUNITY"), 0, self.output())
        self.assertEqual(json.loads(self.http.calls[0][3])["cloud"], "COMMUNITY")

    def test_missing_key_file(self):
        (self.tmp / "runpod.key").unlink()
        self.assertEqual(self.main(), 1)
        self.assertEqual(self.http.calls, [])
        self.assertIn("RunPod 帳號金鑰檔", self.err.getvalue())


class RedactionTests(unittest.TestCase):
    def test_env_removed_at_every_depth(self):
        red = rr.redact_pod({"pods": [_pod()]})
        self.assertNotIn(TEI_KEY, json.dumps(red))
        self.assertEqual(red["pods"][0]["id"], POD_ID)
        self.assertNotIn("env", red["pods"][0])
        self.assertNotIn("env", red["pods"][0]["template"])

    def test_api_get_and_create_return_redacted(self):
        http = FakeHttp().on("GET", f"{rr.API_BASE}/pods/{POD_ID}", (200, _pod()))
        http.on("POST", f"{rr.API_BASE}/pods", (201, _pod()))
        api = rr.RunPod(RUNPOD_KEY, http)
        self.assertNotIn(TEI_KEY, json.dumps(api.get(POD_ID)))
        pod = rr.create_pod(api, TEI_KEY, "SECURE", attempts=1, wait=0, sleep=lambda _s: None,
                            console=rr.Console(out=io.StringIO()))
        self.assertNotIn(TEI_KEY, json.dumps(pod))


class VerifyTests(_Case):
    def setUp(self):
        super().setUp()
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod()))

    def test_health_timeout(self):
        self.http.on("GET", f"{URL}/health", rr.TransportError("timed out"), (502, b""))
        self.assertEqual(self.main("--health-timeout", "60", "--apply", "test"), 1)
        self.assertIn("等了 60 秒", self.err.getvalue())
        self.assertIn(f"--pod-id {POD_ID}", self.err.getvalue())  # 留下的 Pod 要講清楚
        self.assertLessEqual(sum(self.time.sleeps), 60)
        self.assertGreaterEqual(self.http.count("GET", f"{URL}/health"), 5)
        self.assertIn("https://old-80.proxy.runpod.net", self.env.read_text(encoding="utf-8"))

    def test_health_waits_until_ready(self):
        self.http.healthy_tei()
        self.http.on("GET", f"{URL}/health", (502, b""), rr.TransportError("refused"), (200, b""))
        self.assertEqual(self.main(), 0, self.output())
        self.assertEqual(self.time.sleeps, [10.0, 10.0])

    def test_info_model_mismatch(self):
        self.http.healthy_tei(info={"model_id": "BAAI/bge-reranker-base", "max_client_batch_size": 64})
        self.assertEqual(self.main("--apply", "test"), 1)
        self.assertIn("model_id", self.err.getvalue())
        self.assertIn("https://old-80.proxy.runpod.net", self.env.read_text(encoding="utf-8"))

    def test_info_batch_size_mismatch(self):
        self.http.healthy_tei(info={"model_id": rr.MODEL_ID, "max_client_batch_size": 32})
        self.assertEqual(self.main(), 1)
        self.assertIn("max_client_batch_size", self.err.getvalue())

    def test_info_sends_bearer_and_rerank_probe_does_not(self):
        self.http.healthy_tei()
        self.assertEqual(self.main(), 0, self.output())
        by_url = {(m, u): h for m, u, h, _b in self.http.calls}
        self.assertEqual(by_url[("GET", f"{URL}/info")]["Authorization"], f"Bearer {TEI_KEY}")
        self.assertNotIn("Authorization", by_url[("POST", f"{URL}/rerank")])
        self.assertNotIn("Authorization", by_url[("GET", f"{URL}/health")])

    def test_unprotected_rerank_is_rejected(self):
        self.http.healthy_tei().on("POST", f"{URL}/rerank", (200, [{"index": 0, "score": 0.1}]))
        self.assertEqual(self.main("--apply", "test"), 1)
        self.assertIn("401", self.err.getvalue())
        self.assertIn("https://old-80.proxy.runpod.net", self.env.read_text(encoding="utf-8"))


class ReplaceEnvTests(_Case):
    def test_only_that_line_changes_and_backup_is_kept(self):
        before = self.env.read_bytes()
        old, backup = rr.replace_env_url(self.env, URL, stamp="20260101-000000")
        self.assertEqual(old, "https://old-80.proxy.runpod.net")
        self.assertEqual(backup, self.env.with_name(".env.bak-rerank-20260101-000000"))
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(self.env.read_bytes(),
                         before.replace(b"\nRERANK_REMOTE_URL=https://old-80.proxy.runpod.net\n",
                                        f"\nRERANK_REMOTE_URL={URL}\n".encode()))
        self.assertIn(f"RERANK_REMOTE_API_KEY={TEI_KEY}\n", self.env.read_text(encoding="utf-8"))
        self.assertIn("# RERANK_REMOTE_URL=https://commented.example\n", self.env.read_text(encoding="utf-8"))
        for path in (self.env, backup):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir() if p.name.startswith(".")),
                         [".env", ".env.bak-rerank-20260101-000000"])  # 沒有殘留的暫存檔

    def test_same_url_is_a_no_op(self):
        rr.replace_env_url(self.env, URL, stamp="a")
        mtime = self.env.stat().st_mtime_ns
        self.assertEqual(rr.replace_env_url(self.env, URL, stamp="b"), (URL, None))
        self.assertEqual(self.env.stat().st_mtime_ns, mtime)
        self.assertFalse(self.env.with_name(".env.bak-rerank-b").exists())

    def test_missing_or_duplicated_line_refuses(self):
        for text in ("A=1\n", "RERANK_REMOTE_URL=a\nRERANK_REMOTE_URL=b\n"):
            with self.subTest(text=text):
                self.env.write_text(text, encoding="utf-8")
                with self.assertRaises(rr.RecreateError):
                    rr.replace_env_url(self.env, URL)
                self.assertEqual(self.env.read_text(encoding="utf-8"), text)
                self.assertEqual([p.name for p in self.tmp.glob(".env.bak-*")], [])

    def test_crlf_and_no_trailing_newline_preserved(self):
        self.env.write_bytes(b"A=1\r\nRERANK_REMOTE_URL=x\r\nB=2")
        rr.replace_env_url(self.env, URL)
        self.assertEqual(self.env.read_bytes(), f"A=1\r\nRERANK_REMOTE_URL={URL}\r\nB=2".encode())

    def test_apply_test_rewrites_env_and_prints_restart(self):
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod())).healthy_tei()
        self.assertEqual(self.main("--apply", "test"), 0, self.output())
        self.assertIn(f"RERANK_REMOTE_URL={URL}\n", self.env.read_text(encoding="utf-8"))
        self.assertEqual(len(list(self.tmp.glob(".env.bak-rerank-*"))), 1)
        self.assertIn("sudo systemctl restart report-mark-web.service", self.out.getvalue())
        self.assertEqual(self.runner.calls, [])  # 腳本本身不 sudo、不重啟
        self.assert_no_secrets()

    def test_remote_replace_mode(self):
        self.assertEqual(rr.main(["--_replace-env", str(self.env), "--_url", URL]), 0)
        self.assertIn(f"RERANK_REMOTE_URL={URL}\n", self.env.read_text(encoding="utf-8"))

    def test_remote_replace_mode_clears_with_empty_url(self):
        self.assertEqual(rr.main(["--_replace-env", str(self.env), "--_url", ""]), 0)
        text = self.env.read_text(encoding="utf-8")
        self.assertIn("\nRERANK_REMOTE_URL=\n", text)
        self.assertIn(f"RERANK_REMOTE_API_KEY={TEI_KEY}\n", text)


class Ec2Tests(_Case):
    def test_without_yes_does_nothing(self):
        (self.tmp / "tei.key").unlink()  # 計畫模式連金鑰都不讀
        self.assertEqual(self.main("--apply", "ec2", "--delete-old", OLD_ID), 0, self.output())
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.runner.calls, [])
        out = self.out.getvalue()
        self.assertIn("沒有 --yes", out)
        self.assertIn("ssh -o BatchMode=yes report-research-staging", out)
        self.assertIn("/home/ubuntu/report-mark/.env", out)
        self.assertIn("sudo systemctl restart report-mark-web.service", out)
        self.assertIn(OLD_ID, out)

    def test_with_yes_replaces_restarts_and_waits_ready(self):
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod())).healthy_tei()
        self.runner = FakeRun((0, "已換\n"), (0, ""), (7, "connection refused"), (22, "503"), (0, ""))
        self.assertEqual(self.main("--apply", "ec2", "--yes", "--ec2-host", "prod-alias", "--ec2-dir", "/srv/app"),
                         0, self.output())
        argvs = [argv for argv, _stdin in self.runner.calls]
        self.assertTrue(all(argv[:4] == ["ssh", "-o", "BatchMode=yes", "prod-alias"] for argv in argvs))
        self.assertEqual(argvs[0][4], f"python3 - --_replace-env /srv/app/.env --_url {URL}")
        self.assertEqual(self.runner.calls[0][1], Path(rr.__file__).read_text(encoding="utf-8"))  # 本檔經 stdin 送過去
        self.assertEqual(argvs[1][4], "sudo systemctl restart report-mark-web.service")
        self.assertEqual(len(argvs), 5)
        self.assertTrue(all("readyz" in argv[4] for argv in argvs[2:]))
        # TEI 金鑰不出現在任何 ssh 的 argv
        self.assertNotIn(TEI_KEY, json.dumps(argvs))
        # 本機的 .env 不受影響
        self.assertIn("https://old-80.proxy.runpod.net", self.env.read_text(encoding="utf-8"))

    def test_replace_failure_does_not_restart(self):
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod())).healthy_tei()
        self.runner = FakeRun((1, "RERANK_REMOTE_URL= 開頭的行有 0 行"))
        self.assertEqual(self.main("--apply", "ec2", "--yes"), 1)
        self.assertEqual(len(self.runner.calls), 1)
        self.assertIn("web 沒有重啟", self.err.getvalue())

    def test_readyz_timeout(self):
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod())).healthy_tei()
        self.runner = FakeRun((0, "ok"), (0, ""), *[(22, "503")] * 50)
        self.assertEqual(self.main("--apply", "ec2", "--yes", "--readyz-timeout", "30"), 1)
        self.assertIn("仍未就緒", self.err.getvalue())

    def test_yes_requires_apply_ec2(self):
        with self.assertRaises(SystemExit) as ctx, _silenced_stderr():
            self.main("--apply", "test", "--yes")
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(self.http.calls, [])


class ExistingPodTests(_Case):
    def test_delete_old_refuses_other_names_before_creating(self):
        self.http.on("GET", f"{rr.API_BASE}/pods/{OLD_ID}", (200, _pod(OLD_ID, name="my-training-pod")))
        self.assertEqual(self.main("--delete-old", OLD_ID, "--apply", "test"), 1)
        self.assertEqual([(m, u) for m, u, _h, _b in self.http.calls], [("GET", f"{rr.API_BASE}/pods/{OLD_ID}")])
        self.assertIn("拒絕刪除", self.err.getvalue())
        self.assertIn("my-training-pod", self.err.getvalue())
        self.assert_no_secrets()

    def test_delete_old_after_new_pod_is_wired(self):
        self.http.on("GET", f"{rr.API_BASE}/pods/{OLD_ID}", (200, _pod(OLD_ID)))
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod())).healthy_tei()
        self.http.on("DELETE", f"{rr.API_BASE}/pods/{OLD_ID}", (204, b""))
        self.assertEqual(self.main("--delete-old", OLD_ID, "--apply", "test"), 0, self.output())
        order = [(m, u.rsplit("/", 1)[-1]) for m, u, _h, _b in self.http.calls]
        self.assertEqual(order[0], ("GET", OLD_ID))
        self.assertEqual(order[-1], ("DELETE", OLD_ID))
        self.assertIn(f"RERANK_REMOTE_URL={URL}\n", self.env.read_text(encoding="utf-8"))

    def test_old_pod_kept_when_new_one_fails(self):
        self.http.on("GET", f"{rr.API_BASE}/pods/{OLD_ID}", (200, _pod(OLD_ID)))
        self.http.on("POST", f"{rr.API_BASE}/pods", (400, NO_CAPACITY))
        self.assertEqual(self.main("--delete-old", OLD_ID, "--create-attempts", "1"), 1)
        self.assertEqual(self.http.count("DELETE", f"{rr.API_BASE}/pods/{OLD_ID}"), 0)

    def test_old_pod_already_gone(self):
        self.http.on("GET", f"{rr.API_BASE}/pods/{OLD_ID}", (404, {"title": "Not Found", "detail": "pod not found"}))
        self.http.on("POST", f"{rr.API_BASE}/pods", (201, _pod())).healthy_tei()
        self.assertEqual(self.main("--delete-old", OLD_ID), 0, self.output())
        self.assertEqual(self.http.count("DELETE", f"{rr.API_BASE}/pods/{OLD_ID}"), 0)

    def test_pod_id_reuses_without_creating(self):
        self.http.on("GET", f"{rr.API_BASE}/pods/{POD_ID}", (200, _pod())).healthy_tei()
        self.assertEqual(self.main("--pod-id", POD_ID, "--apply", "test"), 0, self.output())
        self.assertEqual(self.http.count("POST", f"{rr.API_BASE}/pods"), 0)
        self.assertIn(f"RERANK_REMOTE_URL={URL}\n", self.env.read_text(encoding="utf-8"))

    def test_pod_id_with_other_name_refused(self):
        self.http.on("GET", f"{rr.API_BASE}/pods/{POD_ID}", (200, _pod(name="someone-else")))
        self.assertEqual(self.main("--pod-id", POD_ID, "--apply", "test"), 1)
        self.assertIn("拒絕沿用", self.err.getvalue())

    def test_bad_pod_id_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as ctx, _silenced_stderr():
            self.main("--delete-old", "../pods")
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(self.http.calls, [])


class _silenced_stderr:
    def __enter__(self):
        self._saved, sys.stderr = sys.stderr, io.StringIO()

    def __exit__(self, *exc):
        sys.stderr = self._saved
        return False


class StdlibOnlyTests(unittest.TestCase):
    def test_no_app_or_third_party_imports(self):
        import ast
        tree = ast.parse(Path(rr.__file__).read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                roots.add((node.module or "").split(".")[0])
        self.assertLessEqual(roots - {"__future__"}, set(sys.stdlib_module_names))


if __name__ == "__main__":
    unittest.main()
