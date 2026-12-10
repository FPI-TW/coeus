# tests/test_linebot_health_probe.py
"""LineBot 健康探針（`scripts/check_linebot_health.sh`）的退出碼契約與開機寬限。

探針的 timer 釘在牆上時鐘、不等開機。主機重開機後 Windows 側的看門狗要一點時間才把 bot 拉起來，
這段時間探測失敗不該開一則 FIRING 再 RESOLVED：主機開機未滿 `LINEBOT_BOOT_GRACE` 秒時，失敗回 3，
LineBot 那組事件處理把 3 當 hold（不開也不關）。寬限只吸收失敗，成功照常回 0。

不對真的 bot 發請求：`/health` 用本機假伺服器代替，開機多久用假的 uptime 檔。
"""
import os
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_incident_handler import _Harness, last_emit  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE = REPO_ROOT / "scripts" / "check_linebot_health.sh"
SYSTEMD_DIR = REPO_ROOT / "deploy" / "systemd"
SERVICE = SYSTEMD_DIR / "report-mark-linebot-health.service"
INCIDENT_SERVICE = SYSTEMD_DIR / "report-mark-linebot-incident.service"

EXIT_OK, EXIT_DOWN, EXIT_DEGRADED, EXIT_BOOT_GRACE, EXIT_TOOLING = 0, 1, 2, 3, 4


def _directives(path: Path, key: str) -> list[str]:
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        if name.strip() == key:
            out.append(value.strip())
    return out


class _Server:
    """回固定狀態碼的本機 HTTP 伺服器；用 127.0.0.1 避開 ::1 解析。"""

    def __init__(self, status: int, body: bytes = b"{}"):
        outer_status, outer_body = status, body

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(outer_status)
                self.end_headers()
                self.wfile.write(outer_body)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/health"

    def __enter__(self):
        Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()


def _closed_url() -> str:
    """拿一個確定沒有 listener 的埠：綁起來取號再關掉。"""
    srv = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = srv.server_port
    srv.server_close()
    return f"http://127.0.0.1:{port}/health"


def parse(stdout: str) -> dict:
    line = stdout.strip().splitlines()[-1]
    return dict(kv.split("=", 1) for kv in line.split() if "=" in kv)


