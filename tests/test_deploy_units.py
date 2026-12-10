# tests/test_deploy_units.py
"""`deploy/systemd/` 的靜態守門——把兩條「只寫在註解裡」的規約機械化。

為什麼需要這一支：2026-07-28 一次 unit 收回 repo 的部署，把 `HOME=%h` 裝上主機，
`report-mark-sync.service` 自此連續 10 輪 exit 2（uv 去建 `/root/.cache/uv` 遭
EACCES），整條 NAS 入庫管線停擺約 24 小時。rsync 那一段照常成功、檔案落到本地，
只有匯入沒發生——**看起來像什麼都沒進來，而不是像壞掉**。

`%h` 在系統層 unit 一律解析為 service manager 的家目錄（`/root`），**不受
`User=` 影響**——這是 systemd 的既定語意，不是本專案的設定失誤，所以它會一犯再犯。
同目錄另外兩支 unit 早就硬編碼 `/home/kashionz`，唯獨 sync 用 `%h`，是同一份
部署裡兩種寫法並存、其中一種壞掉。

第二條規約原本來自 `report-mark-web.service.d/path.conf` 的註解「日後用 nvm 升級 node
需同步更新此處的版本路徑」——web 的 drop-in 與 sync 的 env example 兩處的 nvm 路徑必須一致，
漏改一處的症狀是 `claude` 找不到。PR-M 移除 claude CLI 後 drop-in 刪除、sync 的 PATH 只剩 uv
（`SyncPathTests`）。
"""
import re
import unittest
from pathlib import Path

SYSTEMD_DIR = Path(__file__).resolve().parents[1] / "deploy" / "systemd"


def _units() -> list[Path]:
    return sorted(SYSTEMD_DIR.glob("*.service")) + sorted(SYSTEMD_DIR.glob("*.timer"))


def _directives(path: Path, key: str) -> list[str]:
    """取出某個 unit 內所有 `key=` 的值（略過註解行）。"""
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        if name.strip() == key:
            out.append(value.strip())
    return out


class SystemUnitHomeTests(unittest.TestCase):
    """系統層 unit 不得用 `%h` 指定 HOME。"""

    def test_no_unit_uses_percent_h_for_home(self) -> None:
        offenders = []
        for unit in _units():
            for value in _directives(unit, "Environment"):
                if value.startswith("HOME=") and "%h" in value:
                    offenders.append(f"{unit.name}: {value}")
        self.assertEqual(
            offenders,
            [],
            "系統層 unit 的 %h 解析為 /root（不受 User= 影響），會讓 uv/claude 的"
            " 快取與設定寫入失敗。請改硬編碼家目錄，與 report-mark-web.service 一致。",
        )

    def test_units_that_set_home_agree_on_one_path(self) -> None:
        """三支 unit 若各自硬編碼不同家目錄，等於埋下另一種漂移。"""
        homes = {
            unit.name: value.removeprefix("HOME=")
            for unit in _units()
            for value in _directives(unit, "Environment")
            if value.startswith("HOME=")
        }
        self.assertTrue(homes, "至少 report-mark-sync/web 應顯式設定 HOME")
        self.assertEqual(
            len(set(homes.values())),
            1,
            f"各 unit 的 HOME 不一致：{homes}",
        )


class SyncPathTests(unittest.TestCase):
    """`SYNC_PATH_EXTRA` 只為找到 uv（sync、audit、freshness、backfill、r2-reconcile 都靠它）。

    PR-M 前它還帶 nvm 的 node bin 給 claude CLI，並且必須與 web 的 PATH drop-in 逐字一致
    （`NvmPathAlignmentTests`）；CLI 移除後 drop-in 刪除、nvm 那段不再需要。
    """

    NVM_BIN = re.compile(r"/\.nvm/versions/node/")

    def _live(self, path: Path) -> str:
        return "\n".join(ln for ln in path.read_text(encoding="utf-8").splitlines() if not ln.strip().startswith("#"))

    def test_sync_path_still_finds_uv(self):
        live = self._live(SYSTEMD_DIR / "report-mark-sync.env.example")
        m = re.search(r"^SYNC_PATH_EXTRA=(.+)$", live, re.M)
        self.assertIsNotNone(m, "SYNC_PATH_EXTRA 不能刪：五支 unit 靠它找 uv")
        self.assertIn("/home/kashionz/.local/bin", m.group(1).split(":"))

    def test_no_nvm_or_claude_left_in_deploy(self):
        offenders = []
        for path in sorted(SYSTEMD_DIR.rglob("*")):
            if path.is_file() and self.NVM_BIN.search(self._live(path)):
                offenders.append(path.name)
        self.assertEqual(offenders, [], "nvm 的 node bin 只給 claude CLI 用，PR-M 後不該再出現")

    def test_web_path_dropin_is_gone(self):
        self.assertFalse((SYSTEMD_DIR / "report-mark-web.service.d").exists())


