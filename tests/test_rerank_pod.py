"""遠端 rerank Pod 的開關（`scripts/rerank_pod.py`）：on／off 各路徑、冪等、EC2 的 `--yes`、`--no-restart`、
唯讀的 status、遮蔽。

不連網、不跑 ssh 與 sudo、不碰真的部署目錄：RunPod、TEI、EC2 都是記憶體裡的假物件，`.env` 與金鑰檔在暫存目錄。
"""
from __future__ import annotations

import io
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import recreate_rerank_pod as rr  # noqa: E402
import rerank_pod as rp  # noqa: E402

TEI_KEY = "fixed-test-secret-" + "tei"
RUNPOD_KEY = "fixed-test-secret-" + "runpod"
POD = "podaaaa111"
POD2 = "podbbbb222"
NEW = "podnew9999"
READYZ = "http://127.0.0.1:8097/readyz"
EC2_ENV = "/home/ubuntu/report-mark/.env"
SSH = "ssh -o BatchMode=yes report-research-staging"
NO_GPU = {"title": "Bad Request", "status": 400, "detail": "There are not enough free GPUs on the host machine."}


def url_of(pod_id: str) -> str:
    return f"https://{pod_id}-80.proxy.runpod.net"


class World:
    """假的 RunPod＋TEI＋EC2：同一個物件當 http、run、run_tty 注入，狀態跟著請求變。"""

    def __init__(self):
        self.pods: dict[str, dict] = {}
        self.ec2_url = ""
        self.ec2_reachable = True
        self.start_response: tuple[int, dict] | None = None  # None＝啟動成功
        self.unhealthy: set[str] = set()
        self.http_calls: list[tuple[str, str]] = []
        self.ssh: list[str] = []
        self.tty: list[list[str]] = []
        self.tty_code = 0
        self.readyz = 200

    def add_pod(self, pod_id: str, status: str = "RUNNING", name: str = rr.POD_NAME) -> None:
        self.pods[pod_id] = {"id": pod_id, "name": name, "status": status, "cloud": "SECURE", "costPerHr": 0.69,
                             "env": {"API_KEY": TEI_KEY}}

    # ── http ──
    def http(self, method, url, headers, body, timeout):
        self.http_calls.append((method, url))
        if url == READYZ:
            return self.readyz, b""
        if url.startswith(rr.API_BASE):
            self._check_auth(headers)
            return self._runpod(method, url[len(rr.API_BASE):], body)
        for pod_id, pod in self.pods.items():
            if url.startswith(url_of(pod_id)):
                if pod["status"] != "RUNNING" or pod_id in self.unhealthy:
                    raise rr.TransportError("connection refused")
                return self._tei(method, url[len(url_of(pod_id)):])
        raise rr.TransportError("no such host")

    def _check_auth(self, headers):
        if headers.get("Authorization") != f"Bearer {RUNPOD_KEY}":
            raise AssertionError("RunPod 請求沒有帶帳號金鑰")

    def _runpod(self, method, path, body):
        def js(status, obj):
            return status, json.dumps(obj).encode()
        if (method, path) == ("GET", "/pods"):
            return js(200, list(self.pods.values()))
        if (method, path) == ("POST", "/pods"):
            payload = json.loads(body)
            self.pods[NEW] = {"id": NEW, "name": payload["name"], "status": "RUNNING", "cloud": payload["cloud"],
                              "costPerHr": 0.69, "env": payload["env"]}
            return js(201, self.pods[NEW])
        pod_id = path.split("/")[2]
        if path.endswith("/action") and method == "POST":
            action = json.loads(body)["action"]
            if pod_id not in self.pods:
                return js(404, {"title": "Not Found"})
            if action == "start":
                if self.start_response is not None:
                    return js(*self.start_response)
                self.pods[pod_id]["status"] = "RUNNING"
            else:
                self.pods[pod_id]["status"] = "EXITED"
            return js(200, self.pods[pod_id])
        if method == "GET":
            return js(200, self.pods[pod_id]) if pod_id in self.pods else js(404, {"title": "Not Found"})
        if method == "DELETE":
            self.pods.pop(pod_id, None)
            return 204, b""
        raise AssertionError(f"沒有預期的 RunPod 請求：{method} {path}")

    def _tei(self, method, path):
        if path == "/health":
            return 200, b""
        if path == "/info":
            return 200, json.dumps({"model_id": rr.MODEL_ID, "max_client_batch_size": 64}).encode()
        if (method, path) == ("POST", "/rerank"):
            return 401, b""
        raise AssertionError(f"沒有預期的 TEI 請求：{method} {path}")

    # ── ssh ──
    def run(self, argv, stdin):
        assert argv[:4] == ["ssh", "-o", "BatchMode=yes", "report-research-staging"], argv
        remote = argv[4]
        self.ssh.append(remote)
        if not self.ec2_reachable:
            return 255, "ssh: connect to host timed out"
        words = shlex.split(remote)
        if words[0] == "grep":
            assert words[-1] == EC2_ENV
            return 0, f"RERANK_REMOTE_URL={self.ec2_url}\n"
        if words[:2] == ["python3", "-"]:
            assert stdin == Path(rr.__file__).read_text(encoding="utf-8")
            assert words[2:4] == ["--_replace-env", EC2_ENV] and words[4] == "--_url"
            self.ec2_url = words[5]
            return 0, "已換\n"
        if words[:3] == ["sudo", "systemctl", "restart"] or words[0] == "curl":
            return 0, ""
        raise AssertionError(f"沒有預期的 ssh 指令：{remote}")

    def run_tty(self, argv):
        self.tty.append(argv)
        return self.tty_code

    # ── 查詢 ──
    def writes(self) -> list[tuple[str, str]]:
        return [(m, u) for m, u in self.http_calls if m != "GET" and not u.endswith("/rerank")]

    def ssh_writes(self) -> list[str]:
        return [c for c in self.ssh if not c.startswith("grep ")]


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.tmp / "tei.key").write_text(TEI_KEY + "\n", encoding="utf-8")
        (self.tmp / "runpod.key").write_text(RUNPOD_KEY + "\n", encoding="utf-8")
        self.env = self.tmp / ".env"
        self.w = World()
        self.set_local("")
        self.sleeps: list[float] = []
        self.now = 0.0
        self.out, self.err = io.StringIO(), io.StringIO()

    def set_local(self, url: str) -> None:
        self.env.write_text(f"A=1\nRERANK_REMOTE_URL={url}\nRERANK_REMOTE_API_KEY={TEI_KEY}\n", encoding="utf-8")

    def local(self) -> str:
        return rp.parse_env_url(self.env.read_text(encoding="utf-8"), "env")

    def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def main(self, command: str, *argv: str) -> int:
        return rp.main(
            [command, "--tei-key-file", str(self.tmp / "tei.key"), "--runpod-key-file", str(self.tmp / "runpod.key"),
             "--test-env-file", str(self.env), *argv],
            http=self.w.http, run=self.w.run, run_tty=self.w.run_tty, sleep=self._sleep, clock=lambda: self.now,
            out=self.out, err=self.err)

    def output(self) -> str:
        return self.out.getvalue() + self.err.getvalue()

    def backups(self) -> list[Path]:
        return list(self.tmp.glob(".env.bak-rerank-*"))

    def assert_no_secrets(self):
        self.assertNotIn(TEI_KEY, self.output())
        self.assertNotIn(RUNPOD_KEY, self.output())
        self.assertNotIn(TEI_KEY, json.dumps(self.w.ssh))


