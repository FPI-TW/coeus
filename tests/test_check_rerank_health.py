"""遠端 rerank 探針（`scripts/check_rerank_health.sh`）的退出碼契約，以及探針、事件兩組 systemd unit 的守門。

退出碼是 P5（`scripts/incident_handler.sh`，不改它）分級的依據：1／2 → CRITICAL、3 → 不適用（P5 當健康）、
4 → WARNING。不連真的 Pod：TEI 的 `/health`、`/info`、`/rerank` 用本機假伺服器代替。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE = REPO_ROOT / "scripts" / "check_rerank_health.sh"
HANDLER = REPO_ROOT / "scripts" / "incident_handler.sh"
SYSTEMD_DIR = REPO_ROOT / "deploy" / "systemd"
SERVICE = SYSTEMD_DIR / "report-mark-rerank-health.service"
TIMER = SYSTEMD_DIR / "report-mark-rerank-health.timer"
INCIDENT_SERVICE = SYSTEMD_DIR / "report-mark-rerank-incident.service"
INCIDENT_TIMER = SYSTEMD_DIR / "report-mark-rerank-incident.timer"

EXIT_OK, EXIT_UNREACHABLE, EXIT_UNUSABLE, EXIT_NOT_APPLICABLE, EXIT_TOOLING = 0, 1, 2, 3, 4
MODEL = "BAAI/bge-reranker-v2-m3"
# 執行期組出來的假金鑰：不是任何真實服務的憑證。
API_KEY = "-".join(("fixed", "test", "secret", "rerank"))
REQUIRED_FIELDS = ("ts", "component", "probe", "status", "step", "http_code", "latency_ms", "attempts", "reason")


def _directives(path: Path, key: str) -> list[str]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        if name.strip() == key:
            out.append(value.strip())
    return out


def _seconds(path: Path, key: str) -> int:
    """只收純秒數（`60`、`10s`）；unit 改用別的寫法時這裡要跟著認。"""
    (value,) = _directives(path, key)
    m = re.fullmatch(r"(\d+)s?", value)
    if not m:
        raise ValueError(f"{path.name} 的 {key} 不是秒數：{value}")
    return int(m.group(1))


def _period_and_offset(timer: Path) -> tuple[int, int]:
    """`OnCalendar=*-*-* *:MM/N:SS` → （週期秒數, 每個週期內的觸發秒數）。只認這一種寫法，其餘直接失敗。"""
    (spec,) = _directives(timer, "OnCalendar")
    m = re.fullmatch(r"\*-\*-\* \*:(\d{2})/(\d+):(\d{2})", spec)
    if not m:
        raise ValueError(f"{timer.name} 不認得的 OnCalendar：{spec}")
    minute, step, second = (int(g) for g in m.groups())
    if 60 % step or minute >= step:
        raise ValueError(f"{timer.name} 的 OnCalendar 在整點前後不等距：{spec}")
    return step * 60, minute * 60 + second


def _environment(path: Path) -> dict[str, str]:
    """unit 的 `Environment=`；含空白的值在 unit 裡整個用雙引號包起來（`Environment="K=v v"`）。"""
    out = {}
    for value in _directives(path, "Environment"):
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        key, _, val = value.partition("=")
        out[key] = val
    return out


class _FakeTei:
    """最小的 TEI：`api_key` 有值時每個端點都要 Bearer；各端點的狀態碼與本體可以個別覆寫。"""

    def __init__(self, *, api_key: str = API_KEY, model_id: str = MODEL, health_status: int = 200,
                 info_status: int = 200, info_body: bytes | None = None, rerank_status: int = 200,
                 rerank_body: bytes = b'[{"index":0,"score":1.5}]', health_fail_first: int = 0):
        self.requests: list[tuple[str, str, bytes]] = []
        outer = self
        info = info_body
        if info is None:
            info = json.dumps({"model_id": model_id, "max_client_batch_size": 64}).encode()
        fail_left = [health_fail_first]

        class H(BaseHTTPRequestHandler):
            def _reply(self, status: int, body: bytes):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method: str):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append((method, self.path, body))
                if api_key and self.headers.get("Authorization") != f"Bearer {api_key}":
                    return self._reply(401, b'{"error":"unauthorized"}')
                if method == "GET" and self.path == "/health":
                    if fail_left[0] > 0:
                        fail_left[0] -= 1
                        return self._reply(502, b"bad gateway")
                    return self._reply(health_status, b"")
                if method == "GET" and self.path == "/info":
                    return self._reply(info_status, info)
                if method == "POST" and self.path == "/rerank":
                    return self._reply(rerank_status, rerank_body)
                return self._reply(404, b"{}")

            def do_GET(self):  # noqa: N802
                self._handle("GET")

            def do_POST(self):  # noqa: N802
                self._handle("POST")

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def paths(self) -> list[str]:
        return [p for _, p, _ in self.requests]

    def __enter__(self):
        Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()


def _closed_url() -> str:
    srv = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = srv.server_port
    srv.server_close()
    return f"http://127.0.0.1:{port}"


def run_probe(env_text: str | None, **extra) -> subprocess.CompletedProcess:
    """以一份臨時的 .env 跑探針；`env_text=None` 表示那份檔案不存在。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RERANK_", "FEED_HEALTH_"))}
    with tempfile.TemporaryDirectory() as d:
        # 變數名 `p`：tests/test_env_loading.py 的守門以名字分辨暫存目錄下的 .env 與 repo 根的 .env
        p = Path(d) / ".env"
        if env_text is not None:
            p.write_text(env_text, encoding="utf-8")
        env.update({"RERANK_HEALTH_ENV_FILE": str(p), "RERANK_HEALTH_TIMEOUT": "3",
                    "RERANK_HEALTH_RETRY_WAIT": "0", **extra})
        return subprocess.run(["bash", str(PROBE)], capture_output=True, text=True, env=env, timeout=60)


