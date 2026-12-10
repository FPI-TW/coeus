#!/usr/bin/env python3
"""遠端 GPU rerank Pod 的開、關與現況：`on`／`off`／`status`。

遠端 rerank 只在展示時開，平常關著；測試環境（辦公室主機）與正式環境（EC2）共用同一台 Pod。在辦公室主機由人
執行（RunPod 的帳號金鑰只放這台）。只用標準庫；建 Pod、TEI 驗證、`.env` 替換、EC2 的 ssh 步驟都用
`scripts/recreate_rerank_pod.py` 的函式。

- `on`：有停著的 Pod 就啟動；啟動不了（例如那台機器的 GPU 被租走）就新建一台，新的驗證通過後刪掉舊的；沒有 Pod
  就直接新建。等 `/health`、驗 `/info` 與 401，把網址寫進目標環境的 `.env`、重啟 web、等 `/readyz`。
- `off`：把目標環境的 `RERANK_REMOTE_URL` 清空（web 走本機 CPU、探針回 3＝不適用）、重啟 web、等 `/readyz`，
  再停掉 Pod。先清環境再停 Pod，web 不會有指著一台停掉的 Pod 的時段。還有別的環境指著它時不停。
- `status`：Pod、兩個環境的 `RERANK_REMOTE_URL`、`/health`。唯讀。

目標含 EC2 時一律要 `--yes`，沒有就只印計畫、什麼都不做。開與關都冪等：環境已經是目標值就不改、不重啟。
任一步失敗就停，印出 Pod 與兩個環境當下的實際狀態；本次新建或啟動的 Pod 驗證沒過會刪掉或停回去。

金鑰只從檔案讀，不經 argv、不印出；環境只讀 `RERANK_REMOTE_URL` 那一行，不碰金鑰那一行。

退出碼：0 完成、1 失敗（訊息在 stderr）、2 參數錯誤。
"""
from __future__ import annotations

import argparse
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
    sub = p.add_subparsers(dest="command", required=True, metavar="{on,off,status}")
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
    return p


def main(argv: list[str] | None = None, *, http: rr.Http = rr.urllib_http, run: rr.Run = rr.subprocess_run,
         run_tty: RunTty = tty_run, sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.monotonic, out=None, err=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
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