class OnTests(_Case):
    def test_starts_stopped_pod_and_wires_both_environments(self):
        self.w.add_pod(POD, "EXITED")
        self.assertEqual(self.main("on", "--yes"), 0, self.output())
        self.assertEqual(self.w.pods[POD]["status"], "RUNNING")
        self.assertEqual(list(self.w.pods), [POD])  # 沒有新建
        self.assertEqual(self.local(), url_of(POD))
        self.assertEqual(self.w.ec2_url, url_of(POD))
        self.assertEqual(self.w.tty, [["sudo", "systemctl", "restart", "report-mark-web.service"]])
        self.assertIn("sudo systemctl restart report-mark-web.service", self.w.ssh)
        self.assertEqual(len(self.backups()), 1)
        # 結尾印出兩個環境現在指向哪裡與 /health
        tail = self.out.getvalue().split("現在的狀態：")[1]
        self.assertIn(f"測試環境  {url_of(POD)}", tail)
        self.assertIn(f"正式環境  {url_of(POD)}", tail)
        self.assertIn(f"{url_of(POD)}  HTTP 200", tail)
        self.assert_no_secrets()

    def test_start_failure_creates_new_pod_then_deletes_old(self):
        self.w.add_pod(POD, "EXITED")
        self.w.start_response = (400, NO_GPU)
        self.assertEqual(self.main("on", "--yes"), 0, self.output())
        self.assertEqual(list(self.w.pods), [NEW])
        self.assertEqual(self.w.pods[NEW]["cloud"], "SECURE")
        self.assertEqual(self.local(), url_of(NEW))
        self.assertEqual(self.w.ec2_url, url_of(NEW))
        self.assertIn("not enough free GPUs", self.out.getvalue())
        writes = self.w.writes()
        self.assertLess(writes.index(("POST", f"{rr.API_BASE}/pods")),
                        writes.index(("DELETE", f"{rr.API_BASE}/pods/{POD}")))
        self.assert_no_secrets()

    def test_new_pod_that_fails_verification_is_deleted_and_old_kept(self):
        self.w.add_pod(POD, "EXITED")
        self.w.start_response = (400, NO_GPU)
        self.w.unhealthy.add(NEW)
        self.assertEqual(self.main("on", "--yes", "--health-timeout", "30"), 1)
        self.assertEqual(list(self.w.pods), [POD])
        self.assertEqual((self.local(), self.w.ec2_url), ("", ""))
        self.assertEqual(self.w.ssh_writes(), [])
        self.assertEqual(self.w.tty, [])
        self.assertIn(f"本次新建的 Pod {NEW} 已刪除", self.err.getvalue())
        self.assertIn("目前的實際狀態", self.out.getvalue())

    def test_started_pod_that_fails_verification_is_stopped_again(self):
        self.w.add_pod(POD, "EXITED")
        self.w.unhealthy.add(POD)
        self.assertEqual(self.main("on", "--yes", "--health-timeout", "30"), 1)
        self.assertEqual(self.w.pods[POD]["status"], "EXITED")
        self.assertEqual((self.local(), self.w.ec2_url), ("", ""))
        self.assertIn("已停回去", self.err.getvalue())

    def test_no_pod_creates_one_secure_by_default(self):
        self.assertEqual(self.main("on", "--yes"), 0, self.output())
        self.assertEqual(self.w.pods[NEW]["cloud"], "SECURE")
        self.assertEqual((self.local(), self.w.ec2_url), (url_of(NEW), url_of(NEW)))
        self.assert_no_secrets()

    def test_community_by_flag(self):
        self.assertEqual(self.main("on", "--targets", "test", "--cloud", "COMMUNITY"), 0, self.output())
        self.assertEqual(self.w.pods[NEW]["cloud"], "COMMUNITY")

    def test_already_on_is_a_no_op(self):
        self.w.add_pod(POD)
        self.set_local(url_of(POD))
        self.w.ec2_url = url_of(POD)
        before = self.env.read_bytes()
        self.assertEqual(self.main("on", "--yes"), 0, self.output())
        self.assertEqual(self.w.writes(), [])
        self.assertEqual(self.w.ssh_writes(), [])
        self.assertEqual(self.w.tty, [])
        self.assertEqual(self.env.read_bytes(), before)
        self.assertEqual(self.backups(), [])
        self.assertIn("已經是開的", self.out.getvalue())

    def test_running_pod_only_missing_environment_is_wired(self):
        self.w.add_pod(POD)
        self.set_local(url_of(POD))
        self.assertEqual(self.main("on", "--yes"), 0, self.output())
        self.assertEqual(self.w.tty, [])  # 測試環境已經對了，不重啟
        self.assertEqual(self.w.ec2_url, url_of(POD))
        self.assertEqual(len(self.w.ssh_writes()), 3)  # 替換、重啟、readyz

    def test_multiple_pods_refused_without_pod_id(self):
        self.w.add_pod(POD, "EXITED")
        self.w.add_pod(POD2, "EXITED")
        self.assertEqual(self.main("on", "--yes"), 1)
        self.assertEqual(self.w.writes(), [])
        self.assertEqual(self.w.ssh_writes(), [])
        self.assertIn("有 2 台", self.err.getvalue())
        for pod_id in (POD, POD2):
            self.assertIn(pod_id, self.err.getvalue())
        self.assert_no_secrets()

    def test_pod_id_picks_one_of_many(self):
        self.w.add_pod(POD, "EXITED")
        self.w.add_pod(POD2, "EXITED")
        self.assertEqual(self.main("on", "--targets", "test", "--pod-id", POD2), 0, self.output())
        self.assertEqual(self.w.pods[POD]["status"], "EXITED")
        self.assertEqual(self.w.pods[POD2]["status"], "RUNNING")
        self.assertEqual(self.local(), url_of(POD2))

    def test_pod_id_with_other_name_refused(self):
        self.w.add_pod(POD, "EXITED", name="my-training-pod")
        self.assertEqual(self.main("on", "--targets", "test", "--pod-id", POD), 1)
        self.assertEqual(self.w.pods[POD]["status"], "EXITED")
        self.assertIn("my-training-pod", self.err.getvalue())

    def test_pods_with_other_names_are_ignored(self):
        self.w.add_pod(POD2, "RUNNING", name="my-training-pod")
        self.assertEqual(self.main("on", "--targets", "test"), 0, self.output())
        self.assertEqual(self.local(), url_of(NEW))
        self.assertEqual(self.w.pods[POD2]["status"], "RUNNING")

    def test_no_restart_only_edits_env_and_prints_commands(self):
        self.w.add_pod(POD)
        self.assertEqual(self.main("on", "--yes", "--no-restart"), 0, self.output())
        self.assertEqual((self.local(), self.w.ec2_url), (url_of(POD), url_of(POD)))
        self.assertEqual(self.w.tty, [])
        self.assertEqual(len(self.w.ssh_writes()), 1)  # 只有替換
        out = self.out.getvalue()
        self.assertIn("    sudo systemctl restart report-mark-web.service", out)
        self.assertIn(f"{SSH} 'sudo systemctl restart report-mark-web.service'", out)

    def test_targets_test_needs_no_yes_and_leaves_ec2_alone(self):
        self.w.add_pod(POD)
        self.assertEqual(self.main("on", "--targets", "test"), 0, self.output())
        self.assertEqual(self.local(), url_of(POD))
        self.assertEqual(self.w.ec2_url, "")
        self.assertEqual(self.w.ssh_writes(), [])

    def test_sudo_failure_stops_before_ec2_and_reports_state(self):
        self.w.add_pod(POD)
        self.w.tty_code = 1
        self.assertEqual(self.main("on", "--yes"), 1)
        self.assertEqual(self.w.ssh_writes(), [])  # 停下來，沒有接著動 EC2
        self.assertIn(".env 已經改了", self.err.getvalue())
        tail = self.out.getvalue().split("目前的實際狀態：")[1]
        self.assertIn(f"測試環境  {url_of(POD)}", tail)
        self.assertIn("正式環境  （空，本機 CPU）", tail)

    def test_local_readyz_timeout(self):
        self.w.add_pod(POD)
        self.w.readyz = 503
        self.assertEqual(self.main("on", "--targets", "test", "--readyz-timeout", "20"), 1)
        self.assertIn("仍未就緒", self.err.getvalue())
        self.assertLessEqual(sum(self.sleeps), 20)

    def test_missing_tei_key_touches_nothing(self):
        (self.tmp / "tei.key").unlink()
        self.w.add_pod(POD, "EXITED")
        self.assertEqual(self.main("on", "--yes"), 1)
        self.assertEqual(self.w.writes(), [])
        self.assertEqual(self.w.pods[POD]["status"], "EXITED")