LLM_ENV_EXAMPLE = SYSTEMD_DIR / "report-mark-llm.env.example"
SYNC_ENV_EXAMPLE = SYSTEMD_DIR / "report-mark-sync.env.example"
LLM_ENV_PATH = "-/etc/default/report-mark-llm"
# 載入 LLM 金鑰檔的白名單。加一支要有使用者的決定（2026-10-06 設計決策 4 加了上傳 worker）。
LLM_ENV_LOADERS = ("report-mark-sync.service", "report-mark-upload.service")


def _live_lines(path: Path) -> list[str]:
    return [
        ln for ln in path.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]


class LlmEnvFileTests(unittest.TestCase):
    """LLM 金鑰檔：只給白名單上的 unit、格式兩種讀者都讀得懂、範例檔不帶金鑰。"""

    def test_only_whitelisted_units_load_llm_env(self) -> None:
        """環境變數裡有金鑰的行程越少越好：只有 sync 與上傳 worker（設計決策 4：白名單只加這一支）呼叫 LLM。"""
        loaders = sorted(
            unit.name for unit in _units()
            if any("report-mark-llm" in v for v in _directives(unit, "EnvironmentFile"))
        )
        self.assertEqual(loaders, sorted(LLM_ENV_LOADERS))

    def test_llm_env_loaded_after_shared_file(self) -> None:
        for name in LLM_ENV_LOADERS:
            with self.subTest(unit=name):
                files = _directives(SYSTEMD_DIR / name, "EnvironmentFile")
                self.assertIn(LLM_ENV_PATH, files, "要用 `-` 前綴：金鑰檔還沒安裝時 unit 仍要能啟動")
                self.assertIn("-/etc/default/report-mark-sync", files)
                self.assertLess(files.index("-/etc/default/report-mark-sync"), files.index(LLM_ENV_PATH))

    def test_llm_example_key_is_empty(self) -> None:
        keys = [ln.partition("=")[2] for ln in _live_lines(LLM_ENV_EXAMPLE) if ln.startswith("OPENAI_API_KEY=")]
        self.assertEqual(keys, [""], "範例檔的金鑰必須存在且為空")

    def test_llm_example_has_no_inline_comment_quotes_or_duplicates(self) -> None:
        """systemd 不剝行尾註解（# 之後會成為值），引號兩種讀者的處理也不同；重複鍵兩者取值相反。"""
        keys = []
        for ln in _live_lines(LLM_ENV_EXAMPLE):
            key, sep, value = ln.partition("=")
            self.assertTrue(sep, ln)
            self.assertNotIn("#", value, ln)
            self.assertFalse(any(q in value for q in "\"'"), ln)
            self.assertEqual(key, key.strip(), ln)
            keys.append(key)
        self.assertEqual(len(keys), len(set(keys)))

    def test_llm_example_has_no_retired_fallback_knob(self) -> None:
        self.assertNotIn("LLM_CONTENT_FALLBACK", LLM_ENV_EXAMPLE.read_text(encoding="utf-8"))

    def test_llm_example_header_has_install_instructions(self) -> None:
        text = LLM_ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn(
            "sudo install -m 0640 -o root -g kashionz deploy/systemd/report-mark-llm.env.example"
            " /etc/default/report-mark-llm",
            text,
        )
        self.assertIn("sudoedit", text)
        self.assertIn("source", text)

    def test_sync_example_has_no_llm_keys(self) -> None:
        """金鑰與模型旋鈕只放 llm 檔：共用檔是其他 unit 也讀、`db_backup.sh` 會逐鍵讀的檔。"""
        offenders = [
            ln for ln in _live_lines(SYNC_ENV_EXAMPLE)
            if re.match(r"(OPENAI_|OPENCODE_GO_|AZURE_OPENAI_|ANTHROPIC_|LLM_|[A-Z_]+_MODELS?=)", ln)
        ]
        self.assertEqual(offenders, [])