def dotenv(url: str, key: str = API_KEY, model: str | None = None) -> str:
    lines = ["# 其他設定", "DB_HOST=localhost", f"RERANK_REMOTE_URL={url}", f"RERANK_REMOTE_API_KEY={key}"]
    if model is not None:
        lines.append(f"RERANK_MODEL={model}")
    return "\n".join(lines) + "\n"


def parse(stdout: str) -> dict:
    line = stdout.strip().splitlines()[-1]
    return dict(kv.split("=", 1) for kv in line.split() if "=" in kv)


class ProbeExitCodeTests(unittest.TestCase):
    def assert_no_key(self, p: subprocess.CompletedProcess):
        self.assertNotIn(API_KEY, p.stdout)
        self.assertNotIn(API_KEY, p.stderr)

    # ── 任務要求的五種情況 ────────────────────────────────────────────────
    def test_empty_url_is_not_applicable(self):
        """URL 空＝這台沒有用遠端 rerank：exit 3（unit 的 SuccessExitStatus、P5 當健康），不發任何請求。"""
        for text in ("RERANK_REMOTE_URL=\n", "# RERANK_REMOTE_URL=http://127.0.0.1:1\n", "DB_HOST=localhost\n",
                     'RERANK_REMOTE_URL=""\n', "RERANK_REMOTE_URL=   # 沒有用遠端\n"):
            with self.subTest(text=text):
                p = run_probe(text)
                out = parse(p.stdout)
                self.assertEqual(p.returncode, EXIT_NOT_APPLICABLE, p.stderr)
                self.assertEqual((out["status"], out["reason"]), ("not_applicable", "remote_url_empty"))

    def test_healthy(self):
        with _FakeTei() as tei:
            p = run_probe(dotenv(tei.url))
        out = parse(p.stdout)
        self.assertEqual(p.returncode, EXIT_OK, p.stderr)
        self.assertEqual((out["status"], out["reason"], out["component"]), ("ok", "healthy", "rerank"))
        self.assertEqual(tei.paths(), ["/health", "/info", "/rerank"])
        method, _, body = tei.requests[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(json.loads(body), {"query": "ping", "texts": ["ping"], "raw_scores": True, "truncate": True})
        self.assert_no_key(p)

    def test_health_failure(self):
        with _FakeTei(health_status=503) as tei:
            p = run_probe(dotenv(tei.url))
        out = parse(p.stdout)
        self.assertEqual(p.returncode, EXIT_UNREACHABLE)
        self.assertEqual((out["status"], out["step"], out["reason"]), ("alert", "health", "health_http_503"))
        self.assertEqual(tei.paths(), ["/health", "/health"])  # 重試一次，之後不再往下探
        self.assert_no_key(p)

    def test_model_mismatch(self):
        with _FakeTei(model_id="BAAI/bge-reranker-base") as tei:
            p = run_probe(dotenv(tei.url))
        out = parse(p.stdout)
        self.assertEqual(p.returncode, EXIT_UNUSABLE)
        self.assertEqual((out["step"], out["reason"]), ("info", "model_mismatch"))
        self.assertIn("BAAI/bge-reranker-base", p.stderr)
        self.assertNotIn("/rerank", tei.paths())
        self.assert_no_key(p)

    def test_wrong_key(self):
        wrong = "-".join(("fixed", "test", "secret", "wrong"))
        with _FakeTei() as tei:
            p = run_probe(dotenv(tei.url, key=wrong))
        out = parse(p.stdout)
        self.assertEqual(p.returncode, EXIT_UNUSABLE)
        self.assertEqual((out["status"], out["reason"], out["http_code"]), ("alert", "auth_rejected", "401"))
        self.assertEqual(tei.paths(), ["/health"])  # 金鑰被拒不是暫時性錯誤，不重試
        self.assertNotIn(wrong, p.stdout + p.stderr)

    # ── 其餘分支 ──────────────────────────────────────────────────────────
    def test_wrong_key_when_health_is_open(self):
        """/health 不驗金鑰的伺服器：金鑰錯在 /info 才被拒，同樣歸 auth_rejected。"""
        with _FakeTei(api_key="") as tei:
            p = run_probe(dotenv(tei.url))
        self.assertEqual(p.returncode, EXIT_OK, p.stderr)
        with _FakeTei(api_key="", info_status=403) as tei:
            p = run_probe(dotenv(tei.url))
        out = parse(p.stdout)
        self.assertEqual((p.returncode, out["step"], out["reason"]), (EXIT_UNUSABLE, "info", "auth_rejected"))

    def test_unreachable_after_retries(self):
        p = run_probe(dotenv(_closed_url()))
        out = parse(p.stdout)
        self.assertEqual(p.returncode, EXIT_UNREACHABLE)
        self.assertRegex(out["reason"], r"^unreachable_curl_rc_[0-9]+$")
        self.assertEqual(out["attempts"], "2")

    def test_one_transient_health_failure_is_retried(self):
        with _FakeTei(health_fail_first=1) as tei:
            p = run_probe(dotenv(tei.url))
        self.assertEqual(p.returncode, EXIT_OK, p.stderr)
        self.assertEqual(tei.paths(), ["/health", "/health", "/info", "/rerank"])

    def test_rerank_failure_and_unreadable_bodies(self):
        with _FakeTei(rerank_status=500) as tei:
            p = run_probe(dotenv(tei.url))
        self.assertEqual((p.returncode, parse(p.stdout)["reason"]), (EXIT_UNUSABLE, "rerank_http_500"))
        with _FakeTei(rerank_body=b"[]") as tei:
            p = run_probe(dotenv(tei.url))
        self.assertEqual((p.returncode, parse(p.stdout)["reason"]), (EXIT_UNUSABLE, "rerank_unreadable"))
        with _FakeTei(info_body=b"<html>oops</html>") as tei:
            p = run_probe(dotenv(tei.url))
        self.assertEqual((p.returncode, parse(p.stdout)["reason"]), (EXIT_UNUSABLE, "info_unreadable"))

    def test_model_comes_from_dotenv_with_default(self):
        with _FakeTei(model_id="acme/other-reranker") as tei:
            p = run_probe(dotenv(tei.url, model="acme/other-reranker"))
        self.assertEqual(p.returncode, EXIT_OK, p.stderr)

    def test_dotenv_parsing_quotes_export_comments_and_last_wins(self):
        with _FakeTei() as tei:
            text = (f"RERANK_REMOTE_URL=http://127.0.0.1:1\n"
                    f'export RERANK_REMOTE_URL="{tei.url}/"   \n'
                    f"RERANK_REMOTE_API_KEY='{API_KEY}'\r\n"
                    f"RERANK_MODEL={MODEL}  # 與遠端相同\n")
            p = run_probe(text)
        self.assertEqual(p.returncode, EXIT_OK, p.stderr)

    def test_dotenv_is_data_not_code(self):
        """`.env` 只當資料讀：值裡的 shell 語法不會被執行。"""
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "executed"
            p = run_probe(f"RERANK_REMOTE_URL=$(touch {marker})\nX=`touch {marker}`\n")
            self.assertFalse(marker.exists())
        self.assertEqual(p.returncode, EXIT_UNREACHABLE)

    def test_environment_does_not_override_dotenv(self):
        """unit 的環境裡剛好有同名變數也不算數：探針回報的是 web 那份 .env 的設定。"""
        p = run_probe("RERANK_REMOTE_URL=\n", RERANK_REMOTE_URL=_closed_url())
        self.assertEqual(p.returncode, EXIT_NOT_APPLICABLE)

    def test_missing_dotenv_and_missing_curl_are_tooling(self):
        p = run_probe(None)
        self.assertEqual((p.returncode, parse(p.stdout)["reason"]), (EXIT_TOOLING, "env_file_unreadable"))
        p = subprocess.run(["/usr/bin/bash", str(PROBE)], capture_output=True, text=True, timeout=30,
                           env={"PATH": "/nonexistent"})
        self.assertEqual((p.returncode, parse(p.stdout)["reason"]), (EXIT_TOOLING, "curl_not_found"))

    def test_key_is_not_in_argv(self):
        """金鑰經 stdin 的 curl 設定檔送出：假的 curl 把 argv 記下來，裡面不得有金鑰與 URL。"""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "argv.log"
            fake = Path(tmp) / "curl"
            fake.write_text(f'#!/usr/bin/bash\nprintf "%s\\n" "$*" >> {log}\ncat > /dev/null\nprintf "\\n200"\n',
                            encoding="utf-8")
            fake.chmod(0o755)
            p = run_probe(dotenv("http://rerank.invalid"), PATH=f"{tmp}:/usr/bin:/bin")
            argv = log.read_text(encoding="utf-8")
        self.assertTrue(argv.strip())
        self.assertNotIn(API_KEY, argv)
        self.assertNotIn("rerank.invalid", argv)
        self.assert_no_key(p)

    def test_failure_message_says_fallback_and_remedy(self):
        """失敗時 stderr 那一行要讓人知道現況與處置：已退回本機 CPU、候選數 16，跑一鍵開啟指令。"""
        with _FakeTei(health_status=503) as tei:
            p = run_probe(dotenv(tei.url))
        lines = p.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1)
        for word in ("本機 CPU", "候選數 16", "scripts/rerank_pod.py on --yes"):
            self.assertIn(word, lines[0])

    def test_stdout_is_one_line_with_required_fields(self):
        with _FakeTei() as tei:
            p = run_probe(dotenv(tei.url))
        self.assertEqual(len(p.stdout.strip().splitlines()), 1)
        out = parse(p.stdout)
        for field in REQUIRED_FIELDS:
            self.assertIn(field, out)

    def test_probe_does_not_depend_on_python_or_send_webhooks(self):
        code = "\n".join(line for line in PROBE.read_text(encoding="utf-8").splitlines()
                         if not line.lstrip().startswith("#"))
        for word in ("python", "uv run", ".venv", "WEBHOOK", "hooks.slack", "source ", "eval "):
            self.assertNotIn(word, code)

    def test_exit_codes_map_onto_handler_branches(self):
        """1／2 落在 handler 的 CRITICAL 分支、3 當健康、4 是 WARNING——不必改 incident_handler.sh。"""
        handler = HANDLER.read_text(encoding="utf-8")
        self.assertIn('0|3) run_state_machine "$COMPONENT" healthy', handler)
        self.assertIn('1|2) run_state_machine "$COMPONENT" failing CRITICAL', handler)
        self.assertIn('4)   run_state_machine "$COMPONENT" failing WARNING', handler)