class OffTests(_Case):
    def setUp(self):
        super().setUp()
        self.w.add_pod(POD)
        self.set_local(url_of(POD))
        self.w.ec2_url = url_of(POD)

    def test_clears_both_environments_then_stops_pod(self):
        self.assertEqual(self.main("off", "--yes"), 0, self.output())
        self.assertEqual((self.local(), self.w.ec2_url), ("", ""))
        self.assertEqual(self.w.pods[POD]["status"], "EXITED")
        self.assertIn(f"RERANK_REMOTE_API_KEY={TEI_KEY}\n", self.env.read_text(encoding="utf-8"))
        self.assertEqual(self.w.tty, [["sudo", "systemctl", "restart", "report-mark-web.service"]])
        self.assertEqual(self.w.ssh_writes()[0], f"python3 - --_replace-env {EC2_ENV} --_url ''")
        self.assertEqual(self.w.writes(), [("POST", f"{rr.API_BASE}/pods/{POD}/action")])
        tail = self.out.getvalue().split("現在的狀態：")[1]
        self.assertIn("測試環境  （空，本機 CPU）", tail)
        self.assertIn("正式環境  （空，本機 CPU）", tail)
        self.assert_no_secrets()

    def test_off_does_not_need_the_tei_key(self):
        (self.tmp / "tei.key").unlink()
        self.assertEqual(self.main("off", "--yes"), 0, self.output())
        self.assertEqual(self.w.pods[POD]["status"], "EXITED")

    def test_already_off_is_a_no_op(self):
        self.assertEqual(self.main("off", "--yes"), 0, self.output())
        self.w.http_calls.clear(), self.w.ssh.clear(), self.w.tty.clear()
        before, backups = self.env.read_bytes(), self.backups()
        self.assertEqual(self.main("off", "--yes"), 0, self.output())
        self.assertEqual(self.w.writes(), [])
        self.assertEqual(self.w.ssh_writes(), [])
        self.assertEqual(self.w.tty, [])
        self.assertEqual(self.env.read_bytes(), before)
        self.assertEqual(self.backups(), backups)
        self.assertIn("已經是關的", self.out.getvalue())

    def test_no_pod_still_clears_environments(self):
        self.w.pods.clear()
        self.assertEqual(self.main("off", "--yes"), 0, self.output())
        self.assertEqual((self.local(), self.w.ec2_url), ("", ""))
        self.assertEqual(self.w.writes(), [])

    def test_multiple_pods_refused_before_touching_environments(self):
        self.w.add_pod(POD2)
        self.assertEqual(self.main("off", "--yes"), 1)
        self.assertEqual((self.local(), self.w.ec2_url), (url_of(POD), url_of(POD)))
        self.assertEqual(self.w.writes(), [])
        self.assertEqual(self.w.tty, [])
        self.assertIn("有 2 台", self.err.getvalue())

    def test_pod_id_stops_only_that_one(self):
        self.w.add_pod(POD2)
        self.assertEqual(self.main("off", "--yes", "--pod-id", POD), 0, self.output())
        self.assertEqual(self.w.pods[POD]["status"], "EXITED")
        self.assertEqual(self.w.pods[POD2]["status"], "RUNNING")

    def test_partial_target_keeps_pod_while_other_environment_uses_it(self):
        self.assertEqual(self.main("off", "--targets", "test"), 0, self.output())
        self.assertEqual(self.local(), "")
        self.assertEqual(self.w.ec2_url, url_of(POD))
        self.assertEqual(self.w.pods[POD]["status"], "RUNNING")
        self.assertEqual(self.w.ssh_writes(), [])
        self.assertIn("正式環境還指向它", self.out.getvalue())

    def test_no_restart(self):
        self.assertEqual(self.main("off", "--yes", "--no-restart"), 0, self.output())
        self.assertEqual((self.local(), self.w.ec2_url), ("", ""))
        self.assertEqual(self.w.tty, [])
        self.assertEqual(len(self.w.ssh_writes()), 1)
        self.assertIn("    sudo systemctl restart report-mark-web.service", self.out.getvalue())

    def test_ec2_unreachable_stops_and_leaves_pod_running(self):
        self.w.ec2_reachable = False
        self.assertEqual(self.main("off", "--yes"), 1)
        self.assertEqual(self.w.pods[POD]["status"], "RUNNING")
        self.assertEqual(self.w.ec2_url, url_of(POD))
        self.assertIn("目前的實際狀態", self.out.getvalue())
        self.assertIn("正式環境  查不到", self.out.getvalue())