class _ProbeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.uptime = Path(self.tmp.name) / "uptime"

    def run_probe(self, url: str, uptime: str | None = "86400.00", grace: str = "300") -> subprocess.CompletedProcess:
        """預設是開機一天後（寬限外）；`uptime=None` 表示 uptime 檔不存在。"""
        if uptime is None:
            self.uptime.unlink(missing_ok=True)
        else:
            self.uptime.write_text(f"{uptime} 1234.56\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("LINEBOT_")}
        env.update({
            "LINEBOT_HEALTH_URL": url,
            "LINEBOT_HEALTH_RETRIES": "1",
            "LINEBOT_HEALTH_RETRY_WAIT": "1",
            "LINEBOT_HEALTH_TIMEOUT": "2",
            "LINEBOT_BOOT_GRACE": grace,
            "HEALTH_UPTIME_FILE": str(self.uptime),
        })
        return subprocess.run(["bash", str(PROBE)], capture_output=True, text=True, env=env, timeout=60)


class LinebotProbeBehaviourTests(_ProbeCase):
    def test_200_is_ok(self) -> None:
        with _Server(200) as bot:
            p = self.run_probe(bot.url)
        self.assertEqual(p.returncode, EXIT_OK, p.stderr)
        self.assertEqual(parse(p.stdout)["status"], "ok")

    def test_unreachable_is_down(self) -> None:
        p = self.run_probe(_closed_url())
        self.assertEqual(p.returncode, EXIT_DOWN, p.stdout + p.stderr)
        out = parse(p.stdout)
        self.assertEqual((out["component"], out["status"]), ("linebot", "down"))
        self.assertTrue(out["reason"].startswith("connect_failed_curl_rc_"), out)

    def test_503_is_degraded_not_down(self) -> None:
        """活著但存不了檔：處置（查 NAS）與沒在跑（查看門狗）不同，退出碼要分開。"""
        with _Server(503, b'{"nas_writable": false}') as bot:
            p = self.run_probe(bot.url)
        self.assertEqual(p.returncode, EXIT_DEGRADED, p.stdout + p.stderr)
        self.assertEqual(parse(p.stdout)["reason"], "cannot_save")
        self.assertIn("nas_writable", p.stderr)

    def test_unexpected_status_is_down(self) -> None:
        with _Server(404) as bot:
            p = self.run_probe(bot.url)
        self.assertEqual(p.returncode, EXIT_DOWN)
        self.assertEqual(parse(p.stdout)["reason"], "unexpected_http_404")


class LinebotProbeBootGraceTests(_ProbeCase):
    def test_down_inside_grace_is_hold(self) -> None:
        p = self.run_probe(_closed_url(), uptime="42.17")
        self.assertEqual(p.returncode, EXIT_BOOT_GRACE, p.stdout + p.stderr)
        out = parse(p.stdout)
        self.assertEqual((out["status"], out["reason"]), ("boot_grace", "uptime_42s_lt_300s"))
        self.assertEqual(p.stderr, "", "寬限內不是故障，不印處置提示")

    def test_degraded_inside_grace_is_hold(self) -> None:
        """NAS 還沒掛上時 bot 回 503：同樣是開機後自己會好的那一類。"""
        with _Server(503) as bot:
            p = self.run_probe(bot.url, uptime="42.17")
        self.assertEqual(p.returncode, EXIT_BOOT_GRACE, p.stdout + p.stderr)
        self.assertEqual(parse(p.stdout)["http_code"], "503")

    def test_success_inside_grace_is_reported_normally(self) -> None:
        """寬限只吸收失敗：bot 已經回 200 就照常回 0，進行中的事件才關得掉。"""
        with _Server(200) as bot:
            p = self.run_probe(bot.url, uptime="42.17")
        self.assertEqual(p.returncode, EXIT_OK, p.stderr)
        self.assertEqual(parse(p.stdout)["status"], "ok")

    def test_failure_after_grace_alerts(self) -> None:
        for uptime in ("300.00", "86400.50"):
            with self.subTest(uptime=uptime):
                p = self.run_probe(_closed_url(), uptime=uptime)
                self.assertEqual(p.returncode, EXIT_DOWN, p.stdout + p.stderr)
        with _Server(503) as bot:
            self.assertEqual(self.run_probe(bot.url, uptime="300.00").returncode, EXIT_DEGRADED)

    def test_grace_length_is_configurable(self) -> None:
        self.assertEqual(self.run_probe(_closed_url(), uptime="500.00", grace="600").returncode, EXIT_BOOT_GRACE)
        self.assertEqual(self.run_probe(_closed_url(), uptime="5.00", grace="0").returncode, EXIT_DOWN)

    def test_unreadable_uptime_or_bad_grace_alerts(self) -> None:
        """判不出開機多久或寬限寫壞：照常告警，不靜默。"""
        cases = {"檔案不在": (None, "300"), "不是數字": ("soon", "300"), "寬限不是數字": ("5.00", "five")}
        for label, (uptime, grace) in cases.items():
            with self.subTest(label):
                p = self.run_probe(_closed_url(), uptime=uptime, grace=grace)
                self.assertEqual(p.returncode, EXIT_DOWN, p.stdout + p.stderr)

    def test_default_grace_matches_the_old_boot_delay(self) -> None:
        self.assertIn('LINEBOT_BOOT_GRACE="${LINEBOT_BOOT_GRACE:-300}"', PROBE.read_text(encoding="utf-8"))


class LinebotBootGraceThroughP5Tests(unittest.TestCase):
    """探針的 3 經過事件處理：LineBot 那組設 INCIDENT_HOLD_EXIT_CODES=3，寬限那一輪不開也不關。"""

    def setUp(self) -> None:
        self.h = _Harness(webhook="http://hook.invalid/x")
        self.addCleanup(self.h.tmp.cleanup)
        env = dict(v.split("=", 1) for v in _directives(INCIDENT_SERVICE, "Environment"))
        self.hold = env["INCIDENT_HOLD_EXIT_CODES"]

    def _round(self, code: int) -> dict:
        self.h.set_probe(code, result="success" if code in (0, 3) else "exit-code")
        p = self.h.run(INCIDENT_COMPONENT="linebot", INCIDENT_MONITOR_COMPONENT="linebot_monitor",
                       INCIDENT_HOLD_EXIT_CODES=self.hold)
        return last_emit(p.stdout, "linebot")

    def test_grace_round_does_not_open_an_incident(self) -> None:
        out = self._round(EXIT_BOOT_GRACE)
        self.assertEqual((out["action"], out["status"]), ("noop", "held"))
        self.assertEqual(self.h.webhook_calls(), 0)
        self.assertEqual(self._round(EXIT_OK)["incident"], "CLOSED")
        self.assertEqual(self.h.webhook_calls(), 0, "寬限後恢復：從頭到尾沒有通知")

    def test_grace_round_does_not_close_an_open_incident(self) -> None:
        """事件狀態檔跨重開機留著：開機後寬限那一輪不得送 RESOLVED，等 bot 真的回 200 才關。"""
        self.assertEqual(self._round(EXIT_DOWN)["incident"], "FIRING")
        calls = self.h.webhook_calls()
        held = self._round(EXIT_BOOT_GRACE)
        self.assertEqual(held["incident"], "FIRING")
        self.assertEqual(self.h.webhook_calls(), calls, "hold 那一輪不送 RESOLVED")
        self.assertEqual(self._round(EXIT_OK)["incident"], "CLOSED")


class LinebotUnitContractTests(unittest.TestCase):
    def test_probe_does_not_depend_on_python(self) -> None:
        code = "\n".join(
            line for line in PROBE.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")
        )
        for word in ("python", "uv run", ".venv"):
            self.assertNotIn(word, code)

    def test_service_accepts_only_the_grace_exit(self) -> None:
        """只放行 3：放行 1、2、4 會讓真故障在 systemd 眼中變成 success。"""
        self.assertEqual(_directives(SERVICE, "SuccessExitStatus"), [str(EXIT_BOOT_GRACE)])
        self.assertEqual(_directives(SERVICE, "OnFailure"), [])

    def test_incident_unit_holds_on_the_grace_exit(self) -> None:
        """handler 預設把 3 當健康；少了這一行，開機寬限那一輪會把進行中的事件關掉。"""
        env = dict(v.split("=", 1) for v in _directives(INCIDENT_SERVICE, "Environment"))
        self.assertEqual(env["INCIDENT_HOLD_EXIT_CODES"].replace(",", " ").split(), [str(EXIT_BOOT_GRACE)])
        self.assertEqual(env["INCIDENT_PROBE_UNIT"], SERVICE.name)


if __name__ == "__main__":
    unittest.main()
