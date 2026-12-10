#!/usr/bin/env bash
# 對外邊緣健康探針（P4，第三個元件）——每次執行是一次**無狀態**的單點觀測。
#
# 監控對象是使用者實際走的那條路：Cloudflare → cloudflared 隧道 → nginx 容器 → web。
# 做法是從本機打**對外網址**的 /healthz（`EDGE_HEALTH_URL`），和使用者看到的一樣。
#
# 為什麼需要它：2026-09-24 Docker Desktop 重啟，deploy-nginx-1 重建時單檔 bind mount
# （nginx.conf → default.conf.template）掛載失敗、exit 127 停住，`restart: unless-stopped`
# 也沒把它拉起來。cloudflared 還活著但解析不到 `nginx`，外網全部 502 Bad Gateway，
# 持續約 36 小時，最後是使用者回報才發現。那段期間：
#   - check_web_health.sh 打的是本機 :8097，web 本身健康，全程回 0
#   - nginx 沒有對主機發布任何埠，本機沒有別的路徑探得到它
# **本機 /healthz 綠不代表使用者連得到**，這一支補的就是那個盲區。
#
# 職責邊界（與 check_web_health.sh 相同）：本檔只回報「此刻的事實」。incident
# 狀態、去重、提醒節奏、恢復判定、webhook 投遞全部屬於 P5，**本檔不得實作任何
# 跨執行的狀態**。P5 跑另一個實例即可，只多設一個旋鈕 `INCIDENT_HOLD_EXIT_CODES=3`
# （見 deploy/systemd/report-mark-edge-incident.service）。
#
# 刻意不用 Python／uv／.venv：與 P4 同一個理由（2026-08-18 的根因是 venv 損毀）。
# 這裡只用 curl／coreutils。
set -u

# 對外網址**不寫進 repo**：放在 /etc/default/report-mark-sync（unit 以 EnvironmentFile 載入）。
EDGE_HEALTH_URL="${EDGE_HEALTH_URL:-}"
# 本機 origin，只用來做失敗歸因（見下方「origin 先壞」那段）。
EDGE_ORIGIN_URL="${EDGE_ORIGIN_URL:-http://127.0.0.1:8097/healthz}"
# 對外請求要繞 Cloudflare 一圈，逾時比本機探針（5 秒）寬。
EDGE_HEALTH_TIMEOUT="${EDGE_HEALTH_TIMEOUT:-10}"
EDGE_HEALTH_RETRIES="${EDGE_HEALTH_RETRIES:-3}"
EDGE_HEALTH_RETRY_WAIT="${EDGE_HEALTH_RETRY_WAIT:-15}"
EDGE_ORIGIN_TIMEOUT="${EDGE_ORIGIN_TIMEOUT:-5}"
# 開機寬限（秒）：主機開機後這段時間內**探測失敗**一律回 3（hold），不開事件。timer 釘在牆上時鐘、不等開機，
# 而重開機後 Docker Desktop 要把 nginx 與 cloudflared 容器拉起來、隧道要連上，頭幾分鐘對外本來就還不通。
# 只吸收失敗：寬限內對外回 200 照常回 0。設成 0 停用。
EDGE_BOOT_GRACE="${EDGE_BOOT_GRACE:-300}"
HEALTH_UPTIME_FILE="${HEALTH_UPTIME_FILE:-/proc/uptime}"   # 測試用：指到假的 uptime 檔

# 退出碼契約（P5 依此分級：1 為 CRITICAL、4 為 WARNING、0 為健康；3 在 edge 實例是 hold
# ——不開也不關，因為 origin 壞時判不出邊緣層本身好不好，見 edge incident unit 的註解）
EXIT_OK=0        # 對外 /healthz 回 200
EXIT_DOWN=1      # 拿到 HTTP 回應但不是 200，且本機 origin 健康＝邊緣層壞了（nginx／隧道）
EXIT_ORIGIN=3    # 對外失敗，但本機 origin 也不健康＝web 自己壞了，由 web 元件負責（unit 需宣告 SuccessExitStatus=3）
EXIT_BOOT_GRACE=3  # 對外失敗，但主機開機未滿 EDGE_BOOT_GRACE 秒：同樣是 hold（status=boot_grace）
EXIT_TOOLING=4   # 探針判不出來：缺 curl、沒設網址，或對外請求連 HTTP 回應都沒拿到

emit() {
    printf 'ts=%s component=edge probe=external_http status=%s http_code=%s latency_ms=%s attempts=%s reason=%s\n' \
        "$(date -Iseconds)" "$1" "$2" "$3" "$4" "$5"
}

# 開機寬限：主機開機未滿 EDGE_BOOT_GRACE 秒回 0（在寬限內），其餘回 1。uptime 讀不到、不是數字，或寬限設成 0／
# 非數字，一律當作不在寬限內——判不出來時寧可照常告警，不靜默。
UPTIME_S=-
in_boot_grace() {
    local up=""
    case "$EDGE_BOOT_GRACE" in ''|*[!0-9]*) return 1 ;; esac
    [ "$EDGE_BOOT_GRACE" -gt 0 ] || return 1
    [ -r "$HEALTH_UPTIME_FILE" ] || return 1
    read -r up _ < "$HEALTH_UPTIME_FILE" || true
    up="${up%%.*}"
    case "$up" in ''|*[!0-9]*) return 1 ;; esac
    UPTIME_S="$up"
    [ "$up" -lt "$EDGE_BOOT_GRACE" ]
}