class Ec2GateTests(_Case):
    def test_without_yes_only_prints_the_plan(self):
        (self.tmp / "runpod.key").unlink()  # 計畫模式連金鑰都不讀
        self.w.add_pod(POD)
        self.set_local(url_of(POD))
        before = self.env.read_bytes()
        for command, argv in (("off", ()), ("off", ("--targets", "ec2")), ("on", ()), ("on", ("--targets", "ec2"))):
            with self.subTest(command=command, argv=argv):
                self.assertEqual(self.main(command, *argv), 0, self.output())
        self.assertEqual(self.w.http_calls, [])
        self.assertEqual(self.w.ssh, [])
        self.assertEqual(self.w.tty, [])
        self.assertEqual(self.env.read_bytes(), before)
        out = self.out.getvalue()
        self.assertIn("沒有 --yes", out)
        self.assertIn(f"{SSH} " + shlex.quote(f"python3 - --_replace-env {EC2_ENV} --_url ''"), out)
        self.assertIn("sudo systemctl restart report-mark-web.service", out)

    def test_bad_arguments_are_usage_errors(self):
        for argv in (("on", "--targets", "prod"), ("off", "--pod-id", "../pods"), ("restart",), ()):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as ctx, _silenced_stderr():
                rp.main(list(argv), http=self.w.http, run=self.w.run, run_tty=self.w.run_tty)
            self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(self.w.http_calls, [])


