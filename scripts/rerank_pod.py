#!/usr/bin/env python3
"""遠端 GPU rerank Pod 的開、關、現況與閒置自動關：`on`／`off`／`status`／`idle-check`。

遠端 rerank 只在展示時開，平常關著；測試環境（辦公室主機）與正式環境（EC2）共用同一台 Pod。在辦公室主機由人
執行（RunPod 的帳號金鑰只放這台）。只用標準庫；建 Pod、TEI 驗證、`.env` 替換、EC2 的 ssh 步驟都用
`scripts/recreate_rerank_pod.py` 的函式。

- `on`：有停著的 Pod 就啟動；啟動不了（例如那台機器的 GPU 被租走）就新建一台，新的驗證通過後刪掉舊的；沒有 Pod
  就直接新建。等 `/health`、驗 `/info` 與 401，把網址寫進目標環境的 `.env`、重啟 web、等 `/readyz`。
- `off`：把目標環境的 `RERANK_REMOTE_URL` 清空（web 走本機 CPU、探針回 3＝不適用）、重啟 web、等 `/readyz`，
  再停掉 Pod。先清環境再停 Pod，web 不會有指著一台停掉的 Pod 的時段。還有別的環境指著它時不停。
- `status`：Pod、兩個環境的 `RERANK_REMOTE_URL`、`/health`。唯讀。
- `idle-check`：給 timer 跑（`report-mark-rerank-idle.timer`），不問任何問題。Pod 在跑而連續 `--idle-minutes` 分鐘
  沒有真實問答的 rerank 請求，就把指向這台 Pod 的環境清空再停 Pod，並送 Slack 通知。沒有在跑的 Pod 就什麼都不做。
  - 判準：TEI 的 `/metrics`（不需金鑰）有兩個累計值——`te_request_count`（每個 `/rerank` 請求加 1）與
    `te_predict_count`（請求裡每一段文字加 1）。探針的 `/rerank` 只帶一段文字，兩者各加 1；問答一次送多段候選，
    `te_predict_count` 加得比 `te_request_count` 多。所以兩次讀數之間「`te_predict_count` 的增量大於
    `te_request_count` 的增量」＝有真實問答，否則＝閒置。不必知道探針打了幾次、有幾個環境在探。
  - 正式環境照 `off` 經 ssh 清空並重啟 web；測試環境只清 `.env`、不重啟（重啟要 sudo，timer 不能問密碼），通知裡帶
    重啟指令。重啟之前測試環境的 web 還指著停掉的 Pod，問答自動退回本機 CPU。
  - 連不上正式環境（例如 AWS SSO 過期）時什麼都不改、Pod 不停，改送「閒置但無法自動關」的通知，每
    `--notify-interval-minutes` 分鐘最多一則。
  - 狀態（上次讀數、閒置起點、上次通知時間）在 `data/rerank_idle_state.json`；`on` 動過 Pod 會清掉它重新計時。

目標含 EC2 時一律要 `--yes`，沒有就只印計畫、什麼都不做。開與關都冪等：環境已經是目標值就不改、不重啟。
任一步失敗就停，印出 Pod 與兩個環境當下的實際狀態；本次新建或啟動的 Pod 驗證沒過會刪掉或停回去。

金鑰只從檔案讀，不經 argv、不印出；環境只讀 `RERANK_REMOTE_URL` 那一行，不碰金鑰那一行。

退出碼：0 完成（`idle-check`：不必關或已關）、1 失敗（訊息在 stderr；`idle-check`：該關而沒關成）、2 參數錯誤。
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recreate_rerank_pod as rr  # noqa: E402

SELF = "scripts/rerank_pod.py"
STOPPED_STATES = ("EXITED", "STOPPED")
TARGETS = ("test", "ec2")
LABELS = {"test": "測試環境", "ec2": "正式環境"}
EMPTY = "（空，本機 CPU）"

DEFAULT_STATE_FILE = str(Path(__file__).resolve().parents[1] / "data" / "rerank_idle_state.json")
IDLE_MINUTES_ENV = "RERANK_IDLE_MINUTES"
WEBHOOK_ENV = "REPORT_MARK_ALERT_WEBHOOK"  # 與 scripts/incident_handler.sh 同一個（/etc/report-mark/alert.env）
IDLE_COMPONENT = "rerank_idle"

# argv → 退出碼；stdin／stdout／stderr 直接接終端機（sudo 要能問密碼）。
RunTty = Callable[[list[str]], int]


def tty_run(argv: list[str]) -> int:
    return subprocess.run(argv, check=False).returncode  # noqa: S603


def parse_env_url(text: str, where: str) -> str:
    """從 `.env` 的內容（或只含那一行的輸出）取出唯一的 `RERANK_REMOTE_URL` 值。"""
    prefix = f"{rr.ENV_KEY}="
    hits = [line.rstrip("\r")[len(prefix):] for line in text.split("\n") if line.startswith(prefix)]
    if len(hits) != 1:
        raise rr.RecreateError(f"{where} 裡 {prefix} 開頭的行有 {len(hits)} 行，應該恰好 1 行。")
    return hits[0].strip()


class Ctx:
    """一次執行共用的東西：參數、注入的 I/O、輸出。"""

    def __init__(self, args: argparse.Namespace, http: rr.Http, run: rr.Run, run_tty: RunTty,
                 sleep: Callable[[float], None], clock: Callable[[], float], console: rr.Console):
        self.args, self.http, self.run, self.run_tty = args, http, run, run_tty
        self.sleep, self.clock, self.console = sleep, clock, console
        self.changed = False

    def say(self, msg: str = "") -> None:
        self.console.say(msg)


# ── 兩個環境 ─────────────────────────────────────────────────────────────────

class LocalEnv:
    key = "test"

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.path = Path(ctx.args.test_env_file).expanduser()
        self.where = str(self.path)

    def read(self) -> str:
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise rr.RecreateError(f"讀不到 {self.path}：{e.strerror or e}") from e
        return parse_env_url(text, str(self.path))

    def restart_commands(self) -> list[str]:
        return [f"sudo systemctl restart {rr.WEB_UNIT}", f"curl -fsS {self.ctx.args.test_readyz_url}"]

    def write(self, url: str) -> None:
        _old, backup = rr.replace_env_url(self.path, url)
        self.ctx.say(f"  已寫入 {self.path}（備份：{backup}）")

    def restart(self) -> None:
        ctx, args = self.ctx, self.ctx.args
        ctx.say(f"  重啟 {rr.WEB_UNIT}（sudo 會問密碼）")
        code = ctx.run_tty(["sudo", "systemctl", "restart", rr.WEB_UNIT])
        if code != 0:
            raise rr.RecreateError(
                f"測試環境的 {rr.WEB_UNIT} 重啟失敗（退出碼 {code}）；.env 已經改了，web 還在用舊設定。"
                f"手動執行：{self.restart_commands()[0]}")
        deadline = ctx.clock() + args.readyz_timeout
        last = "還沒有回應"
        while True:
            try:
                status, _ = ctx.http("GET", args.test_readyz_url, {}, None, 10.0)
                if status == 200:
                    ctx.say("  /readyz 回 200")
                    return
                last = f"HTTP {status}"
            except rr.TransportError as e:
                last = str(e)
            if ctx.clock() + 5.0 > deadline:
                raise rr.RecreateError(
                    f"測試環境重啟後等了 {args.readyz_timeout:g} 秒，{args.test_readyz_url} 仍未就緒（{last}）。\n"
                    f"  查：journalctl -u {rr.WEB_UNIT} -n 80 --no-pager")
            ctx.sleep(5.0)


class Ec2Env:
    key = "ec2"

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        a = ctx.args
        self.env_file = f"{a.ec2_dir.rstrip('/')}/.env"
        self.where = f"{a.ec2_host}:{self.env_file}"
        self.ssh = ["ssh", "-o", "BatchMode=yes", a.ec2_host]

    def read_argv(self) -> list[str]:
        return [*self.ssh, f"grep -E {shlex.quote('^' + rr.ENV_KEY + '=')} {shlex.quote(self.env_file)}"]

    def read(self) -> str:
        code, out = self.ctx.run(self.read_argv(), None)
        if code not in (0, 1) or (code == 1 and out.strip()):  # grep：1＝沒有符合的行；其餘是 ssh 或讀檔失敗
            raise rr.RecreateError(f"讀不到 {self.where}（退出碼 {code}）：{out.strip()[-300:]}")
        return parse_env_url(out, self.where)

    def steps(self, url: str) -> list[tuple[str, list[str], bool]]:
        a = self.ctx.args
        return rr.ec2_steps(a.ec2_host, a.ec2_dir, a.ec2_readyz_url, url)

    def restart_commands(self) -> list[str]:
        return [shlex.join(argv) for _desc, argv, _stdin in self.steps("")[1:]]

    def write(self, url: str) -> None:
        _desc, argv, _stdin = self.steps(url)[0]
        code, out = self.ctx.run(argv, Path(rr.__file__).read_text(encoding="utf-8"))
        if code != 0:
            raise rr.RecreateError(f"EC2 的 .env 替換失敗（退出碼 {code}），web 沒有重啟：\n{out.strip()}")
        self.ctx.say(f"  {out.strip()}")


def point_env(env, url: str, ctx: Ctx) -> None:
    """把一個環境指到 `url`（空字串＝本機 CPU）；已經是就不改、不重啟。"""
    label = LABELS[env.key]
    current = env.read()
    if current == url:
        ctx.say(f"{label}：{rr.ENV_KEY} 已經是 {url or EMPTY}，沒有改、沒有重啟。")
        return
    ctx.say(f"{label}：{rr.ENV_KEY} 由 {current or EMPTY} 改成 {url or EMPTY}")
    ctx.changed = True
    if ctx.args.no_restart:
        env.write(url)
        ctx.say("  --no-restart：web 還在用舊設定，重啟後才生效：")
        for cmd in env.restart_commands():
            ctx.say(f"    {cmd}")
    elif env.key == "ec2":
        a = ctx.args
        rr.apply_ec2(a.ec2_host, a.ec2_dir, a.ec2_readyz_url, url, run=ctx.run, readyz_timeout=a.readyz_timeout,
                     interval=5.0, clock=ctx.clock, sleep=ctx.sleep, console=ctx.console)
    else:
        env.write(url)
        env.restart()


# ── Pod ─────────────────────────────────────────────────────────────────────

def is_stopped(pod: dict) -> bool:
    return rr.pod_state(pod) in STOPPED_STATES


def pod_cloud(pod: dict) -> str:
    for key in ("cloud", "cloudType"):
        if pod.get(key):
            return str(pod[key]).upper()
    machine = pod.get("machine")
    if isinstance(machine, dict) and isinstance(machine.get("secureCloud"), bool):
        return "SECURE" if machine["secureCloud"] else "COMMUNITY"
    return "?"


def pod_cost(pod: dict) -> str:
    # REST v2 的 `GET /v2/pods` 回的每小時成本欄位是 `cost`；其餘兩個是備援
    for key in ("cost", "adjustedCostPerHr", "costPerHr"):
        value = pod.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f"${value:g}/hr"
    return "成本 ?"


def pod_line(pod: dict) -> str:
    return f"{pod['id']}  {pod_cloud(pod)}  {rr.pod_state(pod)}  {pod_cost(pod)}  {rr.proxy_url(pod['id'])}"


def find_pods(api: rr.RunPod, pod_id: str | None, purpose: str) -> list[dict]:
    """名稱是 `coeus-rerank-tei` 的 Pod：0 或 1 台。多台而沒有 `--pod-id` 就拒絕。"""
    if pod_id:
        pod = rr.require_named_pod(api, pod_id, purpose)
        if pod is None:
            raise rr.RecreateError(f"Pod {pod_id} 不存在。")
        return [pod]
    pods = api.list_named()
    if len(pods) > 1:
        listing = "\n".join(f"  {pod_line(p)}" for p in pods)
        raise rr.RecreateError(
            f"帳號裡名稱是 {rr.POD_NAME} 的 Pod 有 {len(pods)} 台，不知道要{purpose}哪一台；"
            f"沒有改任何東西。\n{listing}\n"
            f"以 --pod-id <id> 指定一台；多的到 RunPod 主控台刪除。")
    return pods


# ── 現況 ─────────────────────────────────────────────────────────────────────

def report_state(ctx: Ctx, api: rr.RunPod | None) -> bool:
    """印出 Pod、兩個環境、`/health` 的實際狀態。只讀；任何一項查不到回 False，其餘照印。"""
    ok = True
    urls: list[str] = []
    ctx.say(f"Pod（{rr.POD_NAME}）：")
    if api is None:
        ok = False
        ctx.say("  查不到：沒有 RunPod 帳號金鑰")
    else:
        try:
            pods = api.list_named()
        except rr.RecreateError as e:
            ok, pods = False, None
            ctx.say(f"  查不到：{e}")
        if pods is not None:
            if not pods:
                ctx.say("  （沒有）")
            for pod in pods:
                ctx.say(f"  {pod_line(pod)}")
                if not is_stopped(pod):
                    urls.append(rr.proxy_url(pod["id"]))
    ctx.say(f"環境的 {rr.ENV_KEY}：")
    for env in (LocalEnv(ctx), Ec2Env(ctx)):
        try:
            value = env.read()
        except rr.RecreateError as e:
            ok = False
            ctx.say(f"  {LABELS[env.key]}  查不到：{e}")
            continue
        ctx.say(f"  {LABELS[env.key]}  {value or EMPTY}")
        if value:
            urls.append(value)
    ctx.say("/health：")
    if not urls:
        ctx.say("  （沒有在跑的 Pod，也沒有環境指向遠端）")
    for url in dict.fromkeys(urls):
        try:
            status, _ = ctx.http("GET", f"{url}/health", {}, None, 15.0)
            result = f"HTTP {status}"
        except rr.TransportError as e:
            result = f"沒有回應（{e}）"
        ctx.say(f"  {url}  {result}")
    return ok


# ── on／off／status ──────────────────────────────────────────────────────────

def load_keys(ctx: Ctx, *, need_tei: bool) -> tuple[rr.RunPod, str]:
    a = ctx.args
    runpod_key = rr.read_key(a.runpod_key_file, "RunPod 帳號金鑰檔")
    try:
        tei_key = rr.read_key(a.tei_key_file, "TEI 金鑰檔")
    except rr.RecreateError:
        if need_tei:
            raise
        tei_key = ""
    ctx.console.secrets = (tei_key, runpod_key)
    return rr.RunPod(runpod_key, ctx.http), tei_key


def cmd_on(ctx: Ctx, api: rr.RunPod, tei_key: str) -> None:
    a = ctx.args
    pods = find_pods(api, a.pod_id, "開")
    pod_id = old_id = created = started = None
    if pods:
        pod = pods[0]
        if not is_stopped(pod):
            pod_id = pod["id"]
            ctx.say(f"Pod {pod_id} 已經在跑（{rr.pod_state(pod)}）")
        else:
            status, detail = api.action(pod["id"], "start")
            if status < 300:
                pod_id = started = pod["id"]
                ctx.changed = True
                ctx.say(f"已啟動停著的 Pod {pod_id}")
            elif status in (401, 403):
                raise rr.RecreateError(f"啟動 Pod {pod['id']} 被拒（HTTP {status}）：{detail}")
            else:
                ctx.say(f"Pod {pod['id']} 啟動不了（HTTP {status}：{detail}），改新建一台")
                old_id = pod["id"] if status != 404 else None
    if pod_id is None:
        ctx.say(f"在 RunPod {a.cloud} 建立 {rr.POD_NAME}（{rr.GPU_ID}）")
        new = rr.create_pod(api, tei_key, a.cloud, attempts=a.create_attempts, wait=a.create_retry_wait,
                            sleep=ctx.sleep, console=ctx.console)
        pod_id = created = new["id"]
        ctx.changed = True
        ctx.say(f"  已建立 Pod {pod_id}（{rr.pod_state(new)}）")
    url = rr.proxy_url(pod_id)

    try:
        rr.wait_health(ctx.http, url, timeout=a.health_timeout, interval=10.0, clock=ctx.clock, sleep=ctx.sleep,
                       console=ctx.console)
        rr.verify_tei(ctx.http, url, tei_key)
    except rr.RecreateError as e:
        raise rr.RecreateError(f"{e}\n沒有改任何環境。{_undo_pod(api, created, started)}") from e
    ctx.say(f"TEI 就緒：{url}（model_id {rr.MODEL_ID}，不帶金鑰的 /rerank 回 401）")

    if old_id:
        api.delete(old_id)
        ctx.say(f"已刪除啟動不了的舊 Pod {old_id}")
    if created or started:
        clear_idle_state(Path(a.state_file).expanduser())  # 計數器歸零了，閒置自動關重新計時
    for env in _targets(ctx):
        point_env(env, url, ctx)
    ctx.say("已經是開的，沒有改任何東西。" if not ctx.changed else "已開。")


def _undo_pod(api: rr.RunPod, created: str | None, started: str | None) -> str:
    """驗證沒過時把本次動過的 Pod 復原：新建的刪掉、啟動的停回去。回一句給人看的結果。"""
    try:
        if created:
            api.delete(created)
            return f"本次新建的 Pod {created} 已刪除。"
        if started:
            status, detail = api.action(started, "stop")
            if status >= 300:
                return (f"本次啟動的 Pod {started} 停不回去（HTTP {status}：{detail}），"
                        f"它還在計費，到 RunPod 主控台處理。")
            return f"本次啟動的 Pod {started} 已停回去。"
    except rr.RecreateError as e:
        return f"復原 Pod {created or started} 失敗（{e}），它還在計費，到 RunPod 主控台處理。"
    return "Pod 原本就在跑，沒有動它。"


def cmd_off(ctx: Ctx, api: rr.RunPod) -> None:
    pods = find_pods(api, ctx.args.pod_id, "關")
    targets = _targets(ctx)
    for env in targets:
        point_env(env, "", ctx)
    if not pods:
        ctx.say(f"帳號裡沒有 {rr.POD_NAME}，沒有 Pod 要停。")
    elif is_stopped(pods[0]):
        ctx.say(f"Pod {pods[0]['id']} 已經是停的（{rr.pod_state(pods[0])}）")
    else:
        pod_id = pods[0]["id"]
        url = rr.proxy_url(pod_id)
        target_keys = {env.key for env in targets}
        holders = [LABELS[env.key] for env in (LocalEnv(ctx), Ec2Env(ctx))
                   if env.key not in target_keys and env.read() == url]
        if holders:
            ctx.say(f"Pod {pod_id} 沒有停：{'、'.join(holders)}還指向它。兩個環境都清空才會停。")
        else:
            status, detail = api.action(pod_id, "stop")
            if status >= 300:
                raise rr.RecreateError(f"停止 Pod {pod_id} 失敗（HTTP {status}）：{detail}。它還在跑、持續計費。")
            ctx.changed = True
            ctx.say(f"已停止 Pod {pod_id}")
    ctx.say("已經是關的，沒有改任何東西。" if not ctx.changed else "已關。")


# ── idle-check：閒置自動關 ────────────────────────────────────────────────────

def parse_tei_metrics(text: str) -> tuple[float, float] | None:
    """TEI `/metrics`（Prometheus 文字格式）→（`te_request_count` 各標籤合計, `te_predict_count`）。

    計數器在第一次加 1 之前不會出現：兩個都沒有＝還沒有任何請求。有請求數而沒有 `te_predict_count` 時回 None——
    那不是 rerank 的 TEI，或指標改名了，判不出閒置。"""
    totals: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name, _, value = line.rpartition(" ")
        name = name.split("{", 1)[0].strip()
        if name in ("te_request_count", "te_predict_count"):
            try:
                totals[name] = totals.get(name, 0.0) + float(value)
            except ValueError:
                return None
    requests = totals.get("te_request_count", 0.0)
    if requests > 0 and "te_predict_count" not in totals:
        return None
    return requests, totals.get("te_predict_count", 0.0)


def load_idle_state(path: Path) -> dict | None:
    """讀不到、不是預期的形狀都當作沒有（重新計時），不讓一個壞掉的狀態檔卡住或誤關。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("pod_id"), str):
        return None
    for key in ("requests", "predicts", "idle_since"):
        if isinstance(data.get(key), bool) or not isinstance(data.get(key), (int, float)):
            return None
    return data