class RerankUnitTests(unittest.TestCase):
    def test_probe_service_accepts_not_applicable_and_fits_in_timer_interval(self):
        self.assertEqual(_directives(SERVICE, "SuccessExitStatus"), ["3"])
        self.assertEqual(_directives(SERVICE, "OnFailure"), [])
        self.assertEqual(_directives(SERVICE, "Type"), ["oneshot"])
        self.assertIn("check_rerank_health.sh", _directives(SERVICE, "ExecStart")[0])
        timeout = int(_directives(SERVICE, "TimeoutStartSec")[0])
        self.assertGreaterEqual(timeout, 2 * 10 + 5 + 10 + 10)  # 探針預設值下的最壞耗時
        self.assertLessEqual(timeout, 60)
        self.assertEqual(_directives(TIMER, "Persistent"), [])

    def test_probe_service_path_has_no_python_tooling(self):
        path = next(v for v in _directives(SERVICE, "Environment") if v.startswith("PATH="))
        self.assertNotIn("nvm", path)
        self.assertNotIn(".local/bin", path)

    def test_probe_service_does_not_load_secrets(self):
        """探針自己讀 .env；unit 不載 webhook 與 LLM 金鑰的環境檔。"""
        self.assertEqual(_directives(SERVICE, "EnvironmentFile"), ["-/etc/default/report-mark-sync"])

    def test_incident_unit_points_at_rerank_probe(self):
        env = _environment(INCIDENT_SERVICE)
        self.assertEqual(env["INCIDENT_PROBE_UNIT"], SERVICE.name)
        self.assertEqual(env["INCIDENT_TIMER_UNIT"], TIMER.name)
        self.assertEqual(env["INCIDENT_COMPONENT"], "rerank")
        self.assertEqual(env["INCIDENT_MONITOR_COMPONENT"], "rerank_monitor")
        self.assertTrue(env["INCIDENT_STATE_DIR"].endswith("/data/.incidents-rerank"))
        self.assertEqual(env["INCIDENT_REMINDER_SECONDS"], "3600")
        self.assertIn("incident_handler.sh", _directives(INCIDENT_SERVICE, "ExecStart")[0])
        self.assertEqual(_directives(INCIDENT_SERVICE, "OnFailure"), [])
        self.assertIn("-/etc/report-mark/alert.env", _directives(INCIDENT_SERVICE, "EnvironmentFile"))

    def test_timers_fire_on_wall_clock_only(self):
        """相位不得取決於 timer 何時被啟用：兩支都只用 OnCalendar，沒有相對於開機／啟用時間的觸發，也不加隨機延遲。"""
        for timer in (TIMER, INCIDENT_TIMER):
            with self.subTest(timer=timer.name):
                self.assertEqual(len(_directives(timer, "OnCalendar")), 1)
                for key in ("OnBootSec", "OnStartupSec", "OnActiveSec", "OnUnitActiveSec", "OnUnitInactiveSec",
                            "RandomizedDelaySec", "Persistent"):
                    self.assertEqual(_directives(timer, key), [], key)
                self.assertEqual(_period_and_offset(timer)[0], 120)

    def test_incident_never_fires_while_probe_may_still_run(self):
        """事件處理觸發時探針一定已經跑完，否則它只讀得到「執行中」、觀測永遠不更新（監控失明、真的故障也不告警）。

        探針最晚在名目時間後 AccuracySec 啟動、再 TimeoutStartSec 被 systemd 收掉；事件處理最早在自己的名目時間
        觸發、最晚再 AccuracySec 啟動，啟動後要在下一輪探針開始前讀完狀態。"""
        period, probe_at = _period_and_offset(TIMER)
        _, incident_at = _period_and_offset(INCIDENT_TIMER)
        probe_done_by = probe_at + _seconds(TIMER, "AccuracySec") + _seconds(SERVICE, "TimeoutStartSec")
        self.assertGreaterEqual(incident_at - probe_done_by, 10, "事件處理離探針的最晚結束時間不到 10 秒")
        incident_started_by = incident_at + _seconds(INCIDENT_TIMER, "AccuracySec")
        self.assertGreaterEqual(probe_at + period - incident_started_by, 10, "事件處理離下一輪探針不到 10 秒")

    def test_not_applicable_is_not_a_hold(self):
        """exit 3＝停用遠端 rerank：照 handler 預設當健康，進行中的事件會結案，不會永遠提醒。"""
        self.assertNotIn("INCIDENT_HOLD_EXIT_CODES", _environment(INCIDENT_SERVICE))

    def test_notification_hint_says_fallback_and_remedy(self):
        """Slack 的 FIRING／REMINDER 要帶現況與處置（handler 的 INCIDENT_FAILURE_HINT），不含 systemd 會展開的 %。"""
        hint = _environment(INCIDENT_SERVICE)["INCIDENT_FAILURE_HINT"]
        for word in ("本機 CPU", "候選數 16", "scripts/rerank_pod.py on --yes"):
            self.assertIn(word, hint)
        for ch in ('%', '"', "\\", "$"):
            self.assertNotIn(ch, hint)
        self.assertIn('FAILURE_HINT="${INCIDENT_FAILURE_HINT:-}"', HANDLER.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