class PodCostTests(unittest.TestCase):
    def test_rest_v2_cost_field(self):
        self.assertEqual(rp.pod_cost({"id": "p", "cost": 0.89}), "$0.89/hr")

    def test_cost_wins_over_the_legacy_keys(self):
        self.assertEqual(rp.pod_cost({"cost": 0.89, "adjustedCostPerHr": 0.5, "costPerHr": 0.69}), "$0.89/hr")

    def test_legacy_keys_are_fallbacks_in_order(self):
        self.assertEqual(rp.pod_cost({"adjustedCostPerHr": 0.5, "costPerHr": 0.69}), "$0.5/hr")
        self.assertEqual(rp.pod_cost({"costPerHr": 0.69}), "$0.69/hr")
        self.assertEqual(rp.pod_cost({"cost": None, "costPerHr": 0.69}), "$0.69/hr")

    def test_missing_or_non_numeric_is_unknown(self):
        for body in ({}, {"cost": "0.89"}, {"cost": True}, {"cost": None}):
            self.assertEqual(rp.pod_cost(body), "成本 ?", body)


class StatusTests(_Case):
    def test_read_only_and_shows_pod_environments_health(self):
        self.w.add_pod(POD)
        self.w.add_pod(POD2, "EXITED")
        self.set_local(url_of(POD))
        before = self.env.read_bytes()
        self.assertEqual(self.main("status"), 0, self.output())
        self.assertTrue(all(m == "GET" for m, _u in self.w.http_calls), self.w.http_calls)
        self.assertEqual(self.w.ssh_writes(), [])
        self.assertEqual(len(self.w.ssh), 1)
        self.assertEqual(self.w.tty, [])
        self.assertEqual(self.env.read_bytes(), before)
        self.assertEqual(self.backups(), [])
        out = self.out.getvalue()
        self.assertIn(f"{POD}  SECURE  RUNNING  $0.69/hr  {url_of(POD)}", out)
        self.assertIn(f"{POD2}  SECURE  EXITED  $0.69/hr", out)
        self.assertIn(f"測試環境  {url_of(POD)}", out)
        self.assertIn("正式環境  （空，本機 CPU）", out)
        self.assertIn(f"{url_of(POD)}  HTTP 200", out)
        self.assert_no_secrets()

    def test_status_shows_the_cost_field_runpod_actually_returns(self):
        self.w.add_pod(POD)
        del self.w.pods[POD]["costPerHr"]
        self.w.pods[POD]["cost"] = 0.89
        self.assertEqual(self.main("status"), 0, self.output())
        self.assertIn(f"{POD}  SECURE  RUNNING  $0.89/hr  {url_of(POD)}", self.out.getvalue())

    def test_stale_environment_url_is_probed_and_reported(self):
        self.w.ec2_url = "https://gonepod000-80.proxy.runpod.net"
        self.assertEqual(self.main("status"), 0, self.output())
        self.assertIn("（沒有）", self.out.getvalue())
        self.assertIn("https://gonepod000-80.proxy.runpod.net  沒有回應", self.out.getvalue())

    def test_partial_failure_still_prints_the_rest(self):
        (self.tmp / "runpod.key").unlink()
        self.w.ec2_reachable = False
        self.assertEqual(self.main("status"), 1)
        out = self.out.getvalue()
        self.assertIn("沒有 RunPod 帳號金鑰", out)
        self.assertIn("正式環境  查不到", out)
        self.assertIn("測試環境  （空，本機 CPU）", out)

    def test_status_takes_no_change_flags(self):
        with self.assertRaises(SystemExit) as ctx, _silenced_stderr():
            self.main("status", "--yes")
        self.assertEqual(ctx.exception.code, 2)