def save_idle_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def clear_idle_state(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def notify_slack(ctx: Ctx, webhook: str, action: str, severity: str, reason: str, text: str) -> bool:
    """送一則通知到既有的告警 webhook（格式比照 `scripts/incident_handler.sh`）。回傳有沒有送達。

    網址是祕密：不印出、不進例外訊息（連線失敗的原因可能帶主機名，所以也不印）。"""
    line = f"[report-mark][{severity}] {action} {IDLE_COMPONENT}: {text}"
    ctx.say(f"通知：{line}")
    if not webhook:
        ctx.say(f"  沒有設 {WEBHOOK_ENV}，通知只記在這裡。")
        return False
    if not webhook.startswith(("http://", "https://")) or any(c.isspace() for c in webhook):
        ctx.console.warn(f"  {WEBHOOK_ENV} 不是合法 URL（檢查 alert.env），通知沒有送出。")
        return False
    body = json.dumps({"component": IDLE_COMPONENT, "action": action, "severity": severity, "reason": reason,
                       "text": line}, ensure_ascii=False).encode("utf-8")
    try:
        status, _ = ctx.http("POST", webhook, {"Content-Type": "application/json"}, body, 10.0)
    except rr.TransportError:
        ctx.console.warn("  webhook 投遞失敗（沒有回應）。")
        return False
    if not 200 <= status < 300:
        ctx.console.warn(f"  webhook 投遞失敗（HTTP {status}）。")
        return False
    return True


class IdleBlocked(Exception):
    """閒置達門檻但關不成。`reason` 是封閉詞彙，`text` 給收通知的人看，`detail` 只進 journal。"""

    def __init__(self, reason: str, text: str, detail: str):
        super().__init__(text)
        self.reason, self.text, self.detail = reason, text, detail


def _idle_close(ctx: Ctx, api: rr.RunPod, pod_id: str) -> list[str]:
    """清空指向這台 Pod 的環境、停 Pod。回傳清空了哪些環境（key）。先讀兩個環境再動手：讀不到正式環境就什麼都不改。"""
    a = ctx.args
    url = rr.proxy_url(pod_id)
    local, ec2 = LocalEnv(ctx), Ec2Env(ctx)
    try:
        ec2_url = ec2.read()
    except rr.RecreateError as e:
        raise IdleBlocked("ec2_unreachable", "連不上正式環境（多半是 AWS SSO 過期），什麼都沒有改", str(e)) from e
    try:
        local_url = local.read()
    except rr.RecreateError as e:
        raise IdleBlocked("test_env_unreadable", "讀不到測試環境的 .env，什麼都沒有改", str(e)) from e

    cleared: list[str] = []
    if ec2_url == url:
        ctx.say(f"{LABELS['ec2']}：{rr.ENV_KEY} 由 {url} 改成 {EMPTY}")
        try:
            rr.apply_ec2(a.ec2_host, a.ec2_dir, a.ec2_readyz_url, "", run=ctx.run, readyz_timeout=a.readyz_timeout,
                         interval=5.0, clock=ctx.clock, sleep=ctx.sleep, console=ctx.console)
        except rr.RecreateError as e:
            raise IdleBlocked("ec2_apply_failed",
                              "正式環境清空或重啟 web 沒有完成（.env 可能已清空，先確認正式環境的 web）", str(e)) from e
        cleared.append("ec2")
    if local_url == url:
        ctx.say(f"{LABELS['test']}：{rr.ENV_KEY} 由 {url} 改成 {EMPTY}（只改 .env，不重啟）")
        try:
            local.write("")
        except (rr.RecreateError, OSError) as e:
            raise IdleBlocked("test_env_write_failed", "測試環境的 .env 改不了" + _cleared_note(cleared), str(e)) from e
        cleared.append("test")
    try:
        status, detail = api.action(pod_id, "stop")
    except rr.RecreateError as e:
        status, detail = 599, str(e)
    if status >= 300:
        raise IdleBlocked("pod_stop_failed", "停止 Pod 失敗" + _cleared_note(cleared), f"HTTP {status}：{detail}")
    ctx.say(f"已停止 Pod {pod_id}")
    return cleared


def _cleared_note(cleared: list[str]) -> str:
    return f"（已清空：{'、'.join(LABELS[k] for k in cleared)}）" if cleared else ""


def cmd_idle_check(ctx: Ctx, api: rr.RunPod, now: float, webhook: str) -> int:
    a = ctx.args
    state_path = Path(a.state_file).expanduser()
    running = [p for p in api.list_named() if not is_stopped(p)]
    if len(running) > 1:
        listing = "\n".join(f"  {pod_line(p)}" for p in running)
        raise rr.RecreateError(f"名稱是 {rr.POD_NAME} 而在跑的 Pod 有 {len(running)} 台，不自動關；沒有改任何東西。\n"
                               f"{listing}\n多的到 RunPod 主控台刪除，或以 {SELF} off --pod-id <id> 逐台關。")
    if not running:
        clear_idle_state(state_path)
        ctx.say(f"沒有在跑的 {rr.POD_NAME}，什麼都不做。")
        return 0
    pod_id = running[0]["id"]
    url = rr.proxy_url(pod_id)

    try:
        status, body = ctx.http("GET", f"{url}/metrics", {}, None, 15.0)
        problem = "" if status == 200 else f"HTTP {status}"
    except rr.TransportError as e:
        problem = f"沒有回應（{e}）"
    if problem:
        ctx.say(f"Pod {pod_id} 在跑，但 {url}/metrics {problem}（可能還在開機）；本輪不判定。")
        return 0
    counts = parse_tei_metrics(body.decode("utf-8", "replace"))
    if counts is None:
        ctx.console.warn(
            f"失敗：{url}/metrics 有 te_request_count 而讀不出 te_predict_count，判不出閒置；沒有改任何東西。")
        return 1
    requests, predicts = counts

    prev = load_idle_state(state_path)
    state = {"pod_id": pod_id, "requests": requests, "predicts": predicts, "idle_since": now, "checked_at": now}
    if prev is None or prev["pod_id"] != pod_id or requests < prev["requests"] or predicts < prev["predicts"]:
        ctx.say(f"Pod {pod_id}：第一筆讀數（或計數器歸零），從現在開始計時。")
    elif predicts - prev["predicts"] > requests - prev["requests"]:
        ctx.say(f"Pod {pod_id}：上次讀數之後有真實問答（請求 +{requests - prev['requests']:g}、"
                f"文字段 +{predicts - prev['predicts']:g}），重新計時。")
    else:
        state["idle_since"] = prev["idle_since"]
        if isinstance(prev.get("notified_at"), (int, float)):
            state["notified_at"] = prev["notified_at"]
    idle = max(0.0, now - state["idle_since"])
    minutes = int(idle // 60)
    if idle < a.idle_minutes * 60:
        save_idle_state(state_path, state)
        ctx.say(f"Pod {pod_id}：已閒置 {minutes} 分鐘（門檻 {a.idle_minutes:g} 分鐘），不動。")
        return 0

    ctx.say(f"Pod {pod_id}：已閒置 {minutes} 分鐘，達門檻 {a.idle_minutes:g} 分鐘，自動關。")
    try:
        cleared = _idle_close(ctx, api, pod_id)
    except IdleBlocked as e:
        ctx.console.warn(f"失敗：{e.text}。{e.detail}")
        last = state.get("notified_at")
        if last is None or now - last >= a.notify_interval_minutes * 60:
            remedy = (f"在辦公室主機 aws sso login 後跑 {SELF} off --yes" if e.reason == "ec2_unreachable" else
                      f"在辦公室主機跑 {SELF} off --yes（原因見 journalctl -u report-mark-rerank-idle）")
            sent = notify_slack(
                ctx, webhook, "BLOCKED", "WARNING", e.reason,
                f"遠端 rerank 的 Pod {pod_id} 已閒置 {minutes} 分鐘但無法自動關：{e.text}。Pod 還在跑、持續計費。"
                f"處置：{remedy}")
            if sent:
                state["notified_at"] = now
        save_idle_state(state_path, state)
        return 1
    clear_idle_state(state_path)
    parts = [f"遠端 rerank 的 Pod {pod_id} 已閒置 {minutes} 分鐘，已自動關閉（Pod 已停止"
             + (f"；已清空：{'、'.join(LABELS[k] for k in cleared)}" if cleared else "") + "）。"]
    if "test" in cleared:
        parts.append(f"測試環境只改了 .env、web 還沒重啟（問答已退回本機 CPU），請在辦公室主機執行："
                     f"sudo systemctl restart {rr.WEB_UNIT}")
    notify_slack(ctx, webhook, "CLOSED", "INFO", "idle", "".join(parts))
    return 0


def _targets(ctx: Ctx) -> list:
    return [cls(ctx) for cls in (LocalEnv, Ec2Env) if cls.key in ctx.args.targets]


def print_plan(ctx: Ctx) -> None:
    a = ctx.args
    ctx.say("目標含 ec2 而沒有 --yes：以下只是計畫，沒有連 RunPod、沒有連到 EC2、沒有改任何東西。")
    url = rr.proxy_url(a.pod_id) if a.pod_id else "<Pod 的網址>"
    which = f"Pod {a.pod_id}" if a.pod_id else f"名稱是 {rr.POD_NAME} 的 Pod（多台時拒絕，要 --pod-id）"
    steps: list[tuple[str, list[str]]] = []
    if a.command == "on":
        steps.append((f"找{which}：在跑就沿用；停著就啟動，啟動不了就在 RunPod {a.cloud} 新建一台（{rr.GPU_ID}）"
                      f"並刪掉舊的；沒有就新建", []))
        steps.append((f"等 {url}/health（上限 {a.health_timeout:g} 秒），驗證 /info 與不帶金鑰的 /rerank 回 401", []))
    value = url if a.command == "on" else ""
    for env in _targets(ctx):
        if env.key == "test":
            steps.append((f"把 {env.where} 的 {rr.ENV_KEY} 換成 {value or '（空）'}（先備份、只動那一行）", []))
            if not a.no_restart:
                steps.append((f"重啟辦公室主機的 {rr.WEB_UNIT}、等 {a.test_readyz_url} 回 200",
                              [env.restart_commands()[0]]))
        else:
            for desc, argv, _stdin in env.steps(value)[:1 if a.no_restart else None]:
                steps.append((desc, [shlex.join(argv)]))
    if a.command == "off":
        steps.append((f"停止{which}（POST /pods/<id>/action stop）；還有別的環境指向它時不停", []))
    for n, (desc, commands) in enumerate(steps, 1):
        ctx.say(f"{n}. {desc}")
        for cmd in commands:
            ctx.say(f"     {cmd}")
    ctx.say("環境已經是目標值的不改、不重啟。確認後加上 --yes 再跑一次。")


# ── 參數與入口 ───────────────────────────────────────────────────────────────

def _targets_arg(value: str) -> list[str]:
    items = [v.strip() for v in value.split(",") if v.strip()]
    if not items or any(v not in TARGETS for v in items):
        raise argparse.ArgumentTypeError("用逗號分隔的 test、ec2")
    return [t for t in TARGETS if t in items]


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--runpod-key-file", default=rr.DEFAULT_RUNPOD_KEY_FILE, metavar="PATH",
                        help=f"RunPod 帳號金鑰檔（預設 {rr.DEFAULT_RUNPOD_KEY_FILE}）")
    common.add_argument("--tei-key-file", default=rr.DEFAULT_TEI_KEY_FILE, metavar="PATH",
                        help=f"TEI 金鑰檔，須與環境的 RERANK_REMOTE_API_KEY 相同（預設 {rr.DEFAULT_TEI_KEY_FILE}）")
    common.add_argument("--test-env-file", default=rr.DEFAULT_TEST_ENV_FILE, metavar="PATH",
                        help=f"測試環境的 .env（預設 {rr.DEFAULT_TEST_ENV_FILE}）")
    common.add_argument("--test-readyz-url", default=rr.DEFAULT_READYZ_URL, metavar="URL",
                        help=f"測試環境的就緒網址（預設 {rr.DEFAULT_READYZ_URL}）")
    common.add_argument("--ec2-host", default=rr.DEFAULT_EC2_HOST, metavar="HOST",
                        help=f"EC2 的 ssh 主機別名（預設 {rr.DEFAULT_EC2_HOST}）")
    common.add_argument("--ec2-dir", default=rr.DEFAULT_EC2_DIR, metavar="DIR",
                        help=f"EC2 的部署目錄（預設 {rr.DEFAULT_EC2_DIR}）")
    common.add_argument("--ec2-readyz-url", default=rr.DEFAULT_READYZ_URL, metavar="URL",
                        help=f"在 EC2 上探測的就緒網址（預設 {rr.DEFAULT_READYZ_URL}）")
    common.add_argument("--state-file", default=DEFAULT_STATE_FILE, metavar="PATH",
                        help="idle-check 的狀態檔（預設 repo 根的 data/rerank_idle_state.json）；on 動過 Pod 會清掉它")

    change = argparse.ArgumentParser(add_help=False)
    change.add_argument("--targets", type=_targets_arg, default=list(TARGETS), metavar="LIST",
                        help="要改的環境，逗號分隔：test（辦公室主機）、ec2（預設 test,ec2）")
    change.add_argument("--yes", action="store_true", help="目標含 ec2 時真的執行；沒有這個旗標只印計畫，什麼都不做")
    change.add_argument("--no-restart", action="store_true", help="只改 .env、印出重啟指令，不重啟 web")
    change.add_argument("--pod-id", metavar="POD_ID",
                        help=f"帳號裡有多台 {rr.POD_NAME} 時指定用哪一台；名稱不符就拒絕")
    change.add_argument("--readyz-timeout", type=float, default=300.0, metavar="SEC",
                        help="重啟後等 /readyz 的上限秒數（預設 300）")

    p = argparse.ArgumentParser(
        prog="rerank_pod.py",
        description="遠端 GPU rerank Pod 的開、關與現況。兩個環境共用一台 Pod；在辦公室主機執行。",
        epilog="展示前：rerank_pod.py on --yes　展示後：rerank_pod.py off --yes　"
               "只動測試環境：加 --targets test（不需要 --yes）。Pod 不見時跑 on，它會新建。",
    )
    sub = p.add_subparsers(dest="command", required=True, metavar="{on,off,status,idle-check}")
    on = sub.add_parser(
        "on", parents=[common, change], help="開：啟動或新建 Pod、驗證、把網址寫進目標環境並重啟 web",
        description="開：有停著的 Pod 就啟動，啟動不了或沒有就新建；驗證後把網址寫進目標環境並重啟 web。")
    on.add_argument("--cloud", choices=("COMMUNITY", "SECURE"), default="SECURE",
                    help="新建 Pod 時的雲別（預設 SECURE；沒機器時不會自動換雲別）")
    on.add_argument("--create-attempts", type=int, default=6, metavar="N", help="沒有機器時最多建立幾次（預設 6）")
    on.add_argument("--create-retry-wait", type=float, default=8.0, metavar="SEC", help="建立重試的間隔秒數（預設 8）")
    on.add_argument("--health-timeout", type=float, default=1200.0, metavar="SEC",
                    help="等 TEI /health 的上限秒數（預設 1200）")
    sub.add_parser(
        "off", parents=[common, change], help="關：清空目標環境的 RERANK_REMOTE_URL 並重啟 web，再停 Pod",
        description="關：把目標環境的 RERANK_REMOTE_URL 清空並重啟 web，再停止 Pod（還有別的環境指向它時不停）。")
    sub.add_parser("status", parents=[common], help="現況：Pod、兩個環境的 RERANK_REMOTE_URL、/health（唯讀）",
                   description="現況：Pod（id、雲別、狀態、每小時成本）、兩個環境的 RERANK_REMOTE_URL、/health。唯讀。")
    idle = sub.add_parser(
        "idle-check", parents=[common],
        help="閒置自動關（給 timer 跑）：Pod 在跑而閒置達門檻就清空指向它的環境並停 Pod",
        description="閒置自動關（給 timer 跑，不問任何問題）：Pod 在跑而連續 --idle-minutes 分鐘沒有真實問答的 "
                    "rerank 請求，就清空指向它的環境（正式環境重啟 web；測試環境只改 .env）、停 Pod、送 Slack 通知。"
                    "連不上正式環境時什麼都不改，只通知。")
    idle.add_argument("--idle-minutes", type=float, default=None, metavar="MIN",
                      help=f"閒置多久就關（預設讀環境變數 {IDLE_MINUTES_ENV}，沒有就 30）")
    idle.add_argument("--notify-interval-minutes", type=float, default=60.0, metavar="MIN",
                      help="「閒置但無法自動關」的通知最短間隔（預設 60）")
    idle.add_argument("--readyz-timeout", type=float, default=300.0, metavar="SEC",
                      help="正式環境重啟後等 /readyz 的上限秒數（預設 300）")
    return p


def main(argv: list[str] | None = None, *, http: rr.Http = rr.urllib_http, run: rr.Run = rr.subprocess_run,
         run_tty: RunTty = tty_run, sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.monotonic, now: Callable[[], float] = time.time,
         environ: dict[str, str] | None = None, out=None, err=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    if args.command == "idle-check":
        if args.idle_minutes is None:
            raw = environ.get(IDLE_MINUTES_ENV, "").strip() or "30"
            try:
                args.idle_minutes = float(raw)
            except ValueError:
                parser.error(f"{IDLE_MINUTES_ENV} 不是數字")
        if not args.idle_minutes > 0 or not args.notify_interval_minutes >= 0:
            parser.error("--idle-minutes 要大於 0、--notify-interval-minutes 不得為負")
    if getattr(args, "pod_id", None) is not None and not rr.valid_pod_id(args.pod_id):
        parser.error("--pod-id 不是合法的 Pod id")
    if getattr(args, "create_attempts", 1) < 1:
        parser.error("--create-attempts 至少 1")

    console = rr.Console(out=out, err=err)
    ctx = Ctx(args, http, run, run_tty, sleep, clock, console)

    if args.command == "status":
        try:
            api, _tei = load_keys(ctx, need_tei=False)
        except rr.RecreateError as e:
            console.warn(str(e))
            api = None
        return 0 if report_state(ctx, api) else 1

    if args.command == "idle-check":
        webhook = environ.get(WEBHOOK_ENV, "").strip()
        try:
            api, _tei = load_keys(ctx, need_tei=False)
            console.secrets = (*console.secrets, webhook)
            return cmd_idle_check(ctx, api, now(), webhook)
        except rr.RecreateError as e:
            console.warn(f"失敗：{e}")
            return 1

    if "ec2" in args.targets and not args.yes:
        print_plan(ctx)
        return 0

    api = None
    try:
        api, tei_key = load_keys(ctx, need_tei=args.command == "on")
        if args.command == "on":
            cmd_on(ctx, api, tei_key)
        else:
            cmd_off(ctx, api)
    except rr.RecreateError as e:
        console.warn(f"失敗：{e}")
        console.say("停在這裡。目前的實際狀態：")
        report_state(ctx, api)
        return 1
    console.say("現在的狀態：")
    return 0 if report_state(ctx, api) else 1


if __name__ == "__main__":
    sys.exit(main())