command -v curl >/dev/null 2>&1 || {
    emit tooling 000 0 0 curl_not_found
    echo "check_edge_health: 找不到 curl，無法探測" >&2
    exit "$EXIT_TOOLING"
}

# 沒設網址是「設定缺漏」而不是「沒事」：unit 裝了就代表要監控，靜默回 0 等於監控不存在。
if [ -z "$EDGE_HEALTH_URL" ]; then
    emit tooling 000 0 0 edge_url_unset
    echo "check_edge_health: 未設定 EDGE_HEALTH_URL（應寫在 /etc/default/report-mark-sync）" >&2
    exit "$EXIT_TOOLING"
fi

# ── 對外探測（含單次執行內的重試）────────────────────────────────────────
# 3 次 × 15 秒＝跨 30 秒，吸收 `make edge-reload` 重建容器與隧道重連的空窗。
attempt=0
code=000
elapsed_ms=0
curl_rc=0
while [ "$attempt" -lt "$EDGE_HEALTH_RETRIES" ]; do
    attempt=$((attempt + 1))
    start_ns=$(date +%s%N)
    # `|| curl_rc=$?`：全 repo 慣例（tests/test_db_backup.py::ShellExitCodeCaptureTests 通掃）。
    curl_rc=0
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$EDGE_HEALTH_TIMEOUT" "$EDGE_HEALTH_URL" 2>/dev/null)" \
        || curl_rc=$?
    elapsed_ms=$(( ($(date +%s%N) - start_ns) / 1000000 ))
    if [ "$curl_rc" -eq 0 ] && [ "$code" = "200" ]; then
        emit ok "$code" "$elapsed_ms" "$attempt" ok
        exit "$EXIT_OK"
    fi
    [ "$attempt" -lt "$EDGE_HEALTH_RETRIES" ] && sleep "$EDGE_HEALTH_RETRY_WAIT"
done

# ── 開機寬限 ──────────────────────────────────────────────────────────────
# 排在失敗歸因之前：寬限內不論歸到哪一類（1、3、4）都是 hold，不必再打 origin。
# 設定缺漏（缺 curl、沒設網址）不在這裡——那不會隨開機完成自己好，上面已經照常回 4。
if in_boot_grace; then
    emit boot_grace "$code" "$elapsed_ms" "$attempt" "uptime_${UPTIME_S}s_lt_${EDGE_BOOT_GRACE}s"
    exit "$EXIT_BOOT_GRACE"
fi

# ── 失敗歸因 ──────────────────────────────────────────────────────────────
# origin 先壞：web 自己不健康時，對外一定也失敗（nginx 回 502／503）。那是 web 元件的事件，
# 這裡再開一個只會重複通知同一件事。回 3 並把原因寫進 reason；edge 那組 P5 以
# INCIDENT_HOLD_EXIT_CODES=3 把它當 hold（不開也不關），進行中的 edge 事件不會因此被關掉。
# 本機 origin 連不上、逾時、非 200 都算「origin 不健康」——與 check_web_health.sh 的判準一致。
origin_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$EDGE_ORIGIN_TIMEOUT" "$EDGE_ORIGIN_URL" 2>/dev/null)" \
    || origin_code=000
if [ "$origin_code" != "200" ]; then
    emit origin_down "$code" "$elapsed_ms" "$attempt" "origin_http_${origin_code}"
    echo "check_edge_health: 對外探測失敗，但本機 origin 也不健康（$EDGE_ORIGIN_URL → $origin_code），由 web 元件的事件負責" >&2
    exit "$EXIT_ORIGIN"
fi

# 連 HTTP 回應都沒拿到（DNS 解析失敗、連線被拒、逾時）：問題可能在本機這一側的網路，
# 不一定是站台壞了——WSL 的 DNS 偶發逾時是實際見過的（cloudflared 日誌）。歸 4＝「判不出來」，
# 仍會開 WARNING 事件，不會靜默。
if [ "$curl_rc" -ne 0 ] || [ "$code" = "000" ]; then
    emit tooling "$code" "$elapsed_ms" "$attempt" "edge_curl_rc_${curl_rc}"
    echo "check_edge_health: $EDGE_HEALTH_URL 沒有 HTTP 回應（curl_rc=$curl_rc），本機 origin 正常；先確認本機對外網路與 DNS" >&2
    exit "$EXIT_TOOLING"
fi

# 拿到 HTTP 回應、不是 200，而 origin 健康：壞在邊緣層。
emit down "$code" "$elapsed_ms" "$attempt" "edge_http_${code}"
echo "check_edge_health: $EDGE_HEALTH_URL 回 $code，本機 origin 正常——壞在 nginx 或隧道" >&2
case "$code" in
    502|504) echo "  處置：多半是 nginx 容器沒在跑。docker ps -a | grep deploy-nginx；make edge-reload（見 docs/EXTERNAL_ACCESS.md 疑難排解）" >&2 ;;
    530)     echo "  處置：隧道斷了（Cloudflare 1033）。make edge-logs 看 cloudflared；make up-edge" >&2 ;;
    *)       echo "  處置：make edge-logs；若啟用了 Cloudflare Access，/healthz 要有 Bypass（docs/EXTERNAL_ACCESS.md 3d）" >&2 ;;
esac
exit "$EXIT_DOWN"