class RedactionTests(_Case):
    def test_list_drops_env_and_secrets_in_errors_are_masked(self):
        self.w.add_pod(POD)
        api = rr.RunPod(RUNPOD_KEY, self.w.http)
        self.assertNotIn(TEI_KEY, json.dumps(api.list_named()))
        self.w.start_response = (400, {"title": "Bad Request", "detail": f"env API_KEY={TEI_KEY} rejected"})
        self.w.pods[POD]["status"] = "EXITED"
        self.assertEqual(self.main("on", "--targets", "test"), 0, self.output())
        self.assertIn("rejected", self.out.getvalue())
        self.assert_no_secrets()

    def test_env_read_never_returns_the_key_line(self):
        self.assertIn("RERANK_REMOTE_URL", rp.Ec2Env(_ctx_for(self)).read_argv()[-1])
        self.assertNotIn("API_KEY", rp.Ec2Env(_ctx_for(self)).read_argv()[-1])


def _ctx_for(case: _Case) -> rp.Ctx:
    args = rp.build_parser().parse_args(["status"])
    return rp.Ctx(args, case.w.http, case.w.run, case.w.run_tty, case._sleep, lambda: case.now, rr.Console())


class _silenced_stderr:
    def __enter__(self):
        self._saved, sys.stderr = sys.stderr, io.StringIO()

    def __exit__(self, *exc):
        sys.stderr = self._saved
        return False


class StdlibOnlyTests(unittest.TestCase):
    def test_only_stdlib_and_the_shared_script(self):
        import ast
        tree = ast.parse(Path(rp.__file__).read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                roots.add((node.module or "").split(".")[0])
        self.assertLessEqual(roots - {"__future__", "recreate_rerank_pod"}, set(sys.stdlib_module_names))


if __name__ == "__main__":
    unittest.main()