class UploadUnitTests(unittest.TestCase):
    """上傳 worker（report-mark-upload.service／.timer；Admin v1.5 PR-5）的形狀與設計決策。"""

    SERVICE = SYSTEMD_DIR / "report-mark-upload.service"
    TIMER = SYSTEMD_DIR / "report-mark-upload.timer"

    def test_timer_every_five_minutes_without_catch_up(self) -> None:
        """設計決策 3：每 5 分鐘、`Persistent=false`（剛開機的那一刻 DB 與 clamd 容器都還沒起來）。"""
        self.assertEqual(_directives(self.TIMER, "OnCalendar"), ["*-*-* *:00/5:00"])
        self.assertEqual(_directives(self.TIMER, "Persistent"), ["false"])

    def test_resource_limits(self) -> None:
        """設計 1.1：nice 19、idle I/O、MemoryMax=4G、torch 4 執行緒。"""
        self.assertEqual(_directives(self.SERVICE, "Nice"), ["19"])
        self.assertEqual(_directives(self.SERVICE, "IOSchedulingClass"), ["idle"])
        self.assertEqual(_directives(self.SERVICE, "MemoryMax"), ["4G"])
        self.assertIn("EMBED_TORCH_THREADS=4", _directives(self.SERVICE, "Environment"))

    def test_failure_and_success_exit_codes(self) -> None:
        """rc=1 與 rc=3（LLM 設定錯誤，不會自己好）告警；rc=2（DB 不跑）與 rc=75（撞 claude 鎖）不告警——
        timer 每 5 分鐘、告警器沒有去重。"""
        self.assertEqual(_directives(self.SERVICE, "OnFailure"), ["report-mark-alert@%n.service"])
        success = sorted(" ".join(_directives(self.SERVICE, "SuccessExitStatus")).split())
        self.assertEqual(success, ["2", "75"])
        self.assertNotIn("3", success, "LLM 設定錯誤必須告警")
        self.assertEqual(_directives(self.SERVICE, "Type"), ["oneshot"])

    def test_runs_the_shell_and_loads_alert_secret(self) -> None:
        exec_start = " ".join(_directives(self.SERVICE, "ExecStart"))
        self.assertIn("/scripts/process_uploads.sh", exec_start)
        self.assertIn("-/etc/report-mark/alert.env", _directives(self.SERVICE, "EnvironmentFile"))

    def test_shell_exit_codes_match_unit(self) -> None:
        """殼的「環境型不跑」與「撞鎖」退出碼要與 unit 的 SuccessExitStatus 一致。"""
        sh = (SYSTEMD_DIR.parents[1] / "scripts" / "process_uploads.sh").read_text(encoding="utf-8")
        self.assertRegex(sh, r"(?m)^LOCK_BUSY_RC=75$")
        self.assertRegex(sh, r"(?m)^ENV_ABORT_RC=2$")
        self.assertRegex(sh, r"(?m)^LLM_CONFIG_RC=3$")
        py = (SYSTEMD_DIR.parents[1] / "scripts" / "process_uploads.py").read_text(encoding="utf-8")
        self.assertRegex(py, r"(?m)^RC_ENV = 2\b")
        self.assertRegex(py, r"(?m)^RC_LLM_CONFIG = 3\b")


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


