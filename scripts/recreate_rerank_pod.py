#!/usr/bin/env python3
"""重建遠端 GPU rerank 的 RunPod Pod（TEI），驗證後把新網址接回環境。

在辦公室主機由人執行：RunPod 的帳號金鑰只放這台，正式機（EC2）上沒有。只用標準庫、不 import `app.*`，
`--apply ec2` 時同一支檔案經 ssh 的 stdin 送到 EC2 上的 python3 執行 `.env` 的替換（`--_replace-env`）。

流程：
1. `POST /v2/pods` 建 Pod（預設 Secure Cloud 的 RTX 4090，`--cloud COMMUNITY` 可改；沒機器時重試數次，不自動換雲別）。
2. 等 `https://<pod-id>-80.proxy.runpod.net/health` 回 200，再確認 `/info` 的模型、不帶金鑰的 `/rerank` 回 401。
3. `--apply test`：改辦公室主機部署目錄 `.env` 的 `RERANK_REMOTE_URL`（先備份、原子寫入、只動那一行），重啟由人執行。
   `--apply ec2 --yes`：經 ssh 對 EC2 的 `.env` 做同樣的替換、重啟 web、等 `/readyz`。沒有 `--yes` 只印計畫，
   連 Pod 都不建。不帶 `--apply` 時建好、驗完就印出網址與接回去的指令。
4. `--delete-old <pod-id>`：新 Pod 接好之後刪舊的；刪除前確認名稱是本工具建的那個名字。

金鑰只從檔案讀，不經 argv、不印出；RunPod 回應裡的 `env`（含 TEI 金鑰）在任何輸出前拿掉。

平常的開與關（展示前開、展示後關，兩個環境一起接上或清空）用 `scripts/rerank_pod.py`，它共用本檔的函式。

退出碼：0 完成、1 失敗（訊息在 stderr）、2 參數錯誤。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

API_BASE = "https://api.runpod.io/v2"
POD_NAME = "coeus-rerank-tei"
TEI_IMAGE = "ghcr.io/huggingface/text-embeddings-inference:89-1.10.0"
MODEL_ID = "BAAI/bge-reranker-v2-m3"
MAX_CLIENT_BATCH = 64
GPU_ID = "NVIDIA GeForce RTX 4090"
DISK_GB = 30
ENV_KEY = "RERANK_REMOTE_URL"
WEB_UNIT = "report-mark-web.service"
USER_AGENT = "coeus-rerank-recreate/1"
SELF = "scripts/recreate_rerank_pod.py"

DEFAULT_RUNPOD_KEY_FILE = "~/.config/report-mark/runpod-api.key"
DEFAULT_TEI_KEY_FILE = "~/.config/report-mark/runpod-tei.key"
DEFAULT_TEST_ENV_FILE = "~/projects/report-mark/.env"
DEFAULT_EC2_HOST = "report-research-staging"
DEFAULT_EC2_DIR = "/home/ubuntu/report-mark"  # deploy/aws/README.md「應用層」
DEFAULT_READYZ_URL = "http://127.0.0.1:8097/readyz"

NO_CAPACITY_MARKERS = ("no longer any instances available", "no instances available")
_POD_ID_RE = re.compile(r"[A-Za-z0-9_-]{4,64}")

# (method, url, headers, body, timeout) → (status, body)；連不上或逾時拋 TransportError。
Http = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]]
# (argv, stdin) → (returncode, 合併的 stdout＋stderr)
Run = Callable[[list[str], str | None], tuple[int, str]]


class RecreateError(Exception):
    """流程中止：訊息直接給操作的人看。"""


class TransportError(Exception):
    """HTTP 請求沒有拿到回應（DNS、連線、逾時）。"""


# ── 輸出與遮蔽 ────────────────────────────────────────────────────────────────

def redact_pod(obj: Any) -> Any:
    """拿掉 RunPod 回應裡所有的 `env`（容器環境變數，含 TEI 金鑰）。"""
    if isinstance(obj, dict):
        return {k: redact_pod(v) for k, v in obj.items() if k != "env"}
    if isinstance(obj, list):
        return [redact_pod(v) for v in obj]
    return obj


def scrub(text: str, secrets: tuple[str, ...]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


class Console:
    """所有輸出都經過這裡，已知的金鑰字串一律換成 ***。"""

    def __init__(self, secrets: tuple[str, ...] = (), out=None, err=None):
        self.secrets = secrets
        self._out, self._err = out, err

    def say(self, msg: str = "") -> None:
        print(scrub(msg, self.secrets), file=self._out or sys.stdout, flush=True)

    def warn(self, msg: str) -> None:
        print(scrub(msg, self.secrets), file=self._err or sys.stderr, flush=True)


# ── HTTP 與 RunPod API ───────────────────────────────────────────────────────

def urllib_http(method: str, url: str, headers: dict[str, str], body: bytes | None,
                timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 —— 網址是寫死的 https 來源
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise TransportError(str(getattr(e, "reason", e))) from e


def _error_detail(body: bytes) -> str:
    """RunPod 的錯誤是 problem+json（title／detail／errors）；解不開就回原文的前段。"""
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return body.decode("utf-8", "replace").strip()[:500]
    if not isinstance(data, dict):
        return json.dumps(redact_pod(data), ensure_ascii=False)[:500]
    parts = [str(data[k]) for k in ("title", "detail") if data.get(k)]
    if isinstance(data.get("errors"), list):
        parts += [str(e) for e in data["errors"]]
    return "；".join(parts) or json.dumps(redact_pod(data), ensure_ascii=False)[:500]


class RunPod:
    def __init__(self, api_key: str, http: Http, base: str = API_BASE):
        self._key, self._http, self._base = api_key, http, base

    def _call(self, method: str, path: str, payload: dict | None = None) -> tuple[int, bytes]:
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        try:
            return self._http(method, f"{self._base}{path}", headers, body, 60.0)
        except TransportError as e:
            raise RecreateError(f"連不上 RunPod API（{method} {path}）：{e}") from e

    def create(self, payload: dict) -> tuple[int, bytes]:
        return self._call("POST", "/pods", payload)

    def get(self, pod_id: str) -> dict | None:
        """回 Pod（`env` 已拿掉）；404 回 None。"""
        status, body = self._call("GET", f"/pods/{pod_id}")
        if status == 404:
            return None
        if status != 200:
            raise RecreateError(f"查 Pod {pod_id} 失敗（HTTP {status}）：{_error_detail(body)}")
        return redact_pod(_json_object(body, f"GET /pods/{pod_id}"))

    def list_named(self, name: str = POD_NAME) -> list[dict]:
        """帳號裡名稱相符、還沒被終止的 Pod（`env` 已拿掉）。"""
        status, body = self._call("GET", "/pods")
        if status != 200:
            raise RecreateError(f"列出 Pod 失敗（HTTP {status}）：{_error_detail(body)}")
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except ValueError as e:
            raise RecreateError("GET /pods 的回應不是 JSON") from e
        if isinstance(data, dict):
            data = next((data[k] for k in ("pods", "data", "items") if isinstance(data.get(k), list)), None)
        if not isinstance(data, list):
            raise RecreateError("GET /pods 的回應不是 Pod 的清單")
        return [redact_pod(p) for p in data
                if isinstance(p, dict) and p.get("name") == name and valid_pod_id(p.get("id"))
                and pod_state(p) != "TERMINATED"]

    def action(self, pod_id: str, action: str) -> tuple[int, str]:
        """`start`／`stop`。回 (HTTP 狀態, 失敗時的說明)；要不要中止由呼叫端決定。"""
        status, body = self._call("POST", f"/pods/{pod_id}/action", {"action": action})
        return status, "" if status < 300 else _error_detail(body)

    def delete(self, pod_id: str) -> None:
        status, body = self._call("DELETE", f"/pods/{pod_id}")
        if status not in (200, 202, 204, 404):
            raise RecreateError(f"刪除 Pod {pod_id} 失敗（HTTP {status}）：{_error_detail(body)}")


def _json_object(body: bytes, what: str) -> dict:
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError as e:
        raise RecreateError(f"{what} 的回應不是 JSON") from e
    if not isinstance(data, dict):
        raise RecreateError(f"{what} 的回應不是 JSON 物件")
    return data


def create_payload(tei_key: str, cloud: str) -> dict:
    # 不指定 dataCenterIds、不掛 volume：實測任一個都讓 4090 常回沒有機器。
    return {
        "name": POD_NAME,
        "image": TEI_IMAGE,
        "cmd": ["--model-id", MODEL_ID, "--dtype", "float32", "--max-client-batch-size", str(MAX_CLIENT_BATCH)],
        "env": {"API_KEY": tei_key},
        "cloud": cloud,
        "gpu": {"id": GPU_ID, "count": 1},
        "disk": DISK_GB,
        "ports": ["80/http"],
    }


def create_pod(api: RunPod, tei_key: str, cloud: str, *, attempts: int, wait: float,
               sleep: Callable[[float], None], console: Console) -> dict:
    """建 Pod；沒有機器（400）時重試，其餘錯誤立刻中止。回 Pod（`env` 已拿掉）。"""
    payload = create_payload(tei_key, cloud)
    for n in range(1, attempts + 1):
        status, body = api.create(payload)
        if status in (200, 201):
            pod = redact_pod(_json_object(body, "POST /pods"))
            if not valid_pod_id(pod.get("id")):
                raise RecreateError("RunPod 回了成功但沒有可用的 Pod id")
            return pod
        detail = _error_detail(body)
        if status == 400 and any(m in detail.lower() for m in NO_CAPACITY_MARKERS):
            if n < attempts:
                console.say(f"  {cloud} 目前沒有 {GPU_ID}（第 {n}/{attempts} 次），{wait:g} 秒後重試")
                sleep(wait)
                continue
            other = "SECURE" if cloud == "COMMUNITY" else "COMMUNITY"
            hint = f"過幾分鐘再跑一次；要換雲別請自行加 --cloud {other}"
            raise RecreateError(f"試了 {attempts} 次，{cloud} 都沒有 {GPU_ID} 可用。沒有建立任何 Pod。{hint}。")
        raise RecreateError(f"建立 Pod 失敗（HTTP {status}）：{detail}")
    raise RecreateError("建立 Pod 失敗")  # attempts < 1


def pod_state(pod: dict) -> str:
    return str(pod.get("status") or pod.get("desiredStatus") or "?").upper()


def valid_pod_id(value) -> bool:
    return isinstance(value, str) and _POD_ID_RE.fullmatch(value) is not None


def proxy_url(pod_id: str) -> str:
    return f"https://{pod_id}-80.proxy.runpod.net"


def require_named_pod(api: RunPod, pod_id: str, purpose: str) -> dict | None:
    """確認 Pod 的名稱是本工具建的那個名字；不存在回 None，名稱不符拒絕。"""
    pod = api.get(pod_id)
    if pod is None:
        return None
    if pod.get("name") != POD_NAME:
        raise RecreateError(f"拒絕{purpose} Pod {pod_id}：名稱是 {pod.get('name')!r}，不是 {POD_NAME!r}。")
    return pod


# ── TEI 驗證 ─────────────────────────────────────────────────────────────────

def wait_health(http: Http, url: str, *, timeout: float, interval: float, clock: Callable[[], float],
                sleep: Callable[[float], None], console: Console) -> None:
    deadline = clock() + timeout
    last = "還沒有回應"
    while True:
        try:
            status, _ = http("GET", f"{url}/health", {}, None, 15.0)
            if status == 200:
                return
            last = f"HTTP {status}"
        except TransportError as e:
            last = str(e)
        if clock() + interval > deadline:
            raise RecreateError(f"等了 {timeout:g} 秒，{url}/health 仍未回 200（最後一次：{last}）。")
        console.say(f"  等 TEI 起來（{last}）")
        sleep(interval)


def verify_tei(http: Http, url: str, tei_key: str) -> None:
    """帶金鑰的 `/info` 要是對的模型與批次上限；不帶金鑰的 `/rerank` 要被擋（401）。"""
    try:
        status, body = http("GET", f"{url}/info", {"Authorization": f"Bearer {tei_key}"}, None, 30.0)
    except TransportError as e:
        raise RecreateError(f"{url}/info 連不上：{e}") from e
    if status != 200:
        raise RecreateError(f"{url}/info 回 HTTP {status}（帶了 TEI 金鑰；金鑰檔與 Pod 的 API_KEY 是否一致？）")
    info = _json_object(body, "/info")
    if info.get("model_id") != MODEL_ID:
        raise RecreateError(f"/info 的 model_id 是 {info.get('model_id')!r}，應為 {MODEL_ID!r}。")
    if info.get("max_client_batch_size") != MAX_CLIENT_BATCH:
        raise RecreateError(
            f"/info 的 max_client_batch_size 是 {info.get('max_client_batch_size')!r}，應為 {MAX_CLIENT_BATCH}。")
    probe = json.dumps({"query": "q", "texts": ["t"]}).encode("utf-8")
    try:
        status, _ = http("POST", f"{url}/rerank", {"Content-Type": "application/json"}, probe, 30.0)
    except TransportError as e:
        raise RecreateError(f"{url}/rerank 連不上：{e}") from e
    if status != 401:
        raise RecreateError(f"不帶金鑰的 /rerank 回 HTTP {status}，應為 401：這個 Pod 沒有受 API_KEY 保護。")


# ── .env 的替換 ──────────────────────────────────────────────────────────────

def replace_env_url(env_file: Path, url: str, *, stamp: str | None = None) -> tuple[str, Path | None]:
    """把 `.env` 裡唯一的 `RERANK_REMOTE_URL=` 那一行換成新網址，其餘位元組不動。

    先備份成同目錄的 `.env.bak-rerank-<時間>`（權限同原檔），再以暫存檔＋rename 原子寫入。
    回 (舊值, 備份路徑)；網址本來就相同時不寫、備份路徑是 None。
    """
    env_file = Path(os.path.realpath(env_file))
    try:
        raw = env_file.read_bytes()
    except OSError as e:
        raise RecreateError(f"讀不到 {env_file}：{e.strerror or e}") from e
    lines = raw.split(b"\n")
    prefix = f"{ENV_KEY}=".encode()
    hits = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    if len(hits) != 1:
        raise RecreateError(
            f"{env_file} 裡 {ENV_KEY}= 開頭的行有 {len(hits)} 行，應該恰好 1 行；沒有改任何東西。"
            f"（還沒啟用遠端 rerank 時，{ENV_KEY} 與 RERANK_REMOTE_API_KEY 要先手動加上。）")
    i = hits[0]
    cr = b"\r" if lines[i].endswith(b"\r") else b""
    old = lines[i][len(prefix):].rstrip(b"\r").decode("utf-8", "replace")
    if old == url:
        return old, None
    lines[i] = prefix + url.encode("utf-8") + cr
    mode = stat.S_IMODE(env_file.stat().st_mode)
    backup = env_file.with_name(f"{env_file.name}.bak-rerank-{stamp or time.strftime('%Y%m%d-%H%M%S')}")
    _write_atomic(backup, raw, mode)
    _write_atomic(env_file, b"\n".join(lines), mode)
    return old, backup


def _write_atomic(path: Path, data: bytes, mode: int) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


# ── 接回環境 ─────────────────────────────────────────────────────────────────

def subprocess_run(argv: list[str], stdin: str | None) -> tuple[int, str]:
    feed: dict[str, Any] = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    proc = subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,  # noqa: S603
                          check=False, **feed)
    return proc.returncode, proc.stdout


def apply_test(env_file: Path, url: str, console: Console) -> None:
    old, backup = replace_env_url(env_file, url)
    if backup is None:
        console.say(f"測試環境：{env_file} 的 {ENV_KEY} 已經是這個網址，沒有改。")
    else:
        console.say(f"測試環境：{env_file} 的 {ENV_KEY} 已由 {old or '（空）'} 換成 {url}")
        console.say(f"  備份：{backup}")
    console.say("  web 啟動時才讀設定，請執行：")
    console.say(f"    sudo systemctl restart {WEB_UNIT}")
    console.say(f"    curl -fsS {DEFAULT_READYZ_URL}")


def ec2_steps(host: str, ec2_dir: str, readyz_url: str, url: str) -> list[tuple[str, list[str], bool]]:
    """EC2 上要做的事：(說明, ssh 的 argv, 是否以本檔為 stdin)。"""
    env_file = f"{ec2_dir.rstrip('/')}/.env"
    ssh = ["ssh", "-o", "BatchMode=yes", host]
    replace = f"python3 - --_replace-env {shlex.quote(env_file)} --_url {shlex.quote(url)}"
    return [
        (f"把 {host}:{env_file} 的 {ENV_KEY} 換成 {url or '（空）'}（先備份、只動那一行）", [*ssh, replace], True),
        (f"重啟 {host} 的 {WEB_UNIT}", [*ssh, f"sudo systemctl restart {WEB_UNIT}"], False),
        (f"等 {host} 的 {readyz_url} 回 200", [*ssh, f"curl -fsS -m 10 -o /dev/null {shlex.quote(readyz_url)}"], False),
    ]


def apply_ec2(host: str, ec2_dir: str, readyz_url: str, url: str, *, run: Run, readyz_timeout: float,
              interval: float, clock: Callable[[], float], sleep: Callable[[float], None], console: Console) -> None:
    replace, restart, ready = ec2_steps(host, ec2_dir, readyz_url, url)
    source = Path(__file__).read_text(encoding="utf-8")
    code, out = run(replace[1], source)
    if code != 0:
        raise RecreateError(f"EC2 的 .env 替換失敗（退出碼 {code}），web 沒有重啟：\n{out.strip()}")
    console.say(f"正式環境：{out.strip()}")
    code, out = run(restart[1], None)
    if code != 0:
        raise RecreateError(f"EC2 的 {WEB_UNIT} 重啟失敗（退出碼 {code}）；.env 已經換成新網址：\n{out.strip()}")
    console.say(f"  已重啟 {WEB_UNIT}，等 /readyz")
    deadline = clock() + readyz_timeout
    while True:
        code, out = run(ready[1], None)
        if code == 0:
            console.say("  /readyz 回 200")
            return
        if clock() + interval > deadline:
            raise RecreateError(
                f"EC2 重啟後等了 {readyz_timeout:g} 秒，{readyz_url} 仍未就緒：{out.strip()[-300:]}\n"
                f"  查：ssh {host} journalctl -u {WEB_UNIT} -n 80 --no-pager")
        sleep(interval)


def print_ec2_plan(args: argparse.Namespace, url: str, console: Console) -> None:
    console.say("沒有 --yes：以下只是計畫，沒有建立 Pod、沒有連到 EC2、沒有改任何東西。")
    n = 1
    if args.pod_id:
        console.say(f"{n}. 沿用 Pod {args.pod_id}（確認名稱是 {POD_NAME}），驗證 {url} 的 /health、/info、/rerank")
    else:
        console.say(f"{n}. 在 RunPod {args.cloud} 建 Pod {POD_NAME}（{GPU_ID}、{TEI_IMAGE}），"
                    f"等 /health（上限 {args.health_timeout:g} 秒）並驗證 /info、/rerank")
    for desc, argv, _ in ec2_steps(args.ec2_host, args.ec2_dir, args.ec2_readyz_url, url):
        n += 1
        console.say(f"{n}. {desc}")
        console.say(f"     {shlex.join(argv)}")
    if args.delete_old:
        console.say(f"{n + 1}. 刪除舊 Pod {args.delete_old}（先確認名稱是 {POD_NAME}）")
    console.say("確認後加上 --yes 再跑一次。")


# ── 主流程 ───────────────────────────────────────────────────────────────────

def read_key(path: str, what: str) -> str:
    p = Path(path).expanduser()
    try:
        key = p.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise RecreateError(f"讀不到{what}（{p}）：{e.strerror or e}") from e
    if not key or any(ch.isspace() for ch in key):
        raise RecreateError(f"{what}（{p}）是空的或含空白。")
    return key


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="recreate_rerank_pod.py",
        description="重建遠端 GPU rerank 的 RunPod Pod（TEI），驗證後把新網址接回環境。在辦公室主機執行。",
        epilog="不帶 --apply：建 Pod、驗證、印出網址與接回去的指令，不改任何環境。"
               "同一個 Pod 接兩個環境：先 --apply test，再以 --pod-id <id> --apply ec2 --yes 接正式環境。",
    )
    p.add_argument("--apply", choices=("test", "ec2"),
                   help="把新網址接回環境：test＝改辦公室主機的 .env（重啟由人執行）；"
                        "ec2＝經 ssh 改 EC2 的 .env、重啟 web、等 /readyz（要 --yes）")
    p.add_argument("--yes", action="store_true", help="--apply ec2 真的執行；沒有這個旗標只印計畫，連 Pod 都不建")
    p.add_argument("--pod-id", metavar="POD_ID", help=f"沿用已建好的 Pod（名稱須為 {POD_NAME}），不新建；照樣驗證")
    p.add_argument("--delete-old", metavar="POD_ID", help=f"新 Pod 接好後刪除這個舊 Pod；名稱不是 {POD_NAME} 就拒絕")
    p.add_argument("--cloud", choices=("COMMUNITY", "SECURE"), default="SECURE",
                   help="RunPod 的雲別（預設 SECURE；沒機器時不會自動換雲別）")
    p.add_argument("--runpod-key-file", default=DEFAULT_RUNPOD_KEY_FILE, metavar="PATH",
                   help=f"RunPod 帳號金鑰檔（預設 {DEFAULT_RUNPOD_KEY_FILE}）")
    p.add_argument("--tei-key-file", default=DEFAULT_TEI_KEY_FILE, metavar="PATH",
                   help=f"TEI 金鑰檔，須與環境的 RERANK_REMOTE_API_KEY 相同（預設 {DEFAULT_TEI_KEY_FILE}）")
    p.add_argument("--test-env-file", default=DEFAULT_TEST_ENV_FILE, metavar="PATH",
                   help=f"--apply test 要改的 .env（預設 {DEFAULT_TEST_ENV_FILE}）")
    p.add_argument("--ec2-host", default=DEFAULT_EC2_HOST, metavar="HOST",
                   help=f"--apply ec2 的 ssh 主機別名（預設 {DEFAULT_EC2_HOST}）")
    p.add_argument("--ec2-dir", default=DEFAULT_EC2_DIR, metavar="DIR",
                   help=f"EC2 的部署目錄（預設 {DEFAULT_EC2_DIR}）")
    p.add_argument("--ec2-readyz-url", default=DEFAULT_READYZ_URL, metavar="URL",
                   help=f"在 EC2 上探測的就緒網址（預設 {DEFAULT_READYZ_URL}）")
    p.add_argument("--create-attempts", type=int, default=6, metavar="N", help="沒有機器時最多建立幾次（預設 6）")
    p.add_argument("--create-retry-wait", type=float, default=8.0, metavar="SEC", help="建立重試的間隔秒數（預設 8）")
    p.add_argument("--health-timeout", type=float, default=1200.0, metavar="SEC",
                   help="等 TEI /health 的上限秒數（預設 1200）")
    p.add_argument("--readyz-timeout", type=float, default=300.0, metavar="SEC",
                   help="EC2 重啟後等 /readyz 的上限秒數（預設 300）")
    # 內部用：--apply ec2 把本檔經 ssh 的 stdin 送到 EC2 上執行替換。
    p.add_argument("--_replace-env", dest="replace_env", help=argparse.SUPPRESS)
    p.add_argument("--_url", dest="replace_url", help=argparse.SUPPRESS)
    return p


def _remote_replace(env_file: str, url: str | None) -> int:
    if url is None:  # 空字串合法：清空＝改回本機 CPU
        print("--_replace-env 需要 --_url", file=sys.stderr)
        return 2
    try:
        old, backup = replace_env_url(Path(env_file), url)
    except RecreateError as e:
        print(str(e), file=sys.stderr)
        return 1
    if backup is None:
        print(f"{env_file} 的 {ENV_KEY} 已經是這個值，沒有改。")
    else:
        print(f"{env_file} 的 {ENV_KEY} 已由 {old or '（空）'} 換成 {url or '（空）'}（備份：{backup}）")
    return 0


def main(argv: list[str] | None = None, *, http: Http = urllib_http, run: Run = subprocess_run,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
         out=None, err=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.replace_env:
        return _remote_replace(args.replace_env, args.replace_url)
    for flag, value in (("--pod-id", args.pod_id), ("--delete-old", args.delete_old)):
        if value is not None and not valid_pod_id(value):
            parser.error(f"{flag} 不是合法的 Pod id")
    if args.pod_id and args.pod_id == args.delete_old:
        parser.error("--pod-id 與 --delete-old 不能是同一個 Pod")
    if args.yes and args.apply != "ec2":
        parser.error("--yes 只搭配 --apply ec2")
    if args.create_attempts < 1:
        parser.error("--create-attempts 至少 1")

    console = Console(out=out, err=err)
    try:
        if args.apply == "ec2" and not args.yes:
            print_ec2_plan(args, proxy_url(args.pod_id) if args.pod_id else "<新 Pod 的網址>", console)
            return 0

        tei_key = read_key(args.tei_key_file, "TEI 金鑰檔")
        runpod_key = read_key(args.runpod_key_file, "RunPod 帳號金鑰檔")
        console.secrets = (tei_key, runpod_key)
        api = RunPod(runpod_key, http)

        # 舊 Pod 的名稱在建新的之前就查：不符就什麼都不做。
        old_exists = False
        if args.delete_old:
            old_exists = require_named_pod(api, args.delete_old, "刪除") is not None
            if not old_exists:
                console.say(f"舊 Pod {args.delete_old} 已經不存在，略過刪除。")

        if args.pod_id:
            if require_named_pod(api, args.pod_id, "沿用") is None:
                raise RecreateError(f"Pod {args.pod_id} 不存在。")
            pod_id = args.pod_id
            console.say(f"沿用 Pod {pod_id}")
        else:
            console.say(f"在 RunPod {args.cloud} 建立 {POD_NAME}（{GPU_ID}）")
            pod = create_pod(api, tei_key, args.cloud, attempts=args.create_attempts,
                             wait=args.create_retry_wait, sleep=sleep, console=console)
            pod_id = pod["id"]
            console.say(f"  已建立 Pod {pod_id}（{pod.get('status', '?')}，機房 {pod.get('dataCenterId') or '?'}）")
        url = proxy_url(pod_id)

        try:
            wait_health(http, url, timeout=args.health_timeout, interval=10.0, clock=clock, sleep=sleep,
                        console=console)
            verify_tei(http, url, tei_key)
        except RecreateError as e:
            raise RecreateError(
                f"{e}\nPod {pod_id} 還在（持續計費），沒有改任何環境。只是起得慢就再跑 --pod-id {pod_id}；"
                f"不要了就到 RunPod 主控台刪除，或下次重建時帶 --delete-old {pod_id}。") from e
        console.say(f"TEI 就緒：{url}（model_id {MODEL_ID}，不帶金鑰的 /rerank 回 401）")

        if args.apply == "test":
            apply_test(Path(args.test_env_file).expanduser(), url, console)
        elif args.apply == "ec2":
            apply_ec2(args.ec2_host, args.ec2_dir, args.ec2_readyz_url, url, run=run,
                      readyz_timeout=args.readyz_timeout, interval=5.0, clock=clock, sleep=sleep, console=console)
        else:
            console.say("沒有 --apply：沒有改任何環境。接回去：")
            console.say(f"  測試環境：{SELF} --pod-id {pod_id} --apply test")
            console.say(f"  正式環境：{SELF} --pod-id {pod_id} --apply ec2 --yes")

        if old_exists:
            api.delete(args.delete_old)
            console.say(f"已刪除舊 Pod {args.delete_old}")
        console.say(f"{ENV_KEY}={url}")
        return 0
    except RecreateError as e:
        console.warn(f"失敗：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