def _probe_incident_pairs() -> list[tuple[Path, Path, Path]]:
    """每一組「探針＋事件處理」→（探針 service, 探針 timer, 事件處理 timer）。

    從 `*incident.service` 的 `INCIDENT_PROBE_UNIT`／`INCIDENT_TIMER_UNIT` 找出它消費的探針；沒設的那一支
    （web）吃 scripts/incident_handler.sh 的預設值。新增一組時自動納入，不必回來改這裡。"""
    pairs = []
    for service in sorted(SYSTEMD_DIR.glob("report-mark-*incident.service")):
        env = dict(v.split("=", 1) for v in _directives(service, "Environment") if v.startswith("INCIDENT_"))
        probe_service = SYSTEMD_DIR / env.get("INCIDENT_PROBE_UNIT", "report-mark-health.service")
        probe_timer = SYSTEMD_DIR / env.get("INCIDENT_TIMER_UNIT", "report-mark-health.timer")
        pairs.append((probe_service, probe_timer, service.with_suffix(".timer")))
    return pairs


class ProbeIncidentTimerPhaseTests(unittest.TestCase):
    """每一組「探針＋事件處理」的 timer 相位固定錯開，與 timer 何時被啟用無關。

    2026-12-10：rerank 那組的兩支 timer 被一起 `enable --now`，`OnBootSec`／`OnUnitActiveSec` 的相位於是相同；
    事件處理每一輪都在探針還在跑時觸發、只讀得到「執行中」，觀測 10 小時沒更新（監控失明），真的故障也發不出去。
    相位釘在牆上時鐘（`OnCalendar`）之後，怎麼安裝、重啟都不會同相位。"""

    def test_every_incident_unit_is_paired_with_existing_timers(self):
        pairs = _probe_incident_pairs()
        self.assertGreaterEqual(len(pairs), 8)
        for probe_service, probe_timer, incident_timer in pairs:
            for unit in (probe_service, probe_timer, incident_timer):
                self.assertTrue(unit.is_file(), unit.name)
        probe_timers = [t.name for _, t, _ in pairs]
        self.assertEqual(len(probe_timers), len(set(probe_timers)), "兩組事件處理不得消費同一支探針")

    def test_timers_fire_on_wall_clock_only(self):
        """只用 OnCalendar：沒有相對於開機／啟用時間的觸發，不加隨機延遲，也不補跑。"""
        for _, probe_timer, incident_timer in _probe_incident_pairs():
            for timer in (probe_timer, incident_timer):
                with self.subTest(timer=timer.name):
                    self.assertEqual(len(_directives(timer, "OnCalendar")), 1)
                    for key in ("OnBootSec", "OnStartupSec", "OnActiveSec", "OnUnitActiveSec", "OnUnitInactiveSec",
                                "RandomizedDelaySec", "Persistent"):
                        self.assertEqual(_directives(timer, key), [], key)

    def test_incident_never_fires_while_probe_may_still_run(self):
        """事件處理觸發時同一輪探針一定已經跑完，啟動時離下一輪探針也還有餘裕（兩段各至少 10 秒）。

        探針最晚在名目時間後 AccuracySec 啟動、再 TimeoutStartSec 被 systemd 收掉；事件處理最早在自己的名目時間
        觸發、最晚再 AccuracySec 啟動，啟動後要在下一輪探針開始前讀完狀態。"""
        for probe_service, probe_timer, incident_timer in _probe_incident_pairs():
            with self.subTest(incident=incident_timer.name):
                period, probe_at = _period_and_offset(probe_timer)
                incident_period, incident_at = _period_and_offset(incident_timer)
                self.assertEqual(incident_period, period, "週期不同，相位會漂移")
                # 事件處理落在探針之後的同一個週期內（跨過週期邊界時往後推一個週期）
                incident_at += period if incident_at <= probe_at else 0
                probe_done_by = (
                    probe_at + _seconds(probe_timer, "AccuracySec") + _seconds(probe_service, "TimeoutStartSec")
                )
                self.assertGreaterEqual(incident_at - probe_done_by, 10, "事件處理離探針的最晚結束時間不到 10 秒")
                incident_started_by = incident_at + _seconds(incident_timer, "AccuracySec")
                self.assertGreaterEqual(probe_at + period - incident_started_by, 10, "事件處理離下一輪探針不到 10 秒")

    def test_probes_do_not_all_fire_in_the_same_second(self):
        """各組探針的秒數錯開，不擠在同一秒。"""
        offsets = {t.name: _period_and_offset(t) for _, t, _ in _probe_incident_pairs()}
        self.assertEqual(len(set(offsets.values())), len(offsets), offsets)


if __name__ == "__main__":
    unittest.main()
